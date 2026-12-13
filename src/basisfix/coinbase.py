"""Coinbase "All Accounts" statement CSV loader: replays rows into an ExchangeAccount."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from basisfix.exchange_account import ExchangeAccount, Trade

STATEMENT_GLOB = "Coinbase-Statement_All-Accounts_*.csv"
HEADER_PREFIX = "ID,"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"
BUY_TYPES = frozenset({"Buy", "Advanced Trade Buy"})
RECEIVE_TYPES = frozenset({"Receive"})
REWARD_TYPES = frozenset({"Staking Income", "Reward Income", "Learning Reward", "Inflation Reward"})
SEND_TYPES = frozenset({"Send", "Withdrawal"})
CONVERT_TYPE = "Convert"
# Internal bookkeeping rows that move units between Coinbase sub-accounts of the same asset.
IGNORED_TYPES = frozenset({
    "Asset Migration", "Retail Staking Transfer", "Retail Unstaking Transfer",
    "Retail Eth2 Deprecation",
})
NAME = "Coinbase"


class CoinbaseFormatError(ValueError):
    """A statement row has an unknown transaction type or malformed value."""


def money(text: str) -> Decimal:
    """Parse ``"$1,234.50"`` / ``"-$0.97"`` as an absolute Decimal (empty = 0)."""
    cleaned = text.replace("$", "").replace(",", "").replace("-", "").strip()
    return Decimal(cleaned) if cleaned else Decimal(0)


def read_statement(path: Path) -> list[dict[str, str]]:
    """Return the data rows of one statement (lines above the ``ID,`` header are skipped)."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith(HEADER_PREFIX)),
                 None)
    if start is None:
        return []
    return list(csv.DictReader(io.StringIO("\n".join(lines[start:]))))


def load_rows(directory: Path) -> list[dict[str, str]]:
    """Return all statement rows of a directory in chronological order."""
    rows = [row for path in sorted(directory.glob(STATEMENT_GLOB)) for row in read_statement(path)]
    return sorted(rows, key=lambda row: row["Timestamp"])


def replay(account: ExchangeAccount, rows: Iterable[dict[str, str]]) -> None:
    """Apply statement rows (chronological) to the account."""
    pending_convert: dict[str, str] | None = None
    for row in rows:
        kind = row["Transaction Type"]
        if kind in IGNORED_TYPES:
            continue
        if kind == CONVERT_TYPE:
            if pending_convert is None:
                pending_convert = row
                continue
            _convert(account, pending_convert, row)
            pending_convert = None
            continue
        _apply(account, row, kind)
    if pending_convert is not None:
        raise CoinbaseFormatError(f"unpaired Convert row {pending_convert['ID']}")


def _apply(account: ExchangeAccount, row: dict[str, str], kind: str) -> None:
    asset, quantity, at = row["Asset"], abs(Decimal(row["Quantity Transacted"])), _time(row)
    if kind in BUY_TYPES:
        account.buy(asset, quantity, money(row["Total (inclusive of fees and/or spread)"]), at)
    elif kind in RECEIVE_TYPES:
        account.receive(asset, quantity, money(row["Subtotal"]), at)
    elif kind in REWARD_TYPES:
        account.reward(asset, quantity, money(row["Subtotal"]), at)
    elif kind in SEND_TYPES:
        account.send(asset, quantity, at, row.get("Recipient Address", ""))
    else:
        raise CoinbaseFormatError(f"unknown Coinbase transaction type {kind!r} ({row['ID']})")


def _convert(account: ExchangeAccount, first: dict[str, str], second: dict[str, str]) -> None:
    """A Convert is two rows: the sold asset (negative quantity) and the bought one."""
    sold, bought = sorted((first, second), key=lambda row: Decimal(row["Quantity Transacted"]))
    if Decimal(sold["Quantity Transacted"]) >= 0 or Decimal(bought["Quantity Transacted"]) <= 0:
        raise CoinbaseFormatError(f"malformed Convert pair {first['ID']}/{second['ID']}")
    proceeds = money(bought["Subtotal"])
    account.trade(Trade(sold["Asset"], abs(Decimal(sold["Quantity Transacted"])), proceeds,
                        bought["Asset"], Decimal(bought["Quantity Transacted"]), _time(bought)),
                  reference=f"Coinbase convert {sold['Asset']}->{bought['Asset']}")


def _time(row: dict[str, str]) -> datetime:
    return datetime.strptime(row["Timestamp"], TIME_FORMAT).replace(tzinfo=UTC)
