"""Load all exchange accounts and expose what crosses into the on-chain reconstruction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from basisfix import binance, coinbase
from basisfix.exchange_account import ExchangeAccount, ExchangeWithdrawal, exchange_asset
from basisfix.lots import LotSlice
from basisfix.models import Disposal, IncomeItem
from basisfix.prices import PriceOracle

# Exchange-to-exchange transfer: arrival within this window after the send.
TRANSFER_WINDOW = timedelta(hours=6)
# Minimum arrived/sent ratio (network fee withheld by the sending exchange).
MIN_ARRIVAL_RATIO = Decimal("0.97")


class ExchangeLinkError(LookupError):
    """A crypto deposit into an exchange has no matching withdrawal of another exchange."""


@dataclass(frozen=True)
class ExchangeActivity:
    """What the exchanges contribute to the reconstruction."""

    withdrawals: tuple[ExchangeWithdrawal, ...]
    disposals: tuple[Disposal, ...]
    income: tuple[IncomeItem, ...]


class _InterExchangeLinker:
    """Pairs crypto deposits on one exchange with withdrawals of another and moves lots."""

    def __init__(self, senders: list[ExchangeAccount]) -> None:
        self._senders = senders
        self.consumed: set[int] = set()

    def __call__(self, ticker: str, quantity: Decimal, at: datetime) -> tuple[LotSlice, ...]:
        asset = exchange_asset(ticker)
        for account in self._senders:
            for withdrawal in account.withdrawals:
                if id(withdrawal) in self.consumed or withdrawal.asset != asset:
                    continue
                ratio = quantity / withdrawal.quantity
                elapsed = at - withdrawal.at
                if MIN_ARRIVAL_RATIO <= ratio <= 1 and timedelta(0) <= elapsed <= TRANSFER_WINDOW:
                    self.consumed.add(id(withdrawal))
                    return withdrawal.slices
        raise ExchangeLinkError(f"no exchange withdrawal matches deposit {quantity} {ticker} {at}")


def load_exchanges(directory: Path, oracle: PriceOracle, report_from: datetime) -> ExchangeActivity:
    """Replay Coinbase then Binance.US records found under ``directory``.

    Args:
        directory: Folder holding ``Coinbase/`` and ``Binance/`` exports.
        oracle: Price source (only used for exchange-local bookkeeping).
        report_from: Only disposals/income/withdrawals at or after this time are returned.
    """
    accounts: list[ExchangeAccount] = []
    linker = _InterExchangeLinker(accounts)
    coinbase_dir, binance_dir = directory / "Coinbase", directory / "Binance"
    if coinbase_dir.is_dir():
        account = ExchangeAccount(coinbase.NAME, oracle, report_from)
        coinbase.replay(account, coinbase.load_rows(coinbase_dir))
        accounts.append(account)
    if binance_dir.is_dir():
        account = ExchangeAccount(binance.NAME, oracle, report_from)
        binance.replay(account, binance.load_rows(binance_dir), linker)
        accounts.append(account)
    withdrawals = tuple(
        withdrawal for account in accounts for withdrawal in account.withdrawals
        if id(withdrawal) not in linker.consumed and withdrawal.at >= report_from
    )
    return ExchangeActivity(
        withdrawals=withdrawals,
        disposals=tuple(row for account in accounts for row in account.disposals()),
        income=tuple(row for account in accounts for row in account.income()),
    )
