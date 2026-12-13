"""LP basis carryover: liquidity-pool moves are non-recognition events.

Under :attr:`LpPolicy.CARRYOVER` every transaction that touches a Uniswap position is
settled through a :class:`BasisTransit`. Basis entering the LP container (wallet
deposits, withdrawn liquidity, taxed fees) is pooled with its original acquisition
dates, then allocated to everything leaving the transaction (new liquidity, tokens
returned to the wallet) pro rata by fair value. Gain or loss is realized only when the
container pays out stablecoins, which the ledger treats as cash.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from basisfix.ledger import Ledger, Sale
from basisfix.lots import LotSlice
from basisfix.models import EventKind, ReviewItem
from basisfix.registry import STABLE_CLASS

LP_CARRYOVER_FLAG = "LP_CARRYOVER"
LP_CASH_ASSET = "LP->USD"


class LpPolicy(StrEnum):
    """How deposits into and withdrawals from liquidity positions are taxed."""

    DISPOSAL = "disposal"
    CARRYOVER = "carryover"


@dataclass(frozen=True)
class _Contribution:
    slice: LotSlice
    weight: Decimal


@dataclass(frozen=True)
class _Claim:
    asset: str
    quantity: Decimal
    value: Decimal


class BasisTransit:
    """Pools the basis moving through one transaction and allocates it on settle."""

    def __init__(self, ledger: Ledger, tx_hash: str, at: datetime) -> None:
        """Create an empty transit for ``tx_hash`` executed at ``at``."""
        self._ledger = ledger
        self._tx_hash = tx_hash
        self._at = at
        self._contributions: list[_Contribution] = []
        self._claims: list[_Claim] = []

    def contribute_lots(self, asset: str, quantity: Decimal, value: Decimal) -> None:
        """Move ``quantity`` of ``asset`` lots (worth ``value``) into the container."""
        if asset == STABLE_CLASS:
            self.contribute_basis(value)
            return
        if quantity <= 0:
            return
        consumption = self._ledger.book.consume(asset, quantity)
        slices = list(consumption.slices)
        if consumption.shortfall:
            slices.append(LotSlice(consumption.shortfall, Decimal(0), self._at, True))
        for piece in slices:
            self._contributions.append(_Contribution(piece, value * piece.quantity / quantity))

    def contribute_basis(self, basis: Decimal) -> None:
        """Add basis acquired now at fair value (stablecoins in, taxed fee income)."""
        if basis > 0:
            self._contributions.append(
                _Contribution(LotSlice(basis, basis, self._at, False), basis)
            )

    def claim(self, asset: str, quantity: Decimal, value: Decimal) -> None:
        """Register ``quantity`` of ``asset`` (worth ``value``) leaving the container."""
        if quantity > 0:
            self._claims.append(_Claim(asset, quantity, value))

    def settle(self) -> None:
        """Allocate pooled basis to the claims and realize stablecoin payouts."""
        pooled = _merge_by_day(self._contributions)
        weight = sum((item.weight for item in pooled), Decimal(0))
        basis = sum((item.slice.basis_usd for item in pooled), Decimal(0))
        if not self._claims:
            if basis > 0:
                self._review(LP_CASH_ASSET, basis, "LP carryover: basis with no outflow")
            return
        if weight <= 0:
            self._fallback_at_market()
            return
        total_value = sum((claim.value for claim in self._claims), Decimal(0))
        for claim in self._claims:
            share = claim.value / total_value if total_value else 1 / Decimal(len(self._claims))
            parts = [
                LotSlice(claim.quantity * item.weight / weight, item.slice.basis_usd * share,
                         item.slice.acquired, item.slice.estimated)
                for item in pooled if item.weight > 0
            ]
            self._allocate(claim, _absorb_rounding(parts, claim.quantity))

    def _allocate(self, claim: _Claim, parts: list[LotSlice]) -> None:
        if claim.asset == STABLE_CLASS:
            self._ledger.realize(
                parts,
                Sale(LP_CASH_ASSET, claim.quantity, claim.value, self._at, EventKind.LP_TO_USD,
                     self._tx_hash, (LP_CARRYOVER_FLAG,)),
            )
            return
        for part in parts:
            self._ledger.acquire(claim.asset, part.quantity, part.basis_usd, part.acquired,
                                 part.estimated)

    def _fallback_at_market(self) -> None:
        for claim in self._claims:
            if claim.asset == STABLE_CLASS:
                continue
            self._ledger.acquire(claim.asset, claim.quantity, claim.value, self._at,
                                 estimated=True)
            self._review(claim.asset, claim.value, "LP carryover: no basis entered, FMV used")

    def _review(self, asset: str, value: Decimal, reason: str) -> None:
        self._ledger.review(
            ReviewItem(self._at, self._tx_hash, asset, Decimal(0), value, reason, "")
        )


def _absorb_rounding(parts: list[LotSlice], quantity: Decimal) -> list[LotSlice]:
    """Give the last part the remainder so the parts sum exactly to ``quantity``."""
    if not parts:
        return parts
    allocated = sum((part.quantity for part in parts[:-1]), Decimal(0))
    last = parts[-1]
    return [*parts[:-1], LotSlice(quantity - allocated, last.basis_usd, last.acquired,
                                  last.estimated)]


def _merge_by_day(contributions: list[_Contribution]) -> list[_Contribution]:
    """Merge slices acquired on the same day so lots do not fragment across moves.

    The holding period only depends on the acquisition date, so this is lossless.
    """
    merged: dict[tuple[object, bool], _Contribution] = {}
    for item in contributions:
        key = (item.slice.acquired.date(), item.slice.estimated)
        previous = merged.get(key)
        if previous is None:
            merged[key] = item
            continue
        merged[key] = _Contribution(
            LotSlice(previous.slice.quantity + item.slice.quantity,
                     previous.slice.basis_usd + item.slice.basis_usd,
                     min(previous.slice.acquired, item.slice.acquired), item.slice.estimated),
            previous.weight + item.weight,
        )
    return list(merged.values())


class TransitRegistry:
    """Opens one transit per eligible transaction (none under the disposal policy)."""

    def __init__(self, ledger: Ledger, eligible_txs: frozenset[str]) -> None:
        """Create the registry.

        Args:
            ledger: Ledger the transits write into.
            eligible_txs: Transactions settled through carryover.
        """
        self._ledger = ledger
        self._eligible = eligible_txs
        self._open: BasisTransit | None = None
        self._open_tx: str | None = None

    def begin(self, tx_hash: str, at: datetime) -> None:
        """Open a transit for ``tx_hash`` if it is eligible."""
        if tx_hash in self._eligible:
            self._open, self._open_tx = BasisTransit(self._ledger, tx_hash, at), tx_hash

    def for_tx(self, tx_hash: str) -> BasisTransit | None:
        """Return the open transit for ``tx_hash``, or None to use the disposal path."""
        return self._open if tx_hash == self._open_tx else None

    def settle(self) -> None:
        """Settle and close the open transit, if any."""
        if self._open is not None:
            self._open.settle()
        self._open, self._open_tx = None, None
