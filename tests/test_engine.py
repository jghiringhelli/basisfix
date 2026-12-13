"""Tests for tax classification, wallet-flow processing and V3 position accounting."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tests.test_lots import FixedPriceOracle

from basisfix.classifier import TxCategory, classify
from basisfix.ledger import Ledger
from basisfix.models import (
    EventKind,
    Liquidation,
    PoolTokens,
    PositionEvent,
    RevertLiquidation,
    TxFlow,
)
from basisfix.positions import PositionContext, PositionProcessor
from basisfix.registry import AAVE_POOL, UNISWAP_V3_NPM
from basisfix.wallet_processor import WalletContext, WalletProcessor

WALLET = "0xabcd" + "9" * 32 + "ef01"
POISONER = "0xabcd" + "0" * 32 + "ef01"
FRIEND = "0x" + "1" * 40
UNKNOWN_CONTRACT = "0x" + "2" * 40
ODOS = "0xa669e7a0d4b3e4fa48af2de86bd4cd7126be4e13"
START = datetime(2026, 1, 1, tzinfo=UTC)
ETH_PRICE = Decimal(2000)


def flow(tx: str, asset: str, quantity: str, hour: int = 0, *, peer: str = FRIEND,
         tokens: tuple[str, ...] = ()) -> TxFlow:
    """Build a wallet flow; ``hour`` orders transactions in time."""
    return TxFlow(tx, START + timedelta(hours=hour), asset, Decimal(quantity),
                  frozenset({peer}), frozenset(tokens or (asset,)))


def sent(to: str, data: str = "0x1234") -> dict[str, str]:
    return {"to": to, "input": data}


def run_wallet(flows: list[TxFlow], sent_txs: dict[str, dict[str, str]] | None = None,
               liquidations: dict[str, list[Liquidation]] | None = None) -> Ledger:
    ledger = Ledger(FixedPriceOracle({"ETH": ETH_PRICE}))
    context = WalletContext(WALLET, sent_txs or {}, liquidations or {}, frozenset())
    WalletProcessor(ledger, context).run(flows, {})
    return ledger


def test_classify_prefers_liquidation_over_contract_targets() -> None:
    flows = [flow("0xl", "ETH", "-1", peer=AAVE_POOL)]
    special = {"0xl": TxCategory.LIQUIDATION}
    assert classify(flows, None, special, WALLET) is TxCategory.LIQUIDATION


def test_classify_detects_address_poisoning() -> None:
    flows = [flow("0xp", "USD", "0.000001", peer=POISONER)]
    assert classify(flows, None, {}, WALLET) is TxCategory.POISONING


def test_classify_by_target_and_calldata() -> None:
    swap = [flow("0xs", "ETH", "-1", peer=ODOS)]
    plain = [flow("0xt", "ETH", "-1")]
    mystery = [flow("0xu", "ETH", "-1", peer=UNKNOWN_CONTRACT)]
    assert classify(swap, sent(ODOS), {}, WALLET) is TxCategory.SWAP
    assert classify(plain, sent(FRIEND, "0x"), {}, WALLET) is TxCategory.TRANSFER_OUT
    assert classify(mystery, sent(UNKNOWN_CONTRACT), {}, WALLET) is TxCategory.UNKNOWN_CONTRACT


def test_aave_pool_call_routed_through_adapter_is_a_swap_not_interest() -> None:
    adapter = "0x" + "3" * 40
    collateral_swap = [flow("0xc", "ETH", "9", peer="0x" + "0" * 40),
                       flow("0xc", "USD", "-18000", peer=adapter)]
    supply = [flow("0xd", "ETH", "0", peer=AAVE_POOL)]
    assert classify(collateral_swap, sent(AAVE_POOL), {}, WALLET) is TxCategory.SWAP
    assert classify(supply, sent(AAVE_POOL), {}, WALLET) is TxCategory.AAVE


def test_third_party_repay_with_collateral_sells_collateral_for_debt_relief() -> None:
    executor = "0x" + "4" * 40
    repay = [flow("0xr", "ETH", "-2", 1, peer=executor, tokens=("aWETH",)),
             TxFlow("0xr", START + timedelta(hours=1), "USD", Decimal("2"), frozenset({executor}),
                    frozenset({"debt:USD", "debt:USD:burn"}), debt_change=Decimal(-4100))]
    assert classify(repay, None, {}, WALLET) is TxCategory.SWAP
    ledger = run_wallet([flow("0x1", "ETH", "2", 0), *repay])
    (sale,) = ledger.report.disposals
    assert (sale.proceeds_usd, sale.gain_usd) == (Decimal(4102), Decimal(102))


def test_inbound_from_bot_through_lp_contract_is_lp_not_external() -> None:
    flows = [flow("0xb", "ETH", "1", peer=UNISWAP_V3_NPM)]
    assert classify(flows, None, {}, WALLET) is TxCategory.LP


def test_swap_uses_stablecoin_leg_as_proceeds() -> None:
    ledger = run_wallet(
        [flow("0x1", "ETH", "1", 0), flow("0x2", "ETH", "-1", 1, peer=ODOS),
         flow("0x2", "USD", "1900", 1, peer=ODOS)],
        {"0x2": sent(ODOS)},
    )
    (sale,) = ledger.report.disposals
    assert (sale.proceeds_usd, sale.basis_usd, sale.gain_usd) == (
        Decimal(1900), ETH_PRICE, Decimal(-100)
    )


def test_swap_falls_back_to_market_value_when_stablecoin_leg_is_implausible() -> None:
    ledger = run_wallet(
        [flow("0x1", "ETH", "1", 0), flow("0x2", "ETH", "-1", 1, peer=ODOS),
         flow("0x2", "USD", "500", 1, peer=ODOS)],
        {"0x2": sent(ODOS)},
    )
    (sale,) = ledger.report.disposals
    assert sale.proceeds_usd == ETH_PRICE
    assert "USD_LEG_MISMATCH" in sale.flags


def test_external_inflow_uses_documented_basis_override() -> None:
    ledger = Ledger(FixedPriceOracle({"ETH": ETH_PRICE}))
    context = WalletContext(WALLET, {}, {}, frozenset(), {"0x1": Decimal(3500)})
    WalletProcessor(ledger, context).run([flow("0x1", "ETH", "1")], {})
    assert ledger.book.total_basis("ETH") == Decimal(3500)
    assert "documented" in ledger.report.review[0].reason


def test_aave_net_gain_is_interest_income_with_lot() -> None:
    ledger = run_wallet(
        [flow("0xa", "ETH", "0.01", peer=AAVE_POOL, tokens=("WETH", "aWETH"))],
        {"0xa": sent(AAVE_POOL)},
    )
    (income,) = ledger.report.income
    assert (income.source, income.value_usd) == (EventKind.AAVE_INTEREST, Decimal(20))
    assert ledger.book.balance("ETH") == Decimal("0.01")


def test_borrowed_asset_is_acquired_and_repayment_is_a_disposal() -> None:
    ledger = run_wallet(
        [flow("0xb", "ETH", "1", 0, peer=AAVE_POOL, tokens=("debt:ETH", "debt:ETH:mint")),
         flow("0xr", "ETH", "-1", 1, peer=AAVE_POOL, tokens=("debt:ETH", "debt:ETH:burn"))],
        {"0xb": sent(AAVE_POOL), "0xr": sent(AAVE_POOL)},
    )
    (repay,) = ledger.report.disposals
    assert repay.source is EventKind.REPAY_OUT
    assert repay.gain_usd == 0


def test_liquidation_realizes_collateral_at_debt_repaid_and_books_accrued_interest() -> None:
    liquidation = Liquidation("0xl", START + timedelta(hours=2), "ETH", Decimal(10), "USD",
                              Decimal(18000))
    ledger = run_wallet(
        [flow("0x1", "ETH", "10", 0),
         flow("0xl", "ETH", "-9.99", 2, peer=AAVE_POOL, tokens=("aWETH",))],
        liquidations={"0xl": [liquidation]},
    )
    (interest,) = ledger.report.income
    assert interest.quantity == Decimal("0.01")
    (sale,) = ledger.report.disposals
    # FIFO: the 10 ETH bought at 2,000 are seized for 18,000 of debt; accrued 0.01 ETH remains.
    assert (sale.source, sale.gain_usd) == (EventKind.LIQUIDATION, Decimal(-2000))
    assert ledger.book.balance("ETH") == Decimal("0.01")


def test_liquidation_disposes_protocol_fee_taken_beyond_event_collateral() -> None:
    liquidation = Liquidation("0xl", START + timedelta(hours=2), "ETH", Decimal(5), "USD",
                              Decimal(9000))
    ledger = run_wallet(
        [flow("0x1", "ETH", "10", 0),
         flow("0xl", "ETH", "-5.03", 2, peer=AAVE_POOL, tokens=("aWETH",))],
        liquidations={"0xl": [liquidation]},
    )
    assert ledger.report.income == []
    (sale,) = ledger.report.disposals
    assert (sale.proceeds_usd, sale.basis_usd) == (Decimal(9000), Decimal("10060"))
    assert ledger.book.balance("ETH") == Decimal("4.97")


class StubEvents:
    """Stub ProtocolEvents returning a fixed ETH/USDC pool."""

    def pool_tokens(self, first_increase: PositionEvent) -> PoolTokens:
        return PoolTokens("ETH", 18, "USD", 6)


def position_event(kind: str, liquidity: int, eth: str, usd: str, hour: int,
                   tx: str = "0xp") -> PositionEvent:
    return PositionEvent(tx, START + timedelta(hours=hour), 7, kind, Decimal(liquidity),
                         Decimal(eth) * Decimal(10) ** 18, Decimal(usd) * Decimal(10) ** 6,
                         hour)


def run_positions(events: list[PositionEvent],
                  liquidations: dict[tuple[str, int], RevertLiquidation] | None = None,
                  flows_by_tx: dict[str, list[TxFlow]] | None = None) -> Ledger:
    ledger = Ledger(FixedPriceOracle({"ETH": ETH_PRICE}))
    context = PositionContext(liquidations or {}, flows_by_tx or {})
    PositionProcessor(ledger, StubEvents(), context).run({7: events})
    return ledger


def test_position_withdrawal_is_disposal_and_excess_collect_is_fee_income() -> None:
    ledger = run_positions([
        position_event("IncreaseLiquidity", 1000, "1", "2000", 0),
        position_event("DecreaseLiquidity", 500, "0.4", "2100", 1),
        position_event("Collect", 0, "0.45", "2150", 2),
    ])
    (sale,) = ledger.report.disposals
    assert (sale.proceeds_usd, sale.basis_usd) == (Decimal(2900), Decimal(2000))
    fees = {item.asset_class: item.value_usd for item in ledger.report.income}
    assert fees == {"ETH": Decimal(100), "USD": Decimal(50)}
    assert ledger.book.balance("UNIV3#7") == Decimal(500)


def test_revert_liquidation_proceeds_are_debt_repaid_plus_refund_without_fee_income() -> None:
    liquidation = RevertLiquidation("0xliq", 7, Decimal(1500))
    refund = [flow("0xliq", "USD", "100", 1)]
    ledger = run_positions(
        [position_event("IncreaseLiquidity", 1000, "1", "2000", 0),
         position_event("DecreaseLiquidity", 1000, "1", "1800", 1, tx="0xliq"),
         position_event("Collect", 0, "1.1", "1800", 1, tx="0xliq")],
        {("0xliq", 7): liquidation}, {"0xliq": refund},
    )
    (sale,) = ledger.report.disposals
    assert (sale.source, sale.proceeds_usd, sale.gain_usd) == (
        EventKind.REVERT_LIQUIDATION, Decimal(1600), Decimal(-2400)
    )
    assert ledger.report.income == []
