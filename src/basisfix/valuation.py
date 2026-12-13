"""Pure valuation helpers for exchange-like transactions (swaps, LP, unknown contracts)."""

from __future__ import annotations

from decimal import Decimal

from basisfix.models import TxFlow
from basisfix.registry import STABLE_CLASS

# A USD leg priced more than this fraction away from FMV is not trusted as proceeds.
MAX_USD_LEG_DEVIATION = Decimal("0.2")
FLAG_UNPRICED = "UNPRICED"


def cash_leg(flows: list[TxFlow]) -> Decimal:
    """Net USD received in a transaction; repaid stablecoin debt counts as received."""
    return sum(
        (f.quantity - f.debt_change for f in flows if f.asset_class == STABLE_CLASS),
        Decimal(0),
    )


def priced(
    market: Decimal, cash: Decimal, flow: TxFlow, asset_count: int
) -> tuple[Decimal, tuple[str, ...]]:
    """Use the stablecoin leg as price when it is the clear counter-leg, else FMV."""
    is_counter_leg = asset_count == 1 and cash != 0 and (cash > 0) != (flow.quantity > 0)
    if not is_counter_leg:
        return market, ()
    if market and abs(abs(cash) - market) / market > MAX_USD_LEG_DEVIATION:
        return market, ("USD_LEG_MISMATCH",)
    return abs(cash), ()


def fill_unpriced(
    markets: dict[str, Decimal | None], flows: list[TxFlow], cash: Decimal
) -> dict[str, Decimal]:
    """Value legs without a market price from the other side of the exchange.

    What was given (priced outflows plus cash paid) minus what was received at market
    is split evenly over the unpriced inflows (and symmetrically for unpriced outflows).

    Args:
        markets: Asset class -> market value (None when unpriced).
        flows: Non-cash legs of the transaction.
        cash: Net USD received (negative = paid).
    """
    sign = {flow.asset_class: flow.quantity > 0 for flow in flows}
    given = sum((v for c, v in markets.items() if v is not None and not sign[c]), Decimal(0))
    taken = sum((v for c, v in markets.items() if v is not None and sign[c]), Decimal(0))
    given += max(-cash, Decimal(0))
    taken += max(cash, Decimal(0))
    values = {c: v for c, v in markets.items() if v is not None}
    for receiving, residual in ((True, given - taken), (False, taken - given)):
        missing = [c for c, v in markets.items() if v is None and sign[c] is receiving]
        for asset_class in missing:
            values[asset_class] = max(residual, Decimal(0)) / len(missing)
    return values
