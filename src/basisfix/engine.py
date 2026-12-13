"""Composition root: load every location and exchange, replay, reconcile, report."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from basisfix.carryover import LpPolicy, TransitRegistry
from basisfix.chain_source import DEFAULT_RPC, ChainSource
from basisfix.chains import ARBITRUM, CHAINS
from basisfix.classifier import TxCategory
from basisfix.exchanges import ExchangeActivity, load_exchanges
from basisfix.ledger import Ledger
from basisfix.location import Location, LocationSetup, open_location, spam_reviews
from basisfix.models import Liquidation, PositionEvent, ReviewItem, TaxReport
from basisfix.overrides import Overrides
from basisfix.positions import DECREASE, INCREASE, PositionContext, PositionProcessor
from basisfix.prices import PriceOracle
from basisfix.reconcile import (
    ReconciliationRow,
    chain_holdings,
    global_rows,
    location_rows,
)
from basisfix.registry import NATIVE_CLASS, STABLE_CLASS
from basisfix.replay import (
    LocationRuntime,
    gas_by_class,
    ingested_balances,
    remove_gas,
    replay,
    transfer_legs,
)
from basisfix.transfers import TransferHandler, TransferPlan, plan_transfers
from basisfix.wallet_processor import WalletProcessor

# Start of the first tax year reconstructed (exchange events before it are history only).
REPORT_FROM = datetime(2025, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class RunConfig:
    """Inputs of one reconstruction run (defaults reproduce the Arbitrum-only run)."""

    wallet: str
    cache_dir: Path
    rpc_url: str = DEFAULT_RPC
    basis_overrides: dict[str, Decimal] = field(default_factory=dict)
    to_block: int | None = None
    lp_policy: LpPolicy = LpPolicy.DISPOSAL
    extra_wallets: tuple[str, ...] = ()
    chains: tuple[str, ...] = (ARBITRUM.name,)
    exchange_dir: Path | None = None
    overrides: Overrides = field(default_factory=Overrides)


@dataclass(frozen=True)
class RunResult:
    """Everything the report writer needs."""

    report: TaxReport
    reconciliation: list[ReconciliationRow]
    categories: dict[str, TxCategory]
    liquidations: list[Liquidation]
    position_count: int
    open_basis: dict[str, Decimal]
    block_range: tuple[int, int]
    lp_policy: LpPolicy = LpPolicy.DISPOSAL
    locations: tuple[str, ...] = ()
    transfer_matches: tuple[str, ...] = ()
    gas_by_class: dict[str, Decimal] = field(default_factory=dict)


def _carryover_txs(policy: LpPolicy, locations: list[Location]) -> frozenset[str]:
    """Transactions settled through LP basis carryover (none under the disposal policy)."""
    if policy is LpPolicy.DISPOSAL:
        return frozenset()
    moved: set[str] = set()
    for location in locations:
        context = location.context
        excluded = context.revert_liquidation_hashes | set(context.liquidations)
        moved |= {
            event.tx_hash
            for events in location.position_events.values() for event in events
            if event.kind in (INCREASE, DECREASE) and event.liquidity > 0
            and event.tx_hash not in excluded
        }
    return frozenset(moved)


def _runtime(location: Location, ledger: Ledger,
             shared: tuple[TransitRegistry, TransferHandler]) -> LocationRuntime:
    transits, transfers = shared
    positions = PositionProcessor(
        ledger, location.events,
        PositionContext({(item.tx_hash, item.token_id): item
                         for item in location.revert_liquidations}, location.flows_by_tx),
        transits, prefix=location.chain.position_prefix,
    )
    events_by_tx: dict[str, list[PositionEvent]] = {}
    for event in positions.load(location.position_events):
        events_by_tx.setdefault(event.tx_hash, []).append(event)
    processor = WalletProcessor(ledger, location.context, transits, transfers)
    return LocationRuntime(location, processor, positions, events_by_tx)


def _open_locations(config: RunConfig, arbitrum: ChainSource) -> list[Location]:
    end_block = config.to_block or arbitrum.latest_block()
    wallets = tuple(dict.fromkeys(w.lower() for w in (config.wallet, *config.extra_wallets)))
    setup = LocationSetup(
        cache_dir=config.cache_dir, own_wallets=frozenset(wallets),
        window=(int(REPORT_FROM.timestamp()), arbitrum.block_timestamp(end_block)),
        arbitrum_to_block=end_block, arbitrum_rpc=config.rpc_url,
        basis_overrides=config.basis_overrides, overrides=config.overrides,
    )
    opened = (open_location(CHAINS[name], wallet, setup)
              for name in config.chains for wallet in wallets)
    return [location for location in opened if location is not None]


def _plan(ledger: Ledger, locations: list[Location], activity: ExchangeActivity) -> TransferPlan:
    legs = [leg for location in locations
            for leg in transfer_legs(location, WalletProcessor(ledger, location.context))]

    def value(asset_class: str, quantity: Decimal, at: datetime) -> Decimal | None:
        if asset_class == STABLE_CLASS:
            return quantity
        return ledger.try_fair_value(asset_class, quantity, at)

    return plan_transfers(legs, activity.withdrawals, value)


def _add_exchange_activity(ledger: Ledger, activity: ExchangeActivity, plan: TransferPlan) -> None:
    """Exchange-side disposals/income go straight to the report (lots live on the exchange)."""
    ledger.report.disposals.extend(activity.disposals)
    ledger.report.income.extend(activity.income)
    matched = {id(withdrawal) for withdrawal in plan.from_exchange.values()}
    for withdrawal in activity.withdrawals:
        if id(withdrawal) in matched:
            continue
        basis = sum((piece.basis_usd for piece in withdrawal.slices), Decimal(0))
        ledger.review(ReviewItem(
            withdrawal.at, "", withdrawal.asset_class, -withdrawal.quantity, basis,
            f"EXCHANGE_WITHDRAWAL: {withdrawal.exchange} send not found on the reconstructed "
            "chains (lots leave the exchange; no gain/loss)", withdrawal.destination))


def _match_lines(plan: TransferPlan) -> tuple[str, ...]:
    lines = [f"exchange {w.exchange} {w.quantity} {w.asset} -> {k[0]} {k[1]}"
             for k, w in plan.from_exchange.items()]
    lines += [f"bridge {a[0]} {a[1]} -> {b[0]} {b[1]} {a[2]}" for a, b in plan.same_asset.items()]
    lines += [f"bridge-swap {a[0]} {a[1]} {a[2]} -> {b[0]} {b[1]} {b[2]}"
              for a, (b, _value) in plan.conversions.items()]
    return tuple(sorted(lines))


def _reconcile(locations: list[Location], ledger: Ledger) -> list[ReconciliationRow]:
    rows: list[ReconciliationRow] = []
    all_holdings = []
    for location in locations:
        holdings = chain_holdings(location.source, location.chain, location.wallet,
                                  location.blocks[1])
        all_holdings.append(holdings)
        rows.extend(location_rows(location.label, holdings, ingested_balances(location)))
    return global_rows(all_holdings, ledger.book) + rows


def reconstruct(config: RunConfig) -> RunResult:
    """Rebuild realized gains, income and open lots across chains, wallets and exchanges.

    Args:
        config: Wallets, chains, cache location, exchange exports and documented overrides.

    Returns:
        Report, reconciliation gate and run metadata.
    """
    arbitrum = ChainSource(config.cache_dir / ARBITRUM.cache_subdir, config.rpc_url)
    ledger = Ledger(PriceOracle(config.cache_dir / "prices"))
    locations = _open_locations(config, arbitrum)
    activity = (load_exchanges(config.exchange_dir, ledger.oracle, REPORT_FROM)
                if config.exchange_dir else ExchangeActivity((), (), ()))
    plan = _plan(ledger, locations, activity)
    transits = TransitRegistry(ledger, _carryover_txs(config.lp_policy, locations))
    shared = (transits, TransferHandler(ledger, plan))
    runtimes = [_runtime(location, ledger, shared) for location in locations]
    categories = replay(runtimes, transits, plan.arrival_floor)
    gas = gas_by_class(locations)
    remove_gas(ledger, gas)
    ledger.report.gas_eth = gas.get(NATIVE_CLASS, Decimal(0))
    _add_exchange_activity(ledger, activity, plan)
    for location in locations:
        ledger.report.review.extend(spam_reviews(location))
    ledger.report.open_lots = {asset: ledger.book.balance(asset) for asset in ledger.book.assets()}
    arbitrum_blocks = next((loc.blocks for loc in locations if loc.chain is ARBITRUM), (0, 0))
    return RunResult(
        report=ledger.report,
        reconciliation=_reconcile(locations, ledger),
        categories=categories,
        liquidations=[item for location in locations for item in location.liquidations],
        position_count=sum(len(location.position_events) for location in locations),
        open_basis={asset: ledger.book.total_basis(asset) for asset in ledger.book.assets()},
        block_range=arbitrum_blocks,
        lp_policy=config.lp_policy,
        locations=tuple(location.label for location in locations),
        transfer_matches=_match_lines(plan),
        gas_by_class=gas,
    )
