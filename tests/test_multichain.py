"""Tests for multi-chain/multi-wallet reconstruction: transfer matching, one global lot
book, chain registry and documented-income overrides."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tests.test_lots import FixedPriceOracle

from basisfix.chains import ARBITRUM, BASE, CHAINS, ETHEREUM
from basisfix.classifier import ClassifierScope, TxCategory, classify
from basisfix.exchange_account import ExchangeWithdrawal
from basisfix.ledger import Ledger, Sale
from basisfix.lots import LotSlice
from basisfix.models import EventKind, Term, TxFlow
from basisfix.transfers import FLAG_BRIDGE_SWAP, Leg, TransferHandler, plan_transfers
from basisfix.valuation import fill_unpriced
from basisfix.wallet_processor import WalletContext, WalletProcessor

MAIN = "0x1111111111111111111111111111111111111111"
MINOR = "0x2222222222222222222222222222222222222222"
FRIEND = "0x" + "f" * 40
BRIDGE_PEER = "0x" + "b" * 40
BOUGHT = datetime(2024, 1, 10, tzinfo=UTC)
BRIDGED = datetime(2025, 1, 26, tzinfo=UTC)
PRICES = {"ETH": Decimal(3000), "BTC": Decimal(60000), "POL": Decimal("0.5")}


def make_flow(tx: str, asset: str, quantity: str, at: datetime,
              peer: str = BRIDGE_PEER) -> TxFlow:
    """Build a wallet flow with one counterparty."""
    return TxFlow(tx, at, asset, Decimal(quantity), frozenset({peer}), frozenset({asset}))


def leg(location: str, flow: TxFlow, bridge: bool = True) -> Leg:
    """Leg at ``chain:wallet``."""
    chain, wallet = location.split(":")
    return Leg(location, chain, wallet, flow, bridge)


def market_value(asset: str, quantity: Decimal, at: datetime) -> Decimal:
    """Valuer at fixed prices (USD = quantity)."""
    return quantity * PRICES.get(asset, Decimal(1))


def test_bridge_pair_carries_basis_and_acquisition_date_across_chains() -> None:
    ledger = Ledger(FixedPriceOracle(PRICES))
    ledger.acquire("ETH", Decimal(1), Decimal(1500), BOUGHT)
    out = make_flow("0xout", "ETH", "-1", BRIDGED)
    arrival = make_flow("0xin", "ETH", "0.998", BRIDGED + timedelta(minutes=2))
    plan = plan_transfers([leg("arbitrum:main", out), leg("base:main", arrival)], [],
                          market_value)
    handler = TransferHandler(ledger, plan)

    assert handler.handle("arbitrum:main", out) and handler.handle("base:main", arrival)
    ledger.dispose(Sale("ETH", Decimal("0.998"), Decimal(2994), BRIDGED + timedelta(days=1),
                        EventKind.SWAP_OUT, "0xsell"))

    (row,) = ledger.report.disposals
    assert row.basis_usd == Decimal(1500)  # bridge fee absorbed into basis
    assert row.acquired == BOUGHT and row.term is Term.LONG


def test_bridge_is_not_matched_to_arrival_outside_time_window() -> None:
    out = make_flow("0xout", "ETH", "-1", BRIDGED)
    late = make_flow("0xin", "ETH", "1", BRIDGED + timedelta(days=1))
    plan = plan_transfers([leg("arbitrum:main", out), leg("base:main", late)], [],
                          market_value)
    assert not plan.same_asset


def test_bridge_with_conversion_disposes_sent_asset_and_opens_lot_at_received_value() -> None:
    ledger = Ledger(FixedPriceOracle(PRICES))
    ledger.acquire("ETH", Decimal("0.01"), Decimal(20), BOUGHT)
    out = make_flow("0xout", "ETH", "-0.01", BRIDGED)
    arrival = make_flow("0xin", "POL", "59", BRIDGED + timedelta(minutes=1))
    plan = plan_transfers([leg("arbitrum:main", out), leg("polygon:main", arrival)], [],
                          market_value)
    handler = TransferHandler(ledger, plan)
    handler.handle("arbitrum:main", out)
    handler.handle("polygon:main", arrival)

    (row,) = ledger.report.disposals
    assert row.proceeds_usd == Decimal("29.5") and FLAG_BRIDGE_SWAP in row.flags
    assert ledger.book.total_basis("POL") == Decimal("29.5")


def test_exchange_withdrawal_restores_exchange_lots_on_chain() -> None:
    ledger = Ledger(FixedPriceOracle(PRICES))
    slices = (LotSlice(Decimal("0.5"), Decimal(250), BOUGHT, False),)
    withdrawal = ExchangeWithdrawal("Coinbase", BRIDGED, "ETH", Decimal("0.5"), slices)
    arrival = make_flow("0xcb", "ETH", "0.4995", BRIDGED + timedelta(minutes=3))
    plan = plan_transfers([leg("arbitrum:main", arrival, bridge=False)], [withdrawal],
                          market_value)

    assert TransferHandler(ledger, plan).handle("arbitrum:main", arrival)
    assert ledger.book.total_basis("ETH") == Decimal(250)
    assert ledger.book.balance("ETH") == Decimal("0.4995")


def test_one_lot_book_applies_fifo_across_chains() -> None:
    ledger = Ledger(FixedPriceOracle(PRICES))
    ledger.acquire("ETH", Decimal(1), Decimal(1000), BOUGHT)  # bought on Ethereum
    ledger.acquire("ETH", Decimal(1), Decimal(3000), BRIDGED)  # bought on Arbitrum
    ledger.dispose(Sale("ETH", Decimal(1), Decimal(3000), BRIDGED + timedelta(days=2),
                        EventKind.SWAP_OUT, "0xbase-sale"))
    (row,) = ledger.report.disposals
    assert row.basis_usd == Decimal(1000) and row.term is Term.LONG


def test_documented_payment_is_ordinary_income_with_fmv_basis() -> None:
    ledger = Ledger(FixedPriceOracle(PRICES))
    receipt = make_flow("0xpayment", "BTC", "0.01", BRIDGED, peer=FRIEND)
    context = WalletContext(MAIN, {}, {}, frozenset(), location="ethereum:0x1111",
                            income_notes={"0xpayment": "payment for services"})
    categories = WalletProcessor(ledger, context).run([receipt], {})

    (income,) = ledger.report.income
    assert categories["0xpayment"] is TxCategory.OTHER_INCOME
    assert income.source is EventKind.OTHER_INCOME and income.value_usd == Decimal(600)
    assert ledger.book.total_basis("BTC") == Decimal(600)


def test_transfer_between_own_wallets_is_classified_as_own_transfer() -> None:
    flows = [make_flow("0xself", "ETH", "-0.001", BRIDGED, peer=MINOR)]
    scope = ClassifierScope(ETHEREUM, frozenset({MAIN, MINOR}))
    assert classify(flows, {"to": MINOR, "input": "0x"}, {}, MAIN, scope) \
        is TxCategory.OWN_TRANSFER


def test_registry_has_chain_specific_contracts() -> None:
    assert set(CHAINS) >= {"arbitrum", "ethereum", "base", "polygon"}
    assert BASE.npm == "0x03a520b32c04bf3beef7beb72e919cf822ed34f1"
    assert ETHEREUM.npm == "0xc36442b4a4522e871399cd717abdd847ab11fe88"
    assert "0x09aea4b2242abc8bb4bb78d537a67a245a7bec64" in BASE.bridge_contracts
    assert "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad" in BASE.swap_contracts
    assert ARBITRUM.aave_pool and BASE.aave_pool is None


def test_fill_unpriced_values_unknown_token_from_the_other_leg() -> None:
    flows = [make_flow("0xs", "ETH", "-0.01", BRIDGED), make_flow("0xs", "ZIG", "250", BRIDGED)]
    values = fill_unpriced({"ETH": Decimal(30), "ZIG": None}, flows, Decimal(0))
    assert values["ZIG"] == Decimal(30)
