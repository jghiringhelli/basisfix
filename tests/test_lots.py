"""Tests for the tax lot book and ledger (FIFO, shortfall, holding term)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from basisfix.ledger import FLAG_NO_BASIS, Ledger, Sale
from basisfix.lots import LotBook, holding_term
from basisfix.models import EventKind, Term

START = datetime(2025, 1, 1, tzinfo=UTC)


class FixedPriceOracle:
    """Stub oracle returning constant prices."""

    def __init__(self, prices: dict[str, Decimal]) -> None:
        self._prices = {"USD": Decimal(1), **prices}

    def usd(self, asset_class: str, timestamp: datetime) -> Decimal:
        return self._prices[asset_class]


def test_consume_takes_oldest_lot_first_and_prorates_basis() -> None:
    book = LotBook()
    book.acquire("ETH", Decimal(2), Decimal(4000), START)
    book.acquire("ETH", Decimal(1), Decimal(3000), START + timedelta(days=1))
    consumption = book.consume("ETH", Decimal(3))
    assert [s.basis_usd for s in consumption.slices] == [Decimal(4000), Decimal(3000)]


def test_partial_consumption_leaves_prorated_remainder() -> None:
    book = LotBook()
    book.acquire("ETH", Decimal(2), Decimal(4000), START)
    partial = book.consume("ETH", Decimal("0.5"))
    assert partial.slices[0].basis_usd == Decimal(1000)
    assert book.balance("ETH") == Decimal("1.5")
    assert book.total_basis("ETH") == Decimal(3000)


def test_consume_reports_shortfall_when_lots_run_out() -> None:
    book = LotBook()
    book.acquire("ETH", Decimal(1), Decimal(2000), START)
    consumption = book.consume("ETH", Decimal("1.25"))
    assert consumption.shortfall == Decimal("0.25")
    assert book.assets() == []


def test_holding_term_is_long_only_after_more_than_one_year() -> None:
    assert holding_term(START, START + timedelta(days=365)) is Term.SHORT
    assert holding_term(START, START + timedelta(days=366)) is Term.LONG


def test_dispose_without_lots_creates_zero_basis_flagged_row() -> None:
    ledger = Ledger(FixedPriceOracle({"ETH": Decimal(2000)}))
    ledger.dispose(Sale("ETH", Decimal(1), Decimal(2000), START, EventKind.SWAP_OUT, "0xa"))
    (row,) = ledger.report.disposals
    assert row.basis_usd == 0
    assert FLAG_NO_BASIS in row.flags
    assert row.gain_usd == Decimal(2000)


def test_dispose_splits_proceeds_across_lots_by_quantity() -> None:
    ledger = Ledger(FixedPriceOracle({"ETH": Decimal(2000)}))
    ledger.acquire("ETH", Decimal(1), Decimal(1000), START)
    ledger.acquire("ETH", Decimal(1), Decimal(3000), START + timedelta(days=400))
    sold_at = START + timedelta(days=401)
    ledger.dispose(Sale("ETH", Decimal(2), Decimal(5000), sold_at, EventKind.SWAP_OUT, "0xb"))
    first, second = ledger.report.disposals
    assert (first.proceeds_usd, first.gain_usd, first.term) == (
        Decimal(2500), Decimal(1500), Term.LONG
    )
    assert (second.proceeds_usd, second.gain_usd, second.term) == (
        Decimal(2500), Decimal(-500), Term.SHORT
    )


def test_dispose_handles_liquidity_quantities_beyond_default_precision() -> None:
    ledger = Ledger(FixedPriceOracle({"UNIV3#1": Decimal(0)}))
    liquidity = Decimal("123456789012345678901234")
    ledger.acquire("UNIV3#1", liquidity, Decimal(5000), START)
    ledger.dispose(Sale("UNIV3#1", liquidity, Decimal(5200), START, EventKind.SWAP_OUT, "0xd"))
    (row,) = ledger.report.disposals
    assert row.gain_usd == Decimal(200)
    assert row.description.startswith("123456789012345678901234.00000000")


def test_stablecoins_are_cash_and_never_create_lots_or_disposals() -> None:
    ledger = Ledger(FixedPriceOracle({}))
    ledger.acquire("USD", Decimal(100), Decimal(100), START)
    ledger.dispose(Sale("USD", Decimal(100), Decimal(100), START, EventKind.SWAP_OUT, "0xc"))
    assert ledger.book.assets() == []
    assert ledger.report.disposals == []
