"""Read broker Form 1099-DA rows from CSV (broker export or the basisfix template).

Brokers name their columns differently, so headers are matched against aliases after
lower-casing and dropping non-alphanumerics (``"Date sold or disposed"`` ->
``datesoldordisposed``). Template header::

    asset,units,date_sold,proceeds,cost_basis,basis_reported_to_irs
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from basisfix.exchange_account import exchange_asset

COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "asset": ("asset", "assetname", "digitalasset", "nameofdigitalasset", "ticker", "symbol",
              "currency", "code", "box1a", "box1b"),
    "units": ("units", "numberofunits", "quantity", "amount", "box1c"),
    "sold": ("datesold", "datesoldordisposed", "dispositiondate", "datedisposed", "soldon",
             "box1e"),
    "proceeds": ("proceeds", "grossproceeds", "box1f"),
    "basis": ("costbasis", "basis", "costorotherbasis", "box1g"),
    "reported": ("basisreportedtoirs", "basisreported", "reportedtoirs", "covered"),
}
REQUIRED_COLUMNS = ("asset", "units", "sold", "proceeds")
DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S")
TRUE_WORDS = frozenset({"y", "yes", "true", "1", "x", "covered", "reported"})
FALSE_WORDS = frozenset({"n", "no", "false", "0", "", "noncovered", "notreported"})


class Form1099DAError(ValueError):
    """A 1099-DA file cannot be read; carries the file and row for the user."""

    def __init__(self, path: Path, row: int, reason: str) -> None:
        """Build the error.

        Args:
            path: File being read.
            row: 1-based CSV line (1 = header).
            reason: What is wrong.
        """
        super().__init__(f"{path.name} line {row}: {reason}")
        self.path, self.row, self.reason = path, row, reason


@dataclass(frozen=True)
class BrokerSale:
    """One disposal as reported by a broker on Form 1099-DA.

    Attributes:
        broker: Broker name (must match the exchange name used for its exports).
        asset: Exchange-local asset key (see :func:`exchange_asset`).
        units: Number of units sold (box 1c).
        sold: Date sold or disposed (box 1e).
        proceeds_usd: Gross proceeds (box 1f).
        reported_basis_usd: Cost basis shown (box 1g), or None when blank.
        basis_reported_to_irs: Whether the form says basis was reported to the IRS.
        basis_flag_assumed: True when the file had no "reported" column and the flag was
            inferred from the basis being present (the CPA should confirm it).
        line: Source CSV line, for traceability.
    """

    broker: str
    asset: str
    units: Decimal
    sold: date
    proceeds_usd: Decimal
    reported_basis_usd: Decimal | None
    basis_reported_to_irs: bool
    basis_flag_assumed: bool
    line: int


def _normalize(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", header.lower())


def _column_map(path: Path, headers: list[str]) -> dict[str, str]:
    normalized = {_normalize(h): h for h in headers}
    found = {field: next((normalized[a] for a in aliases if a in normalized), None)
             for field, aliases in COLUMN_ALIASES.items()}
    missing = [field for field in REQUIRED_COLUMNS if found[field] is None]
    if missing:
        raise Form1099DAError(path, 1, f"missing column(s) {missing}; headers were {headers}")
    return {field: column for field, column in found.items() if column is not None}


def parse_money(text: str) -> Decimal | None:
    """Parse ``$1,234.50`` / ``(12.00)`` / blank into Decimal (blank -> None)."""
    cleaned = text.strip().replace("$", "").replace(",", "")
    if cleaned in ("", "-", "--"):
        return None
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    value = Decimal(cleaned.strip("()"))
    return -value if negative else value


def parse_date(text: str) -> date:
    """Parse the date formats brokers use; raises ValueError when none matches."""
    cleaned = text.strip().replace("Z", "")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognized date {text!r}")


def _parse_flag(text: str) -> bool:
    word = _normalize(text)
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ValueError(f"unrecognized basis-reported value {text!r}")


def _row(record: dict[str, str], columns: dict[str, str], broker: str, line: int) -> BrokerSale:
    units = parse_money(record[columns["units"]])
    proceeds = parse_money(record[columns["proceeds"]])
    if units is None or units <= 0 or proceeds is None:
        raise ValueError("units must be positive and proceeds present")
    basis = parse_money(record[columns["basis"]]) if "basis" in columns else None
    assumed = "reported" not in columns
    reported = basis is not None if assumed else _parse_flag(record[columns["reported"]])
    if reported and basis is None:
        raise ValueError("basis marked as reported to the IRS but no basis amount")
    return BrokerSale(broker, exchange_asset(record[columns["asset"]].strip()), units,
                      parse_date(record[columns["sold"]]), proceeds, basis, reported,
                      assumed and reported, line)


def read_1099da(path: Path, broker: str) -> list[BrokerSale]:
    """Read every disposal row of one broker's 1099-DA CSV.

    Args:
        path: CSV file.
        broker: Broker name, e.g. ``Coinbase`` (as used for its exchange exports).

    Returns:
        Rows in file order.

    Raises:
        Form1099DAError: On a missing column or an unreadable row.
    """
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = _column_map(path, list(reader.fieldnames or []))
        sales = []
        for line, record in enumerate(reader, start=2):
            if not any((value or "").strip() for value in record.values()):
                continue
            try:
                sales.append(_row(record, columns, broker, line))
            except (ValueError, InvalidOperation) as error:
                raise Form1099DAError(path, line, str(error)) from error
    return sales
