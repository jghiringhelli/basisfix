"""Extra summary sections: per-year totals, delta vs a baseline run, review highlights."""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from basisfix.models import Disposal, IncomeItem, ReviewItem, Term

CENT = Decimal("0.01")
BASELINE_DATE_FORMAT = "%m/%d/%Y"
# Review reasons that are informational only (no CPA decision needed).
_ROUTINE_REASONS = ("SPAM:",)

# (year, metric) -> USD, metric in {"SHORT", "LONG", "INCOME"}
YearTotals = dict[tuple[int, str], Decimal]


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT))


def year_totals(disposals: list[Disposal], income: list[IncomeItem]) -> YearTotals:
    """Gain per (year, term) and ordinary income per year."""
    totals: YearTotals = defaultdict(Decimal)
    for disposal in disposals:
        totals[(disposal.sold.year, disposal.term.value)] += disposal.gain_usd
    for item in income:
        totals[(item.timestamp.year, "INCOME")] += item.value_usd
    return dict(totals)


def load_baseline(directory: Path | None) -> YearTotals | None:
    """Read per-year totals of a previous run from its form8949.csv and income.csv."""
    if directory is None or not (directory / "form8949.csv").exists():
        return None
    totals: YearTotals = defaultdict(Decimal)
    with (directory / "form8949.csv").open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            year = datetime.strptime(row["date_sold"], BASELINE_DATE_FORMAT).year
            totals[(year, row["term"])] += Decimal(row["gain"])
    income_path = directory / "income.csv"
    if income_path.exists():
        with income_path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                year = datetime.strptime(row["date"], BASELINE_DATE_FORMAT).year
                totals[(year, "INCOME")] += Decimal(row["value_usd"])
    return dict(totals)


def delta_lines(current: YearTotals, baseline: YearTotals | None) -> list[str]:
    """Markdown table: this run vs the baseline per year and metric."""
    if baseline is None:
        return ["No baseline run supplied."]
    lines = ["| Year | Metric | Previous (Arbitrum only) | Now | Delta |",
             "|---|---|---:|---:|---:|"]
    labels = {Term.SHORT.value: "Short-term gain", Term.LONG.value: "Long-term gain",
              "INCOME": "Ordinary income"}
    for year, metric in sorted(set(current) | set(baseline)):
        before = baseline.get((year, metric), Decimal(0))
        now = current.get((year, metric), Decimal(0))
        lines.append(f"| {year} | {labels[metric]} | {_money(before)} | {_money(now)} "
                     f"| {_money(now - before)} |")
    return lines


def review_lines(review: list[ReviewItem]) -> list[str]:
    """Group review items needing a decision by reason prefix, with their USD total."""
    groups: dict[str, list[ReviewItem]] = defaultdict(list)
    for item in review:
        if item.reason.startswith(_ROUTINE_REASONS):
            continue
        groups[item.reason.split(":")[0]].append(item)
    lines = ["| Kind | Items | USD value |", "|---|---:|---:|"]
    for kind, items in sorted(groups.items()):
        total = sum((abs(item.value_usd) for item in items), Decimal(0))
        lines.append(f"| {kind} | {len(items)} | {_money(total)} |")
    noted = [item for item in review if ";" in item.reason]
    if noted:
        lines += ["", "Items with taxpayer-supplied context:"]
        lines += [f"- {item.timestamp:%Y-%m-%d} {item.quantity:.6f} {item.asset_class} "
                  f"(${_money(item.value_usd)}): {item.reason}" for item in noted]
    spam = sum(1 for item in review if item.reason.startswith(_ROUTINE_REASONS))
    if spam:
        lines += ["", f"{spam} spam/airdrop token receipts ignored at zero value."]
    return lines
