"""Uniswap V3 position accounting.

Each position is its own asset ``UNIV3#<id>`` measured in liquidity units:
IncreaseLiquidity opens a lot at the fair value deposited, DecreaseLiquidity disposes of
liquidity at the fair value withdrawn, and Collect amounts beyond withdrawn principal are
fee income. Tokens reaching the wallet are acquired separately by the wallet processor.
Under the carryover policy, deposits and withdrawals go through a BasisTransit instead.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from basisfix.carryover import BasisTransit, TransitRegistry
from basisfix.ledger import Ledger, Sale
from basisfix.models import (
    EventKind,
    IncomeItem,
    PoolTokens,
    PositionEvent,
    RevertLiquidation,
    ReviewItem,
    TxFlow,
)
from basisfix.protocol_events import ProtocolEvents

INCREASE = "IncreaseLiquidity"
DECREASE = "DecreaseLiquidity"
COLLECT = "Collect"


DEFAULT_POSITION_PREFIX = "UNIV3#"


def position_asset(token_id: int, prefix: str = DEFAULT_POSITION_PREFIX) -> str:
    """Return the lot-book key for a Uniswap V3 position (prefix identifies the chain)."""
    return f"{prefix}{token_id}"


@dataclass(frozen=True)
class PositionContext:
    """Cross-references needed to price liquidations of positions."""

    revert_liquidations: dict[tuple[str, int], RevertLiquidation]
    flows_by_tx: dict[str, list[TxFlow]]


@dataclass
class _Pending:
    amount0: Decimal = Decimal(0)
    amount1: Decimal = Decimal(0)


class PositionProcessor:
    """Applies position events to the ledger."""

    def __init__(
        self,
        ledger: Ledger,
        events: ProtocolEvents,
        context: PositionContext,
        transits: TransitRegistry | None = None,
        prefix: str = DEFAULT_POSITION_PREFIX,
    ) -> None:
        """Create the processor.

        Args:
            ledger: Ledger to write into.
            events: Reader used to resolve each position's pool tokens.
            context: Revert liquidations and wallet flows indexed by transaction.
            transits: Open LP carryover transits (deposits/withdrawals not realized).
            prefix: Lot-book key prefix of this chain's positions.
        """
        self._prefix = prefix
        self._ledger = ledger
        self._events = events
        self._context = context
        self._transits = transits or TransitRegistry(ledger, frozenset())
        self._pools: dict[int, PoolTokens] = {}
        self._pending: dict[int, _Pending] = defaultdict(_Pending)
        self._liquidated: set[tuple[str, int]] = set()

    def _asset(self, token_id: int) -> str:
        return position_asset(token_id, self._prefix)

    def run(self, events_by_position: dict[int, list[PositionEvent]]) -> None:
        """Load and process every position event in chain order."""
        for event in self.load(events_by_position):
            self.process(event)

    def load(self, events_by_position: dict[int, list[PositionEvent]]) -> list[PositionEvent]:
        """Resolve pool tokens per position.

        Returns:
            Events of positions with known pools, in global chain order. Positions whose
            pool cannot be resolved go to the review queue and are skipped.
        """
        valued: list[PositionEvent] = []
        for token_id in sorted(events_by_position):
            ordered = sorted(events_by_position[token_id], key=lambda event: event.log_index)
            first_increase = next((event for event in ordered if event.kind == INCREASE), None)
            pool = self._events.pool_tokens(first_increase) if first_increase else None
            if pool is None:
                self._review(ordered[0], f"position #{token_id}: pool tokens unknown, not valued")
                continue
            self._pools[token_id] = pool
            valued.extend(ordered)
        return sorted(valued, key=lambda event: event.log_index)

    def process(self, event: PositionEvent) -> None:
        """Apply one event of a loaded position."""
        pool = self._pools[event.token_id]
        transit = self._transits.for_tx(event.tx_hash)
        if event.kind == INCREASE and event.liquidity > 0:
            value = self._value(pool, event.amount0, event.amount1, event)
            if transit is not None:
                transit.claim(self._asset(event.token_id), event.liquidity, value)
            else:
                self._ledger.acquire(self._asset(event.token_id), event.liquidity, value,
                                     event.timestamp)
        elif event.kind == DECREASE:
            pending = self._pending[event.token_id]
            pending.amount0 += event.amount0
            pending.amount1 += event.amount1
            self._decrease(pool, event, transit)
        elif event.kind == COLLECT:
            self._collect(pool, event, transit)

    def _decrease(
        self, pool: PoolTokens, event: PositionEvent, transit: BasisTransit | None
    ) -> None:
        if event.liquidity <= 0:
            return
        key = (event.tx_hash, event.token_id)
        liquidation = self._context.revert_liquidations.get(key)
        if liquidation is None:
            proceeds = self._value(pool, event.amount0, event.amount1, event)
            if transit is not None:
                transit.contribute_lots(self._asset(event.token_id), event.liquidity,
                                        proceeds)
                return
            kind, flags = EventKind.LP_WITHDRAW, ("LP_WITHDRAW",)
        else:
            # Liquidator keeps the tokens; the owner realizes debt relief plus any refund.
            first_in_tx = key not in self._liquidated
            proceeds = self._liquidation_proceeds(liquidation) if first_in_tx else Decimal(0)
            self._liquidated.add(key)
            kind, flags = EventKind.REVERT_LIQUIDATION, ("REVERT_LIQUIDATION",)
        self._ledger.dispose(
            Sale(self._asset(event.token_id), event.liquidity, proceeds, event.timestamp,
                 kind, event.tx_hash, flags)
        )

    def _collect(
        self, pool: PoolTokens, event: PositionEvent, transit: BasisTransit | None
    ) -> None:
        pending = self._pending[event.token_id]
        principal0 = min(event.amount0, pending.amount0)
        principal1 = min(event.amount1, pending.amount1)
        pending.amount0 -= principal0
        pending.amount1 -= principal1
        if (event.tx_hash, event.token_id) in self._liquidated:
            return
        sides = (
            (pool.class0, pool.decimals0, event.amount0 - principal0),
            (pool.class1, pool.decimals1, event.amount1 - principal1),
        )
        for asset_class, decimals, raw_fee in sides:
            if raw_fee <= 0:
                continue
            quantity = raw_fee / (Decimal(10) ** decimals)
            value = self._ledger.fair_value(asset_class, quantity, event.timestamp)
            self._ledger.report.income.append(
                IncomeItem(event.timestamp, asset_class, quantity, value, EventKind.LP_FEES,
                           event.tx_hash)
            )
            if transit is not None:
                # Taxed as income, so the fee tokens enter the container at fair value.
                transit.contribute_basis(value)

    def _liquidation_proceeds(self, liquidation: RevertLiquidation) -> Decimal:
        flows = self._context.flows_by_tx.get(liquidation.tx_hash, [])
        refund = sum(
            (self._ledger.fair_value(f.asset_class, f.quantity, f.timestamp)
             for f in flows if f.quantity > 0),
            Decimal(0),
        )
        return liquidation.debt_repaid_usd + refund

    def _value(
        self, pool: PoolTokens, raw0: Decimal, raw1: Decimal, event: PositionEvent
    ) -> Decimal:
        quantity0 = raw0 / (Decimal(10) ** pool.decimals0)
        quantity1 = raw1 / (Decimal(10) ** pool.decimals1)
        return self._ledger.fair_value(pool.class0, quantity0, event.timestamp) + \
            self._ledger.fair_value(pool.class1, quantity1, event.timestamp)

    def _review(self, event: PositionEvent, reason: str) -> None:
        self._ledger.review(
            ReviewItem(event.timestamp, event.tx_hash, self._asset(event.token_id),
                       event.liquidity, Decimal(0), reason, "")
        )
