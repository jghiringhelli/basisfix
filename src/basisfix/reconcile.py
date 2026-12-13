"""Reconcile reconstructed balances against on-chain holdings (quality gate).

Two gates:

* per location (chain, wallet): the sum of every ingested flow minus gas must equal the
  wallet's on-chain balance -- proves the history (explorer or RPC rebuild) is complete;
* global: the single lot book per asset class must equal the holdings of all locations.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from basisfix.chain_source import ChainSource, HistoricalStateUnavailableError
from basisfix.chains import ChainConfig
from basisfix.lots import LotBook
from basisfix.registry import NATIVE_DECIMALS, STABLE_CLASS, TokenKind

SELECTOR_BALANCE_OF = "0x70a08231"
# Relative book-vs-chain difference tolerated before the gate fails.
RECONCILIATION_TOLERANCE = Decimal("0.02")
# Absolute differences below this (in units of the asset) are rounding noise.
ABSOLUTE_NOISE = Decimal("0.0001")
GLOBAL_LOCATION = "ALL"


@dataclass(frozen=True)
class ReconciliationRow:
    """Book vs chain holdings for one asset class (at one location or globally)."""

    asset_class: str
    book_quantity: Decimal | None
    chain_quantity: Decimal
    debt_quantity: Decimal
    block: int
    location: str = GLOBAL_LOCATION

    @property
    def passes(self) -> bool:
        """True when the book matches the chain within tolerance (cash is not tracked)."""
        if self.book_quantity is None:
            return True
        difference = abs(self.book_quantity - self.chain_quantity)
        scale = max(abs(self.chain_quantity), abs(self.book_quantity))
        return difference <= ABSOLUTE_NOISE or difference <= scale * RECONCILIATION_TOLERANCE


@dataclass(frozen=True)
class Holdings:
    """Wallet balances per asset class at the block actually read."""

    held: dict[str, Decimal]
    owed: dict[str, Decimal]
    block: int


def chain_holdings(source: ChainSource, chain: ChainConfig, wallet: str, block: int) -> Holdings:
    """Read whitelisted token and native balances of ``wallet`` at ``block``.

    Nodes without archive state make the read move to the current block, which is only
    valid when the wallet had no activity after ``block``; the block read is recorded.
    """
    try:
        return _holdings_at(source, chain, wallet, block)
    except HistoricalStateUnavailableError:
        return _holdings_at(source, chain, wallet, source.latest_block())


def _holdings_at(source: ChainSource, chain: ChainConfig, wallet: str, block: int) -> Holdings:
    held: dict[str, Decimal] = defaultdict(Decimal)
    owed: dict[str, Decimal] = defaultdict(Decimal)
    calldata = SELECTOR_BALANCE_OF + wallet.lower()[2:].rjust(64, "0")
    for address, info in chain.tokens.items():
        raw = int(source.call(address, calldata, block), 16)
        target = owed if info.kind is TokenKind.DEBT else held
        target[info.asset_class] += Decimal(raw) / (Decimal(10) ** info.decimals)
    native = Decimal(source.native_balance(wallet, block)) / (Decimal(10) ** NATIVE_DECIMALS)
    held[chain.native_class] += native
    return Holdings(dict(held), dict(owed), block)


def location_rows(
    label: str, holdings: Holdings, ingested: dict[str, Decimal]
) -> list[ReconciliationRow]:
    """Ingested net flows (minus gas) vs on-chain balance for one location.

    Args:
        label: Location label.
        holdings: On-chain balances of the location.
        ingested: Net quantity per class from all ingested flows (debt excluded).

    Returns:
        One row per class seen on either side.
    """
    classes = sorted(set(holdings.held) | set(ingested))
    return [
        ReconciliationRow(asset_class, ingested.get(asset_class, Decimal(0)),
                          holdings.held.get(asset_class, Decimal(0)),
                          holdings.owed.get(asset_class, Decimal(0)), holdings.block, label)
        for asset_class in classes
    ]


def global_rows(all_holdings: list[Holdings], book: LotBook) -> list[ReconciliationRow]:
    """Lot book per class vs the holdings summed over every location.

    Args:
        all_holdings: Holdings of every location.
        book: Final lot book (one per asset class across chains and wallets).

    Returns:
        One row per held class; cash (USD) is not tracked as lots.
    """
    held: dict[str, Decimal] = defaultdict(Decimal)
    owed: dict[str, Decimal] = defaultdict(Decimal)
    for holdings in all_holdings:
        for asset_class, quantity in holdings.held.items():
            held[asset_class] += quantity
        for asset_class, quantity in holdings.owed.items():
            owed[asset_class] += quantity
    block = max((holdings.block for holdings in all_holdings), default=0)
    return [
        ReconciliationRow(
            asset_class,
            None if asset_class == STABLE_CLASS else book.balance(asset_class),
            held[asset_class], owed.get(asset_class, Decimal(0)), block,
        )
        for asset_class in sorted(held)
    ]
