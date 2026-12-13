"""Simulated centralized-exchange account: exchange-local lots, taxable trades, withdrawals.

Exchanges keep their own lot book per ticker (WBTC and BTC are different assets there, so
an exchange BTC->WBTC trade is a taxable disposal). When units leave the exchange their
lot slices travel with them and are mapped to the on-chain asset class.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from basisfix.ledger import Ledger, Sale
from basisfix.lots import LotSlice
from basisfix.models import Disposal, EventKind, IncomeItem
from basisfix.prices import PriceOracle
from basisfix.registry import STABLE_CLASS

CASH_TICKERS = frozenset({"USD", "USDC", "USDT", "USDT0"})
# Exchange tickers that are the same asset under another name on chain or after migration.
TICKER_ALIASES = {"ETH2": "ETH", "MATIC": "POL"}
# On-chain asset class of exchange tickers that differ from it.
CHAIN_CLASS = {"WBTC": "BTC"}


def exchange_asset(ticker: str) -> str:
    """Return the exchange-local lot key of a ticker (cash collapses to ``USD``)."""
    if ticker.upper() in CASH_TICKERS:
        return STABLE_CLASS
    return TICKER_ALIASES.get(ticker.upper(), ticker.upper())


def chain_class(asset: str) -> str:
    """Return the on-chain asset class of an exchange-local asset."""
    return CHAIN_CLASS.get(asset, asset)


@dataclass(frozen=True)
class ExchangeWithdrawal:
    """Units sent off an exchange, with the lot slices they carry."""

    exchange: str
    at: datetime
    asset: str
    quantity: Decimal
    slices: tuple[LotSlice, ...]
    destination: str = ""

    @property
    def asset_class(self) -> str:
        """On-chain asset class of the withdrawn units."""
        return chain_class(self.asset)


@dataclass(frozen=True)
class Trade:
    """Exchange trade of one asset for another (parameter object)."""

    sold: str
    sold_quantity: Decimal
    proceeds_usd: Decimal
    bought: str
    bought_quantity: Decimal
    at: datetime


@dataclass
class ExchangeAccount:
    """One exchange account; reports only events on or after ``report_from``."""

    name: str
    oracle: PriceOracle
    report_from: datetime
    withdrawals: list[ExchangeWithdrawal] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Create the exchange-local ledger."""
        self._ledger = Ledger(self.oracle)

    def buy(self, ticker: str, quantity: Decimal, cost_usd: Decimal, at: datetime) -> None:
        """Record a purchase with fiat (cost includes fees)."""
        self._ledger.acquire(exchange_asset(ticker), quantity, cost_usd, at)

    def receive(self, ticker: str, quantity: Decimal, value_usd: Decimal, at: datetime) -> None:
        """Record a receipt valued at ``value_usd`` that is not reportable income."""
        self._ledger.acquire(exchange_asset(ticker), quantity, value_usd, at)

    def reward(self, ticker: str, quantity: Decimal, value_usd: Decimal, at: datetime) -> None:
        """Record staking/learning/reward income (opens a lot at its value)."""
        self._ledger.income(IncomeItem(at, exchange_asset(ticker), quantity, value_usd,
                                       EventKind.EXCHANGE_REWARD, "", self.name))

    def trade(self, trade: Trade, reference: str = "") -> None:
        """Dispose of the sold asset and open a lot of the bought one at the proceeds."""
        self._dispose(trade.sold, trade.sold_quantity, trade.proceeds_usd, trade.at, reference)
        self._ledger.acquire(exchange_asset(trade.bought), trade.bought_quantity,
                             trade.proceeds_usd, trade.at)

    def fee(self, ticker: str, quantity: Decimal, value_usd: Decimal, at: datetime,
            reference: str = "") -> None:
        """A fee paid in crypto is a disposal at its USD value."""
        self._dispose(ticker, quantity, value_usd, at, reference)

    def send(self, ticker: str, quantity: Decimal, at: datetime, destination: str = "") -> None:
        """Withdraw units; same-day purchases are identified as the units sent."""
        asset = exchange_asset(ticker)
        slices: tuple[LotSlice, ...] = ()
        if asset != STABLE_CLASS:
            consumption = self._ledger.book.consume_same_day_first(asset, quantity, at.date())
            slices = consumption.slices
            if consumption.shortfall:
                slices = (*slices, LotSlice(consumption.shortfall, Decimal(0), at, True))
        self.withdrawals.append(
            ExchangeWithdrawal(self.name, at, asset, quantity, slices, destination.lower())
        )

    def deposit(self, ticker: str, quantity: Decimal, slices: tuple[LotSlice, ...]) -> None:
        """Receive units that keep their original lots (transfer from another own account)."""
        self._ledger.restore(exchange_asset(ticker), slices, quantity)

    def balance(self, ticker: str) -> Decimal:
        """Open quantity of a ticker."""
        return self._ledger.book.balance(exchange_asset(ticker))

    def disposals(self) -> list[Disposal]:
        """Reportable disposals (on or after ``report_from``)."""
        return [row for row in self._ledger.report.disposals if row.sold >= self.report_from]

    def income(self) -> list[IncomeItem]:
        """Reportable income (on or after ``report_from``)."""
        return [row for row in self._ledger.report.income if row.timestamp >= self.report_from]

    def _dispose(self, ticker: str, quantity: Decimal, proceeds: Decimal, at: datetime,
                 reference: str) -> None:
        self._ledger.dispose(Sale(exchange_asset(ticker), quantity, proceeds, at,
                                  EventKind.EXCHANGE_DISPOSAL, reference, (self.name,)))
