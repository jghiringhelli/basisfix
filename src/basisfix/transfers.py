"""Match transfers between the taxpayer's own accounts (exchanges, wallets, chains).

A pre-pass pairs outbound and inbound legs so that, during the chronological replay,

* units arriving from an exchange carry the exchange's lots (real basis and date);
* a same-asset bridge/transfer moves the sender's lots to the arrival (the bridge fee,
  paid in the asset, is absorbed into the basis of what arrived — no gain/loss);
* a bridge that converts assets (e.g. ETH in, POL out) disposes of the sent asset at
  the value received and opens a lot of the received asset at that value.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from basisfix.exchange_account import ExchangeWithdrawal
from basisfix.ledger import Ledger, Sale
from basisfix.lots import LotSlice
from basisfix.models import EventKind, TxFlow
from basisfix.registry import STABLE_CLASS

# (location label, tx hash, asset class)
LegKey = tuple[str, str, str]
# Returns the USD value of a quantity of a class at a time, or None when unpriced.
Valuer = Callable[[str, Decimal, datetime], Decimal | None]

EXCHANGE_EARLY = timedelta(minutes=10)
EXCHANGE_LATE = timedelta(hours=12)
EXCHANGE_MIN_RATIO = Decimal("0.97")
BRIDGE_EARLY = timedelta(minutes=5)
BRIDGE_LATE = timedelta(hours=3)
BRIDGE_MIN_RATIO = Decimal("0.9")
SWAP_LATE = timedelta(hours=1)
SWAP_VALUE_RATIO = (Decimal("0.8"), Decimal("1.02"))
# Replay offset that puts a matched arrival after its departure.
ARRIVAL_OFFSET = timedelta(microseconds=1)
FLAG_BRIDGE_SWAP = "BRIDGE_SWAP"


@dataclass(frozen=True)
class Leg:
    """One external movement of one asset class in one transaction at one location."""

    location: str
    chain: str
    wallet: str
    flow: TxFlow
    bridge: bool

    @property
    def key(self) -> LegKey:
        """Identity of the leg across the run."""
        return (self.location, self.flow.tx_hash, self.flow.asset_class)

    @property
    def quantity(self) -> Decimal:
        """Absolute quantity moved."""
        return abs(self.flow.quantity)

    @property
    def at(self) -> datetime:
        """Block time."""
        return self.flow.timestamp


@dataclass
class TransferPlan:
    """Roles assigned to matched legs (built once, consumed during replay)."""

    from_exchange: dict[LegKey, ExchangeWithdrawal] = field(default_factory=dict)
    same_asset: dict[LegKey, LegKey] = field(default_factory=dict)
    conversions: dict[LegKey, tuple[LegKey, Decimal]] = field(default_factory=dict)
    arrival_floor: dict[tuple[str, str], datetime] = field(default_factory=dict)
    notes: dict[LegKey, str] = field(default_factory=dict)

    @property
    def matched(self) -> set[LegKey]:
        """Every leg that takes part in a match."""
        keys = set(self.from_exchange) | set(self.same_asset) | set(self.same_asset.values())
        for out_key, (in_key, _value) in self.conversions.items():
            keys.update((out_key, in_key))
        return keys


def plan_transfers(legs: Iterable[Leg], withdrawals: Iterable[ExchangeWithdrawal],
                   value: Valuer) -> TransferPlan:
    """Pair legs: exchange withdrawals first, then same-asset bridges, then conversions."""
    plan = TransferPlan()
    ordered = sorted(legs, key=lambda leg: (leg.at, leg.key))
    inbound = [leg for leg in ordered if leg.flow.quantity > 0]
    outbound = [leg for leg in ordered if leg.flow.quantity < 0]
    for withdrawal in sorted(withdrawals, key=lambda item: item.at):
        arrival = _best(inbound, plan, lambda leg, w=withdrawal: _exchange_score(w, leg))
        if arrival is not None:
            plan.from_exchange[arrival.key] = withdrawal
            plan.notes[arrival.key] = f"from {withdrawal.exchange}"
    for departure in outbound:
        arrival = _best(inbound, plan, lambda leg, d=departure: _bridge_score(d, leg))
        if arrival is not None:
            _pair(plan, departure, arrival)
            plan.same_asset[departure.key] = arrival.key
    for departure in outbound:
        if departure.key in plan.matched or not departure.bridge:
            continue
        arrival = _best(inbound, plan,
                        lambda leg, d=departure: _conversion_score(d, leg, value))
        if arrival is not None:
            _pair(plan, departure, arrival)
            received = value(arrival.flow.asset_class, arrival.quantity, arrival.at)
            plan.conversions[departure.key] = (arrival.key, received or Decimal(0))
    return plan


def _pair(plan: TransferPlan, departure: Leg, arrival: Leg) -> None:
    floor = departure.at + ARRIVAL_OFFSET
    slot = (arrival.location, arrival.flow.tx_hash)
    plan.arrival_floor[slot] = max(floor, plan.arrival_floor.get(slot, floor))


def _best(candidates: list[Leg], plan: TransferPlan,
          score: Callable[[Leg], float | None]) -> Leg | None:
    taken = plan.matched
    scored = [(value, leg) for leg in candidates if leg.key not in taken
              and (value := score(leg)) is not None]
    return min(scored, key=lambda item: item[0])[1] if scored else None


def _exchange_score(withdrawal: ExchangeWithdrawal, leg: Leg) -> float | None:
    if leg.flow.asset_class != withdrawal.asset_class and not (
        withdrawal.asset_class == STABLE_CLASS == leg.flow.asset_class
    ):
        return None
    if withdrawal.destination.startswith("0x") and withdrawal.destination != leg.wallet:
        return None
    elapsed = leg.at - withdrawal.at
    ratio = leg.quantity / withdrawal.quantity
    if not (-EXCHANGE_EARLY <= elapsed <= EXCHANGE_LATE and EXCHANGE_MIN_RATIO <= ratio <= 1):
        return None
    return abs(elapsed.total_seconds())


def _bridge_score(departure: Leg, arrival: Leg) -> float | None:
    if arrival.flow.asset_class != departure.flow.asset_class:
        return None
    if arrival.location == departure.location:
        return None
    elapsed = arrival.at - departure.at
    ratio = arrival.quantity / departure.quantity
    if not (-BRIDGE_EARLY <= elapsed <= BRIDGE_LATE and BRIDGE_MIN_RATIO <= ratio <= 1):
        return None
    return abs(elapsed.total_seconds()) + float(1 - ratio) * 3600


def _conversion_score(departure: Leg, arrival: Leg, value: Valuer) -> float | None:
    if arrival.chain == departure.chain or arrival.flow.asset_class == departure.flow.asset_class:
        return None
    elapsed = arrival.at - departure.at
    if not -BRIDGE_EARLY <= elapsed <= SWAP_LATE:
        return None
    sent = value(departure.flow.asset_class, departure.quantity, departure.at)
    received = value(arrival.flow.asset_class, arrival.quantity, arrival.at)
    if not sent or received is None:
        return None
    low, high = SWAP_VALUE_RATIO
    if not low <= received / sent <= high:
        return None
    return abs(elapsed.total_seconds())


class TransferHandler:
    """Applies a :class:`TransferPlan` during the replay."""

    def __init__(self, ledger: Ledger, plan: TransferPlan) -> None:
        """Create the handler.

        Args:
            ledger: Global ledger shared by every location.
            plan: Matches computed by :func:`plan_transfers`.
        """
        self._ledger = ledger
        self._plan = plan
        self._in_flight: dict[LegKey, tuple[LotSlice, ...]] = {}
        self._arrival_basis: dict[LegKey, Decimal] = {}
        self._arrivals = {arrival: departure for departure, arrival in plan.same_asset.items()}
        self._conversion_arrivals = {
            arrival: departure for departure, (arrival, _value) in plan.conversions.items()
        }

    def handle(self, location: str, flow: TxFlow) -> bool:
        """Apply a matched leg; return False when the leg is not part of any match."""
        key = (location, flow.tx_hash, flow.asset_class)
        quantity = abs(flow.quantity)
        if key in self._plan.from_exchange:
            withdrawal = self._plan.from_exchange[key]
            self._ledger.restore(flow.asset_class, withdrawal.slices, quantity)
        elif key in self._plan.same_asset:
            self._in_flight[self._plan.same_asset[key]] = self._ledger.take(
                flow.asset_class, quantity, flow.timestamp)
        elif key in self._arrivals:
            self._ledger.restore(flow.asset_class, self._in_flight.pop(key, ()), quantity)
        elif key in self._plan.conversions:
            self._convert_out(key, flow)
        elif key in self._conversion_arrivals:
            basis = self._arrival_basis.pop(key, Decimal(0))
            self._ledger.acquire(flow.asset_class, quantity, basis, flow.timestamp)
        else:
            return False
        return True

    def _convert_out(self, key: LegKey, flow: TxFlow) -> None:
        """Dispose of the sent asset at the value received; that value is the new basis."""
        arrival, received = self._plan.conversions[key]
        quantity = abs(flow.quantity)
        if flow.asset_class == STABLE_CLASS:
            self._arrival_basis[arrival] = quantity
            return
        self._arrival_basis[arrival] = received
        self._ledger.dispose(Sale(flow.asset_class, quantity, received, flow.timestamp,
                                  EventKind.BRIDGE_SWAP, flow.tx_hash, (FLAG_BRIDGE_SWAP,)))
