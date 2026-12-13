"""Global chronological replay of every location against one shared ledger."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from basisfix.carryover import TransitRegistry
from basisfix.classifier import TxCategory
from basisfix.ledger import Ledger
from basisfix.location import Location
from basisfix.models import PositionEvent, TxFlow
from basisfix.positions import PositionProcessor
from basisfix.registry import DEBT_BURN_SUFFIX, DEBT_MINT_SUFFIX
from basisfix.transfers import Leg
from basisfix.wallet_flows import gas_paid_eth
from basisfix.wallet_processor import WalletProcessor

_LEG_CATEGORIES = {TxCategory.BRIDGE, TxCategory.INBOUND, TxCategory.TRANSFER_OUT}


@dataclass
class LocationRuntime:
    """A location with its processors and position events grouped by transaction."""

    location: Location
    wallet_processor: WalletProcessor
    position_processor: PositionProcessor
    events_by_tx: dict[str, list[PositionEvent]]


def is_debt_flow(flow: TxFlow) -> bool:
    """True for AAVE borrow/repay flows (never transfers between own accounts)."""
    return any(token.endswith((DEBT_MINT_SUFFIX, DEBT_BURN_SUFFIX)) for token in flow.tokens)


def transfer_legs(location: Location, categorizer: WalletProcessor) -> list[Leg]:
    """External movements (bridges, inbound, outbound) of one location, for matching."""
    legs: list[Leg] = []
    for flows in location.flows_by_tx.values():
        category = categorizer.categorize(flows)
        if category not in _LEG_CATEGORIES:
            continue
        legs.extend(
            Leg(location.label, location.chain.name, location.wallet, flow,
                category is TxCategory.BRIDGE)
            for flow in flows if flow.quantity != 0 and not is_debt_flow(flow)
        )
    return legs


def replay(
    runtimes: Iterable[LocationRuntime], transits: TransitRegistry,
    arrival_floor: dict[tuple[str, str], datetime],
) -> dict[str, TxCategory]:
    """Apply every transaction of every location in one global time order.

    Args:
        runtimes: Locations with their processors.
        transits: Shared LP carryover registry.
        arrival_floor: Earliest replay time of matched arrivals (after their departure).

    Returns:
        Category per ``"<location>:<tx hash>"``.
    """
    steps: list[tuple[tuple[datetime, int, str, str], LocationRuntime, str]] = []
    for runtime in runtimes:
        label = runtime.location.label
        flows_by_tx = runtime.location.flows_by_tx
        for tx_hash in set(flows_by_tx) | set(runtime.events_by_tx):
            tx_events = runtime.events_by_tx.get(tx_hash)
            if tx_events:
                at, index = tx_events[0].timestamp, tx_events[0].log_index
            else:
                at, index = flows_by_tx[tx_hash][0].timestamp, 0
            at = max(at, arrival_floor.get((label, tx_hash), at))
            steps.append(((at, index, label, tx_hash), runtime, tx_hash))
    categories: dict[str, TxCategory] = {}
    for (at, _index, label, tx_hash), runtime, _ in sorted(steps, key=lambda step: step[0]):
        transits.begin(tx_hash, at)
        tx_flows = runtime.location.flows_by_tx.get(tx_hash)
        if tx_flows:
            categories[f"{label}:{tx_hash}"] = runtime.wallet_processor.process_tx(tx_flows)
        for event in runtime.events_by_tx.get(tx_hash, []):
            runtime.position_processor.process(event)
        transits.settle()
    return categories


def gas_by_class(locations: Iterable[Location]) -> dict[str, Decimal]:
    """Total native gas paid per native asset class over every location."""
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for location in locations:
        paid = gas_paid_eth(location.history.transactions, location.wallet)
        totals[location.chain.native_class] += sum(paid.values(), Decimal(0))
    return dict(totals)


def remove_gas(ledger: Ledger, totals: dict[str, Decimal]) -> None:
    """Remove gas from the native lots without a recognized loss (call after the replay)."""
    for asset_class, total in totals.items():
        ledger.remove(asset_class, min(total, ledger.book.balance(asset_class)))


def ingested_balances(location: Location) -> dict[str, Decimal]:
    """Net quantity per class from every ingested flow, minus gas (completeness check)."""
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for flows in location.flows_by_tx.values():
        for flow in flows:
            totals[flow.asset_class] += flow.quantity
    gas = gas_paid_eth(location.history.transactions, location.wallet)
    totals[location.chain.native_class] -= sum(gas.values(), Decimal(0))
    return dict(totals)
