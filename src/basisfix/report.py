"""Write Form 8949 / income / review CSVs and a Markdown summary."""

from __future__ import annotations

import csv
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from basisfix.carryover import LpPolicy
from basisfix.engine import RunResult
from basisfix.models import Disposal, EventKind, Term
from basisfix.summary_sections import (
    YearTotals,
    delta_lines,
    review_lines,
    year_totals,
)

CENT = Decimal("0.01")
DATE_FORMAT = "%m/%d/%Y"
# 2025+ Form 8949 digital-asset boxes for disposals without a Form 1099-DA.
BOX_BY_TERM = {Term.SHORT: "I", Term.LONG: "L"}
# Exchange disposals reported on Form 1099-DA without basis (Box H/K).
EXCHANGE_BOX_BY_TERM = {Term.SHORT: "H", Term.LONG: "K"}
FLAG_1099_DA = "1099-DA"


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT))


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _box_and_flags(disposal: Disposal) -> tuple[str, str]:
    if disposal.source is EventKind.EXCHANGE_DISPOSAL:
        return EXCHANGE_BOX_BY_TERM[disposal.term], ";".join((*disposal.flags, FLAG_1099_DA))
    return BOX_BY_TERM[disposal.term], ";".join(disposal.flags)


def _form8949_rows(disposals: list[Disposal]) -> list[list[str]]:
    rows = []
    for d in sorted(disposals, key=lambda item: (item.sold, item.tx_hash)):
        box, flags = _box_and_flags(d)
        rows.append([d.description, d.acquired.strftime(DATE_FORMAT), d.sold.strftime(DATE_FORMAT),
                     _money(d.proceeds_usd), _money(d.basis_usd), _money(d.gain_usd),
                     d.term.value, box, d.source.value, d.tx_hash, flags])
    return rows


