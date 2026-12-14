"""Form 1099-DA ingest, matching to reconstructed sales, and Form 8949 line generation."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from basisfix.form1099da import Form1099DAError, read_1099da
from basisfix.form8949_da import FLAG_REPORTED_ASSUMED, FLAG_STABLECOIN_AT_PAR, lines_for
from basisfix.ledger import FLAG_NO_BASIS
from basisfix.models import Disposal, EventKind, Term
from basisfix.reconcile_1099da import reconcile_1099da
from basisfix.report_1099da import write_1099da_outputs

SOLD = datetime(2025, 6, 10, 15, tzinfo=UTC)
BROKER_HEADER = ("Name of digital asset,Number of units,Date sold or disposed,Proceeds,"
                 "Cost or other basis,Basis reported to IRS\n")


def write(tmp_path: Path, body: str, header: str = BROKER_HEADER) -> Path:
    path = tmp_path / "1099da.csv"
    path.write_text("\ufeff" + header + body, encoding="utf-8")
    return path


def lot(quantity: str, basis: str, proceeds: str, *, acquired: datetime | None = None,
        sold: datetime = SOLD, ref: str = "t1", flags: tuple[str, ...] = ("Coinbase",),
        asset: str = "ETH") -> Disposal:
    acquired = acquired or datetime(2025, 1, 5, tzinfo=UTC)
    term = Term.LONG if (sold - acquired).days > 365 else Term.SHORT
    return Disposal(f"{quantity} {asset}", acquired, sold, Decimal(proceeds), Decimal(basis),
                    term, EventKind.EXCHANGE_DISPOSAL, ref, flags, asset, Decimal(quantity))


def one_match(tmp_path: Path, row: str, slices: list[Disposal]):
    reconciliation = reconcile_1099da(read_1099da(write(tmp_path, row), "Coinbase"), slices)
    assert len(reconciliation.matches) == 1
    return lines_for(reconciliation.matches[0])


def test_reads_broker_headers_money_and_aliases(tmp_path: Path) -> None:
    rows = read_1099da(write(tmp_path, 'ETH2,1.5,06/10/2025,"$4,500.25",,N\n'), "Coinbase")
    assert rows[0].asset == "ETH" and rows[0].units == Decimal("1.5")
    assert rows[0].proceeds_usd == Decimal("4500.25") and rows[0].sold == date(2025, 6, 10)
    assert rows[0].reported_basis_usd is None and not rows[0].basis_reported_to_irs


def test_missing_column_and_bad_row_name_the_line(tmp_path: Path) -> None:
    with pytest.raises(Form1099DAError, match="line 1"):
        read_1099da(write(tmp_path, "", header="asset,units,proceeds\n"), "Coinbase")
    with pytest.raises(Form1099DAError, match="line 3"):
        read_1099da(write(tmp_path, "ETH,1,2025-06-10,100,,N\nETH,1,2025-06-10,100,,Y\n"), "X")


def test_reported_flag_is_inferred_and_marked_when_column_absent(tmp_path: Path) -> None:
    path = write(tmp_path, "ETH,1,2025-06-10,3000,2900\n",
                 header="asset,units,date_sold,proceeds,cost_basis\n")
    row = read_1099da(path, "Coinbase")[0]
    assert row.basis_reported_to_irs and row.basis_flag_assumed


def test_unreported_basis_goes_to_box_h_with_traced_basis(tmp_path: Path) -> None:
    [line] = one_match(tmp_path, "ETH,1,06/10/2025,3000,,N\n", [lot("1", "1800", "3000")])
    assert (line.box, line.basis, line.code, line.adjustment) == ("H", Decimal("1800.00"), "",
                                                                  Decimal(0))
    assert line.gain == Decimal("1200.00")


@pytest.mark.parametrize("reported,adjustment", [("0", "-1800.00"), ("2500", "700.00")])
def test_wrong_reported_basis_keeps_column_e_and_adjusts_with_code_b(
        tmp_path: Path, reported: str, adjustment: str) -> None:
    [line] = one_match(tmp_path, f"ETH,1,06/10/2025,3000,{reported},Y\n",
                       [lot("1", "1800", "3000")])
    assert (line.box, line.basis, line.code) == ("G", Decimal(reported), "B")
    assert line.adjustment == Decimal(adjustment) and line.gain == Decimal("1200.00")


def test_correct_reported_basis_needs_no_code(tmp_path: Path) -> None:
    [line] = one_match(tmp_path, "ETH,1,06/10/2025,3000,1800,Y\n", [lot("1", "1800", "3000")])
    assert (line.box, line.code, line.adjustment) == ("G", "", Decimal(0))


def test_sale_straddling_one_year_splits_into_short_and_long_lines(tmp_path: Path) -> None:
    old = lot("1", "500", "1500", acquired=datetime(2023, 1, 1, tzinfo=UTC))
    new = lot("1", "1400", "1500")
    lines = one_match(tmp_path, "ETH,2,06/10/2025,3001.01,,N\n", [old, new])
    assert [line.box for line in lines] == ["H", "K"]
    assert sum(line.proceeds for line in lines) == Decimal("3001.01")
    assert sum(line.basis for line in lines) == Decimal("1900.00")


def test_untraceable_units_keep_zero_basis_and_flag(tmp_path: Path) -> None:
    gap = lot("1", "0", "3000", flags=("Coinbase", FLAG_NO_BASIS))
    [line] = one_match(tmp_path, "ETH,1,06/10/2025,3000,,N\n", [gap])
    assert line.basis == 0 and FLAG_NO_BASIS in line.flags


def test_matching_tolerates_one_day_and_rounding_and_reports_leftovers(tmp_path: Path) -> None:
    rows = read_1099da(write(tmp_path, "ETH,1.0001,06/11/2025,3000,,N\nBTC,1,06/10/2025,9,,N\n"),
                       "Coinbase")
    near = lot("1", "1800", "3000")
    far = lot("1.2", "2000", "3600", ref="t2")
    elsewhere = lot("1", "1800", "3000", ref="t3", flags=("Binance.US",))
    result = reconcile_1099da(rows, [near, far, elsewhere])
    assert [m.slices for m in result.matches] == [(near,)]
    assert [r.asset for r in result.unmatched_broker] == ["BTC"]
    assert [s.slices for s in result.unmatched_engine] == [(far,)]
    assert result.matched_slices == frozenset({near})


def test_stablecoin_rows_are_valued_at_par(tmp_path: Path) -> None:
    [line] = one_match(tmp_path, "USDC,500,06/10/2025,500,0,Y\n", [])
    assert line.flags == (FLAG_STABLECOIN_AT_PAR,) and line.gain == 0
    assert (line.basis, line.code, line.adjustment) == (Decimal("0.00"), "B", Decimal("-500.00"))


def test_outputs_and_note_count_adjustments(tmp_path: Path) -> None:
    path = write(tmp_path, "ETH,1,06/10/2025,3000,0,Y\nSOL,1,06/10/2025,9,,N\n")
    reconciliation = reconcile_1099da(read_1099da(path, "Coinbase"), [lot("1", "1800", "3000")])
    note = write_1099da_outputs(reconciliation, tmp_path / "out").read_text(encoding="utf-8")
    assert "code B (broker basis incorrect): 1" in note
    assert "1099-DA rows without a matching sale: 1" in note
    csv_text = (tmp_path / "out" / "form8949_1099da.csv").read_text(encoding="utf-8")
    assert "G,1 ETH,01/05/2025,06/10/2025,3000.00,0.00,B,-1800.00,1200.00" in csv_text
    assert FLAG_REPORTED_ASSUMED not in csv_text
