"""Tests for exchange-seeded lots (Coinbase/Binance.US style accounts)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tests.test_lots import FixedPriceOracle

from basisfix.exchange_account import ExchangeAccount, Trade, chain_class
from basisfix.models import EventKind, Term

REPORT_FROM = datetime(2025, 1, 1, tzinfo=UTC)
OLD_BUY = datetime(2021, 5, 31, tzinfo=UTC)
DAY = datetime(2025, 1, 24, 15, tzinfo=UTC)


def account(name: str = "Coinbase") -> ExchangeAccount:
    """Exchange account reporting from 2025."""
    return ExchangeAccount(name, FixedPriceOracle({"ETH": Decimal(3000)}), REPORT_FROM)


def test_send_identifies_same_day_purchase_as_units_withdrawn() -> None:
    exchange = account()
    exchange.buy("ETH", Decimal(1), Decimal(500), OLD_BUY)
    exchange.buy("ETH", Decimal("0.5"), Decimal(1600), DAY - timedelta(hours=1))
    exchange.send("ETH", Decimal("0.5"), DAY, "0xABC")

    (withdrawal,) = exchange.withdrawals
    assert [s.basis_usd for s in withdrawal.slices] == [Decimal(1600)]
    assert withdrawal.destination == "0xabc"
    assert exchange.balance("ETH") == Decimal(1)


def test_send_of_old_holdings_carries_long_term_acquisition_date() -> None:
    exchange = account()
    exchange.buy("LINK", Decimal(10), Decimal(250), OLD_BUY)
    exchange.send("LINK", Decimal(10), DAY)
    (piece,) = exchange.withdrawals[0].slices
    assert piece.acquired == OLD_BUY and piece.basis_usd == Decimal(250)


def test_send_beyond_holdings_adds_unbacked_slice() -> None:
    exchange = account()
    exchange.send("ETH", Decimal("0.1"), DAY)
    (piece,) = exchange.withdrawals[0].slices
    assert piece.estimated and piece.basis_usd == 0


def test_trade_realizes_long_term_gain_and_opens_wrapped_lot() -> None:
    exchange = account("Binance.US")
    exchange.buy("BTC", Decimal("0.01"), Decimal(358), OLD_BUY)
    exchange.trade(Trade("BTC", Decimal("0.01"), Decimal(1000), "WBTC", Decimal("0.01"), DAY))
    exchange.fee("WBTC", Decimal("0.0001"), Decimal(10), DAY)

    sale, fee = exchange.disposals()
    assert sale.term is Term.LONG and sale.gain_usd == Decimal(642)
    assert sale.source is EventKind.EXCHANGE_DISPOSAL and "Binance.US" in sale.flags
    assert fee.term is Term.SHORT and fee.gain_usd == 0
    assert exchange.balance("WBTC") == Decimal("0.0099")
    assert chain_class("WBTC") == "BTC"


def test_rewards_are_income_only_from_report_year() -> None:
    exchange = account()
    exchange.reward("ETH", Decimal("0.001"), Decimal(2), datetime(2024, 6, 1, tzinfo=UTC))
    exchange.reward("ETH", Decimal("0.001"), Decimal(3), DAY)
    (income,) = exchange.income()
    assert income.value_usd == Decimal(3) and income.source is EventKind.EXCHANGE_REWARD
    assert exchange.balance("ETH") == Decimal("0.002")


def test_disposals_before_report_year_are_excluded() -> None:
    exchange = account()
    exchange.buy("LTC", Decimal(1), Decimal(100), OLD_BUY)
    exchange.trade(Trade("LTC", Decimal("0.5"), Decimal(60), "ETH", Decimal("0.02"),
                         datetime(2024, 3, 1, tzinfo=UTC)))
    exchange.trade(Trade("LTC", Decimal("0.5"), Decimal(40), "ETH", Decimal("0.01"), DAY))
    (row,) = exchange.disposals()
    assert row.sold == DAY and row.gain_usd == Decimal(-10)
