"""Data contracts for the on-chain tax reconstructor.

All quantities and USD values are ``Decimal``. Timestamps are timezone-aware UTC.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class EventKind(StrEnum):
    """Tax-relevant classification of a single wallet or position movement."""

    EXTERNAL_IN = "EXTERNAL_IN"
    TRANSFER_OUT = "TRANSFER_OUT"
    SWAP_IN = "SWAP_IN"
    SWAP_OUT = "SWAP_OUT"
    AAVE_INTEREST = "AAVE_INTEREST"
    BORROW_IN = "BORROW_IN"
    REPAY_OUT = "REPAY_OUT"
    LIQUIDATION = "LIQUIDATION"
    LP_WITHDRAW = "LP_WITHDRAW"
    LP_FEES = "LP_FEES"
    LP_TO_USD = "LP_TO_USD"
    REVERT_LIQUIDATION = "REVERT_LIQUIDATION"
    BRIDGE_SWAP = "BRIDGE_SWAP"
    OTHER_INCOME = "OTHER_INCOME"
    EXCHANGE_DISPOSAL = "EXCHANGE_DISPOSAL"
    EXCHANGE_REWARD = "EXCHANGE_REWARD"


class Term(StrEnum):
    """IRS holding-period term."""

    SHORT = "SHORT"
    LONG = "LONG"


@dataclass(frozen=True)
class TxFlow:
    """Net change of one asset class in the wallet within one transaction.

    Attributes:
        tx_hash: Transaction hash.
        timestamp: Block time (UTC).
        asset_class: Asset class key, e.g. ``ETH``, ``BTC``, ``USD``.
        quantity: Signed net quantity (positive = wallet received).
        counterparties: Lower-cased non-wallet addresses touched by the class transfers.
        tokens: Token keys involved (e.g. ``WETH``, ``aWETH``, ``debt:ETH``).
        debt_change: Signed change of the wallet's AAVE debt in this class
            (positive = borrowed, negative = repaid).
    """

    tx_hash: str
    timestamp: datetime
    asset_class: str
    quantity: Decimal
    counterparties: frozenset[str]
    tokens: frozenset[str]
    debt_change: Decimal = Decimal(0)


@dataclass(frozen=True)
class Liquidation:
    """AAVE ``LiquidationCall`` against the wallet."""

    tx_hash: str
    timestamp: datetime
    collateral_class: str
    collateral_quantity: Decimal
    debt_class: str
    debt_quantity: Decimal


@dataclass(frozen=True)
class PositionEvent:
    """Uniswap V3 NonfungiblePositionManager event for one token id.

    Amounts are raw integer token units (not decimal-adjusted).
    ``kind`` is one of ``IncreaseLiquidity``, ``DecreaseLiquidity``, ``Collect``.
    """

    tx_hash: str
    timestamp: datetime
    token_id: int
    kind: str
    liquidity: Decimal
    amount0: Decimal
    amount1: Decimal
    log_index: int


@dataclass(frozen=True)
class PoolTokens:
    """Asset classes and decimals of a position's two pool tokens."""

    class0: str
    decimals0: int
    class1: str
    decimals1: int


@dataclass(frozen=True)
class RevertLiquidation:
    """Revert Lend ``Liquidate`` against one of the wallet's positions."""

    tx_hash: str
    token_id: int
    debt_repaid_usd: Decimal


@dataclass(frozen=True)
class Disposal:
    """One Form 8949 row."""

    description: str
    acquired: datetime
    sold: datetime
    proceeds_usd: Decimal
    basis_usd: Decimal
    term: Term
    source: EventKind
    tx_hash: str
    flags: tuple[str, ...] = ()
    asset: str = ""
    quantity: Decimal = Decimal(0)

    @property
    def gain_usd(self) -> Decimal:
        """Realized gain (negative = loss)."""
        return self.proceeds_usd - self.basis_usd


@dataclass(frozen=True)
class IncomeItem:
    """Ordinary-income line (LP fees, lending interest)."""

    timestamp: datetime
    asset_class: str
    quantity: Decimal
    value_usd: Decimal
    source: EventKind
    tx_hash: str
    note: str = ""


@dataclass(frozen=True)
class ReviewItem:
    """Movement a human (or CPA) must confirm."""

    timestamp: datetime
    tx_hash: str
    asset_class: str
    quantity: Decimal
    value_usd: Decimal
    reason: str
    counterparties: str


@dataclass
class TaxReport:
    """Aggregate output of a reconstruction run."""

    disposals: list[Disposal] = field(default_factory=list)
    income: list[IncomeItem] = field(default_factory=list)
    review: list[ReviewItem] = field(default_factory=list)
    open_lots: dict[str, Decimal] = field(default_factory=dict)
    gas_eth: Decimal = Decimal(0)
