"""Tests for the LP basis carryover policy (BasisTransit / TransitRegistry)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from basisfix.carryover import LP_CARRYOVER_FLAG, BasisTransit, TransitRegistry
from basisfix.ledger import Ledger
from basisfix.models import EventKind, Term
from tests.test_lots import FixedPriceOracle

BOUGHT = datetime(2024, 6, 1, tzinfo=UTC)
DEPOSIT = datetime(2025, 3, 1, tzinfo=UTC)
WITHDRAW = datetime(2025, 9, 1, tzinfo=UTC)
POSITION = "UNIV3#7"


def _ledger_with_eth() -> Ledger:
    ledger = Ledger(FixedPriceOracle({"ETH": Decimal(3000)}))
    ledger.acquire("ETH", Decimal(1), Decimal(2000), BOUGHT)
    return ledger


def _deposit(ledger: Ledger) -> None:
    transit = BasisTransit(ledger, "0xdeposit", DEPOSIT)
    transit.contribute_lots("ETH", Decimal(1), Decimal(3000))
    transit.contribute_lots("USD", Decimal(3000), Decimal(3000))
    transit.claim(POSITION, Decimal(100), Decimal(6000))
    transit.settle()


def test_deposit_is_not_a_disposal_and_carries_basis_and_dates() -> None:
    ledger = _ledger_with_eth()
    _deposit(ledger)
    assert ledger.report.disposals == []
    assert ledger.book.balance("ETH") == 0
    assert ledger.book.balance(POSITION) == Decimal(100)
    assert ledger.book.total_basis(POSITION) == Decimal(5000)
    consumed = ledger.book.consume(POSITION, Decimal(100)).slices
    assert min(piece.acquired for piece in consumed) == BOUGHT


def test_withdraw_to_tokens_moves_basis_back_without_gain() -> None:
    ledger = _ledger_with_eth()
    _deposit(ledger)
    transit = BasisTransit(ledger, "0xwithdraw", WITHDRAW)
    transit.contribute_lots(POSITION, Decimal(100), Decimal(9000))
    transit.claim("ETH", Decimal(3), Decimal(9000))
    transit.settle()
    assert ledger.report.disposals == []
    assert ledger.book.balance("ETH") == Decimal(3)
    assert ledger.book.total_basis("ETH") == Decimal(5000)


def test_stablecoin_payout_realizes_pro_rata_gain_keeping_holding_period() -> None:
    ledger = _ledger_with_eth()
    _deposit(ledger)
    transit = BasisTransit(ledger, "0xwithdraw", WITHDRAW)
    transit.contribute_lots(POSITION, Decimal(100), Decimal(8000))
    transit.claim("ETH", Decimal(1), Decimal(4000))
    transit.claim("USD", Decimal(4000), Decimal(4000))
    transit.settle()
    rows = ledger.report.disposals
    assert sum(row.basis_usd for row in rows) == Decimal(2500)
    assert sum(row.proceeds_usd for row in rows) == Decimal(4000)
    assert all(row.source is EventKind.LP_TO_USD for row in rows)
    assert all(LP_CARRYOVER_FLAG in row.flags for row in rows)
    old_slice = next(row for row in rows if row.acquired == BOUGHT)
    assert old_slice.term is Term.LONG
    assert ledger.book.total_basis("ETH") == Decimal(2500)


def test_taxed_fees_add_basis_to_the_container() -> None:
    ledger = _ledger_with_eth()
    transit = BasisTransit(ledger, "0xcollect", DEPOSIT)
    transit.contribute_lots("ETH", Decimal(1), Decimal(3000))
    transit.contribute_basis(Decimal(300))
    transit.claim("ETH", Decimal("1.1"), Decimal(3300))
    transit.settle()
    assert ledger.book.total_basis("ETH") == Decimal(2300)
    assert ledger.report.disposals == []


def test_shortfall_enters_with_zero_basis_marked_estimated() -> None:
    ledger = Ledger(FixedPriceOracle({"ETH": Decimal(3000)}))
    transit = BasisTransit(ledger, "0xdeposit", DEPOSIT)
    transit.contribute_lots("ETH", Decimal(1), Decimal(3000))
    transit.claim(POSITION, Decimal(10), Decimal(3000))
    transit.settle()
    (piece,) = ledger.book.consume(POSITION, Decimal(10)).slices
    assert piece.basis_usd == 0
    assert piece.estimated


def test_split_quantities_sum_exactly_to_the_claim() -> None:
    ledger = Ledger(FixedPriceOracle({"ETH": Decimal(3000)}))
    for day in range(3):
        ledger.acquire("ETH", Decimal(1), Decimal(1000), BOUGHT + timedelta(days=day))
    transit = BasisTransit(ledger, "0xdeposit", DEPOSIT)
    transit.contribute_lots("ETH", Decimal(3), Decimal(9000))
    transit.claim(POSITION, Decimal(1), Decimal(9000))
    transit.settle()
    assert ledger.book.consume(POSITION, Decimal(1)).shortfall == 0
    assert ledger.book.assets() == []


def test_basis_without_outflow_goes_to_review() -> None:
    ledger = _ledger_with_eth()
    transit = BasisTransit(ledger, "0xburn", DEPOSIT)
    transit.contribute_lots("ETH", Decimal(1), Decimal(3000))
    transit.settle()
    assert len(ledger.report.review) == 1


def test_registry_opens_transits_only_for_eligible_transactions() -> None:
    registry = TransitRegistry(_ledger_with_eth(), frozenset({"0xlp"}))
    registry.begin("0xswap", DEPOSIT)
    assert registry.for_tx("0xswap") is None
    registry.settle()
    registry.begin("0xlp", DEPOSIT + timedelta(hours=1))
    assert registry.for_tx("0xlp") is not None
    registry.settle()
    assert registry.for_tx("0xlp") is None
