"""Binance.US transaction-history CSV loader: replays rows into an ExchangeAccount."""

from __future__ import annotations

import csv
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from basisfix.exchange_account import ExchangeAccount, Trade
from basisfix.lots import LotSlice

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
NAME = "Binance.US"
FIAT = "USD"
# Called with (ticker, quantity, time) for a crypto deposit; returns the lots it carries.
DepositLots = Callable[[str, Decimal, datetime], tuple[LotSlice, ...]]


class BinanceFormatError(ValueError):
    """A history row has an unknown category/operation."""


def load_rows(directory: Path) -> list[dict[str, str]]:
    """Return all unique rows (by Order ID) of the Binance CSV exports, chronologically."""
    unique: dict[tuple[str, str], dict[str, str]] = {}
    for path in sorted(directory.glob("*.csv")):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                unique[(row["Order ID"], row["Time"])] = row
    return sorted(unique.values(), key=lambda row: row["Time"])


def replay(account: ExchangeAccount, rows: Iterable[dict[str, str]],
           deposit_lots: DepositLots) -> None:
    """Apply history rows (chronological) to the account."""
    for row in rows:
        category, at = row["Category"], _time(row)
        if category == "Deposit":
            _deposit(account, row, at, deposit_lots)
        elif category in ("Buy", "Spot Trading"):
            _trade(account, row, at)
        elif category == "Distribution":
            account.reward(row["Primary Asset"], _amount(row, "Realized Amount For Primary Asset"),
                           _amount(row, "Realized Amount for Primary Asset in USD"), at)
        elif category == "Withdrawal":
            _withdraw(account, row, at)
        else:
            raise BinanceFormatError(f"unknown Binance category {category!r} at {row['Time']}")


def _deposit(account: ExchangeAccount, row: dict[str, str], at: datetime,
             deposit_lots: DepositLots) -> None:
    ticker = row["Primary Asset"]
    if ticker == FIAT:
        return
    quantity = _amount(row, "Realized Amount For Primary Asset")
    account.deposit(ticker, quantity, deposit_lots(ticker, quantity, at))


def _trade(account: ExchangeAccount, row: dict[str, str], at: datetime) -> None:
    """``Buy`` with base USD pays the base; ``Spot Trading`` buys the base with the quote."""
    base, quote = row["Base Asset"], row["Quote Asset"]
    base_amount = _amount(row, "Realized Amount For Base Asset")
    base_usd = _amount(row, "Realized Amount For Base Asset In USD")
    quote_amount = _amount(row, "Realized Amount for Quote Asset")
    fee_amount = _amount(row, "Realized Amount for Fee Asset")
    fee_usd = _amount(row, "Realized Amount for Fee Asset in USD")
    if base == FIAT:
        account.buy(quote, quote_amount, base_usd, at)
        return
    # Fee is withheld from the bought base asset and reduces the amount realized.
    received = base_amount - fee_amount if row["Fee Asset"] == base else base_amount
    account.trade(Trade(quote, quote_amount, base_usd - fee_usd, base, received, at),
                  reference=f"{NAME} {quote}->{base}")


def _withdraw(account: ExchangeAccount, row: dict[str, str], at: datetime) -> None:
    ticker = row["Primary Asset"]
    fee = _amount(row, "Realized Amount for Fee Asset")
    if fee and row["Fee Asset"] == ticker:
        account.fee(ticker, fee, _amount(row, "Realized Amount for Fee Asset in USD"), at,
                    reference=f"{NAME} withdrawal fee")
    account.send(ticker, _amount(row, "Realized Amount For Primary Asset"), at)


def _amount(row: dict[str, str], column: str) -> Decimal:
    text = row.get(column, "").strip()
    return Decimal(text) if text else Decimal(0)


def _time(row: dict[str, str]) -> datetime:
    return datetime.strptime(row["Time"], TIME_FORMAT).replace(tzinfo=UTC)
