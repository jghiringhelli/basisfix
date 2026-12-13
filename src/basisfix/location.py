"""One (chain, wallet) pair: its data source, history, protocol events and processor context."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from basisfix.chain_source import ChainSource, ChainSourceError
from basisfix.chains import ARBITRUM, ChainConfig
from basisfix.classifier import ClassifierScope
from basisfix.models import (
    Liquidation,
    PositionEvent,
    RevertLiquidation,
    ReviewItem,
    TxFlow,
)
from basisfix.overrides import Overrides
from basisfix.protocol_events import ProtocolEvents
from basisfix.reconcile import chain_holdings
from basisfix.rpc_history import RpcHistoryBuilder
from basisfix.wallet_flows import WalletHistory, build_flows
from basisfix.wallet_processor import WalletContext

SHORT_ADDRESS = 6
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LocationSetup:
    """Run-wide inputs shared by every location (parameter object)."""

    cache_dir: Path
    own_wallets: frozenset[str]
    window: tuple[int, int]
    arbitrum_to_block: int | None = None
    arbitrum_rpc: str = ARBITRUM.rpc_url
    basis_overrides: dict[str, Decimal] = field(default_factory=dict)
    overrides: Overrides = field(default_factory=Overrides)


@dataclass
class Location:
    """Everything known about one wallet on one chain."""

    label: str
    chain: ChainConfig
    wallet: str
    source: ChainSource
    history: WalletHistory
    token_rows: list[dict[str, Any]]
    blocks: tuple[int, int]
    flows_by_tx: dict[str, list[TxFlow]]
    context: WalletContext
    events: ProtocolEvents
    liquidations: list[Liquidation]
    position_events: dict[int, list[PositionEvent]]
    revert_liquidations: list[RevertLiquidation] = field(default_factory=list)


def location_label(chain: ChainConfig, wallet: str) -> str:
    """Short human label, e.g. ``base:0x1111``."""
    return f"{chain.name}:{wallet[:SHORT_ADDRESS]}"


def open_location(chain: ChainConfig, wallet: str, setup: LocationSetup) -> Location | None:
    """Load one location; return None when the wallet never used the chain in the window."""
    wallet = wallet.lower()
    source = _source(chain, setup)
    end = _end_block(chain, source, setup)
    try:
        history, nft_rows = _history(chain, source, wallet, (setup.window[0], end))
    except ChainSourceError:
        if _never_used(source, chain, wallet, end):
            logger.warning("%s: explorer unavailable; wallet %s has no nonce or balance there,"
                           " skipped", chain.name, wallet)
            return None
        raise
    rows = history.transactions + history.token_transfers + history.internal_transfers
    if not rows:
        return None
    blocks = (min(int(row["blockNumber"]) for row in rows), end)
    events = ProtocolEvents(source, wallet, blocks, chain)
    sent = {row["hash"].lower(): row for row in history.transactions
            if row["from"].lower() == wallet}
    if chain.positions_from_logs:
        position_ids = events.revert_token_ids()
        for row in nft_rows:
            if row["contractAddress"].lower() == chain.npm:
                token_id, block = int(row["tokenID"]), int(row["blockNumber"])
                position_ids[token_id] = min(block, position_ids.get(token_id, block))
        position_events = events.position_events(position_ids)
    else:
        lp_targets = chain.lp_contracts | {chain.npm}
        position_events = events.receipt_position_events(
            tx for tx, row in sent.items() if (row.get("to") or "").lower() in lp_targets)
        position_ids = dict.fromkeys(position_events, blocks[0])
    liquidations = events.aave_liquidations()
    revert_liquidations = events.revert_liquidations(position_ids)
    flows_by_tx: dict[str, list[TxFlow]] = defaultdict(list)
    for flow in build_flows(history, wallet, chain.tokens, chain.native_class):
        flows_by_tx[flow.tx_hash].append(flow)
    context = _context(chain, wallet, sent, (liquidations, revert_liquidations), setup)
    return Location(context.location, chain, wallet, source, history, history.token_transfers, blocks,
                    dict(flows_by_tx), context, events, liquidations, position_events,
                    revert_liquidations)


def spam_reviews(location: Location) -> list[ReviewItem]:
    """List known spam/airdrop tokens received (ignored at zero value)."""
    items = []
    for row in location.token_rows:
        symbol = location.chain.spam_tokens.get(row["contractAddress"].lower())
        if symbol is None or (row.get("to") or "").lower() != location.wallet:
            continue
        items.append(ReviewItem(
            datetime.fromtimestamp(int(row["timeStamp"]), tz=UTC), row["hash"].lower(), symbol,
            Decimal(row["value"]) / (Decimal(10) ** int(row.get("tokenDecimal") or 18)),
            Decimal(0), "SPAM: unsolicited airdrop token, ignored (no value, never sold)",
            f"[{location.label}] {row['from'].lower()}"))
    return items


def _never_used(source: ChainSource, chain: ChainConfig, wallet: str, end: int) -> bool:
    """True when the wallet never sent a tx and holds nothing whitelisted at ``end``."""
    if source.transaction_count(wallet, end) > 0:
        return False
    holdings = chain_holdings(source, chain, wallet, end)
    return not any(holdings.held.values()) and not any(holdings.owed.values())


def _source(chain: ChainConfig, setup: LocationSetup) -> ChainSource:
    if chain is ARBITRUM:
        return ChainSource(setup.cache_dir / chain.cache_subdir, setup.arbitrum_rpc)
    return ChainSource(setup.cache_dir / chain.cache_subdir, chain.rpc_url,
                       chain.explorer_api or "", chain.log_block_span)


def _end_block(chain: ChainConfig, source: ChainSource, setup: LocationSetup) -> int:
    if chain is ARBITRUM and setup.arbitrum_to_block is not None:
        return setup.arbitrum_to_block
    return source.block_at_or_before(setup.window[1])


def _history(
    chain: ChainConfig, source: ChainSource, wallet: str, window: tuple[int, int]
) -> tuple[WalletHistory, list[dict[str, Any]]]:
    """Explorer lists (cut at the end block) or, without an explorer, an RPC rebuild."""
    start_time, end = window
    if chain.explorer_api is None:
        start = source.block_at_or_before(start_time)
        return RpcHistoryBuilder(source, chain, (start, end)).build(wallet)

    def rows(action: str) -> list[dict[str, Any]]:
        return [row for row in source.account_list(action, wallet)
                if int(row["blockNumber"]) <= end]

    history = WalletHistory(rows("txlist"), rows("tokentx"), rows("txlistinternal"))
    return history, rows("tokennfttx") if chain.npm else []


def _context(
    chain: ChainConfig, wallet: str, sent: dict[str, dict[str, Any]],
    protocol: tuple[list[Liquidation], list[RevertLiquidation]], setup: LocationSetup,
) -> WalletContext:
    liquidations, revert_liquidations = protocol
    by_tx: dict[str, list[Liquidation]] = defaultdict(list)
    for liquidation in liquidations:
        by_tx[liquidation.tx_hash].append(liquidation)
    return WalletContext(
        wallet=wallet, sent_txs=sent, liquidations=dict(by_tx),
        revert_liquidation_hashes=frozenset(item.tx_hash for item in revert_liquidations),
        basis_overrides={tx.lower(): cost for tx, cost in setup.basis_overrides.items()},
        location=location_label(chain, wallet),
        scope=ClassifierScope(chain, setup.own_wallets),
        income_notes=dict(setup.overrides.income_notes),
        counterparty_notes=dict(setup.overrides.counterparty_notes),
    )