def write_csvs(result: RunResult, out_dir: Path,
               superseded: frozenset[Disposal] = frozenset()) -> None:
    """Write form8949.csv, income.csv and review.csv into ``out_dir``.

    Args:
        result: Reconstruction result.
        out_dir: Output folder.
        superseded: Disposals already reported through 1099-DA lines (left out of
            form8949.csv so nothing is reported twice).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    report = result.report
    _write_csv(out_dir / "form8949.csv",
               ["description", "date_acquired", "date_sold", "proceeds", "cost_basis", "gain",
                "term", "box", "source", "tx_hash", "flags"],
               _form8949_rows([d for d in report.disposals if d not in superseded]))
    _write_csv(out_dir / "income.csv",
               ["date", "asset", "quantity", "value_usd", "source", "tx_hash", "note"],
               [[i.timestamp.strftime(DATE_FORMAT), i.asset_class, str(i.quantity),
                 _money(i.value_usd), i.source.value, i.tx_hash, i.note]
                for i in sorted(report.income, key=lambda item: item.timestamp)])
    _write_csv(out_dir / "review.csv",
               ["date", "asset", "quantity", "value_usd", "reason", "counterparties", "tx_hash"],
               [[r.timestamp.strftime(DATE_FORMAT), r.asset_class, str(r.quantity),
                 _money(r.value_usd), r.reason, r.counterparties, r.tx_hash]
                for r in sorted(report.review, key=lambda item: item.timestamp)])


def _gains_table(disposals: list[Disposal]) -> list[str]:
    totals: dict[tuple[int, Term], list[Decimal]] = defaultdict(lambda: [Decimal(0)] * 3)
    for d in disposals:
        bucket = totals[(d.sold.year, d.term)]
        bucket[0] += d.proceeds_usd
        bucket[1] += d.basis_usd
        bucket[2] += d.gain_usd
    lines = ["| Year | Term | Proceeds | Basis | Gain/Loss |", "|---|---|---:|---:|---:|"]
    for (year, term), (proceeds, basis, gain) in sorted(totals.items()):
        lines.append(f"| {year} | {term.value} | {_money(proceeds)} | {_money(basis)} "
                     f"| **{_money(gain)}** |")
    return lines


def _source_table(disposals: list[Disposal]) -> list[str]:
    totals: dict[tuple[int, EventKind], Decimal] = defaultdict(Decimal)
    for d in disposals:
        totals[(d.sold.year, d.source)] += d.gain_usd
    lines = ["| Year | Source | Gain/Loss |", "|---|---|---:|"]
    lines += [f"| {year} | {kind.value} | {_money(gain)} |"
              for (year, kind), gain in sorted(totals.items())]
    return lines


def _income_table(result: RunResult) -> list[str]:
    totals: dict[tuple[int, EventKind], Decimal] = defaultdict(Decimal)
    for item in result.report.income:
        totals[(item.timestamp.year, item.source)] += item.value_usd
    lines = ["| Year | Source | USD |", "|---|---|---:|"]
    lines += [f"| {year} | {kind.value} | {_money(value)} |"
              for (year, kind), value in sorted(totals.items())]
    return lines


def _liquidation_lines(result: RunResult) -> list[str]:
    by_tx: dict[str, Decimal] = defaultdict(Decimal)
    for d in result.report.disposals:
        if d.source in (EventKind.LIQUIDATION, EventKind.REVERT_LIQUIDATION):
            by_tx[d.tx_hash] += d.gain_usd
    lines = ["| Date | Kind | Detail | Realized gain/loss | Tx |", "|---|---|---|---:|---|"]
    for item in result.liquidations:
        lines.append(f"| {item.timestamp:%Y-%m-%d} | AAVE | {item.collateral_quantity:.6f} "
                     f"{item.collateral_class} for {item.debt_quantity:.2f} {item.debt_class} "
                     f"| {_money(by_tx.pop(item.tx_hash, Decimal(0)))} | {item.tx_hash} |")
    for tx_hash, gain in by_tx.items():
        lines.append(f"| | Revert Lend | position seized | {_money(gain)} | {tx_hash} |")
    return lines


def _reconciliation_lines(result: RunResult) -> list[str]:
    blocks = sorted({row.block for row in result.reconciliation})
    lines = [f"On-chain balances read at block(s) {', '.join(map(str, blocks))}.", "",
             "Location ALL = one lot book vs all wallets; other rows = ingested flows minus "
             "gas vs that wallet's balance (history completeness).", "",
             "| Location | Class | Book | Chain (held) | Debt | Gate |",
             "|---|---|---:|---:|---:|---|"]
    for row in result.reconciliation:
        book = "cash" if row.book_quantity is None else f"{row.book_quantity:.6f}"
        lines.append(f"| {row.location} | {row.asset_class} | {book} | {row.chain_quantity:.6f} "
                     f"| {row.debt_quantity:.6f} | {'PASS' if row.passes else 'FAIL'} |")
    return lines


def _harvest_lines(result: RunResult, prices: dict[str, Decimal]) -> list[str]:
    lines = ["| Asset | Open qty | Open basis | Market value | Unrealized |",
             "|---|---:|---:|---:|---:|"]
    for asset, quantity in sorted(result.report.open_lots.items()):
        if asset not in prices:
            continue
        basis = result.open_basis.get(asset, Decimal(0))
        value = quantity * prices[asset]
        lines.append(f"| {asset} | {quantity:.6f} | {_money(basis)} | {_money(value)} "
                     f"| {_money(value - basis)} |")
    return lines


# V3 liquidity is an integer; smaller remainders are Decimal-precision dust from splits.
MIN_LIQUIDITY_UNIT = Decimal(1)

_LP_POLICY_TEXT = {
    LpPolicy.DISPOSAL: "LP deposits/withdrawals taxable at FMV",
    LpPolicy.CARRYOVER: "LP deposits/withdrawals non-taxable (basis and holding period carry "
                        "over; gain/loss realized only on stablecoin payouts)",
}


def write_summary(result: RunResult, out_dir: Path, prices: dict[str, Decimal],
                  baseline: YearTotals | None = None) -> Path:
    """Write summary.md and return its path.

    Args:
        result: Reconstruction output.
        out_dir: Output directory.
        prices: Current USD price per asset class (for the harvest table).
        baseline: Per-year totals of a previous run, for the delta table.
    """
    report = result.report
    categories: dict[str, int] = defaultdict(int)
    for category in result.categories.values():
        categories[category.value] += 1
    open_positions = sum(
        1 for asset, quantity in report.open_lots.items()
        if "UNIV3#" in asset and quantity >= MIN_LIQUIDITY_UNIT
    )
    sections = [
        "# On-chain tax reconstruction (draft for CPA review)", "",
        f"Locations: {', '.join(result.locations)}", "",
        f"Arbitrum blocks {result.block_range[0]}-{result.block_range[1]} | "
        f"{len(result.categories)} transactions | {result.position_count} V3 positions "
        f"({open_positions} with open basis) | gas {report.gas_eth:.6f} ETH", "",
        f"Policy: FIFO; {_LP_POLICY_TEXT[result.lp_policy]}; stablecoins as cash; "
        "liquidation proceeds = debt repaid.", "",
        "## Realized capital gains (Form 8949)", *_gains_table(report.disposals), "",
        "### By source", *_source_table(report.disposals), "",
        "## Liquidations", *_liquidation_lines(result), "",
        "## Ordinary income (by type)", *_income_table(result), "",
        "## Change vs previous Arbitrum-only run",
        *delta_lines(year_totals(report.disposals, report.income), baseline), "",
        "## Own-account transfers matched (basis and acquisition date carried)",
        *[f"- {line}" for line in result.transfer_matches], "",
        "## Reconciliation gate (book vs on-chain)", *_reconciliation_lines(result), "",
        "## Open lots at current prices (tax-loss harvest candidates)",
        *_harvest_lines(result, prices), "",
        "## Transaction categories",
        *[f"- {name}: {count}" for name, count in sorted(categories.items())], "",
        f"## Remaining review items: {len(report.review)} (see review.csv)",
        *review_lines(report.review),
    ]
    path = out_dir / "summary.md"
    path.write_text("\n".join(sections) + "\n", encoding="utf-8")
    return path
