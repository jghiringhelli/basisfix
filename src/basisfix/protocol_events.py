"""Read and decode protocol events relevant to taxation (AAVE, Uniswap V3, Revert Lend)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from basisfix.chain_source import ChainSource
from basisfix.chains import ARBITRUM, ChainConfig
from basisfix.models import Liquidation, PoolTokens, PositionEvent, RevertLiquidation
from basisfix.registry import (
    POSITION_TOPICS,
    TOPIC_LIQUIDATION_CALL,
    TOPIC_POOL_MINT,
    TOPIC_REVERT_ADD,
    TOPIC_REVERT_LIQUIDATE,
)

WORD_HEX = 64
SELECTOR_TOKEN0 = "0x0dfe1681"
SELECTOR_TOKEN1 = "0xd21220a7"
REVERT_ASSET_DECIMALS = 6  # Revert Lend Arbitrum vault lends USDC.
# Combine block number and log index into one sortable ordinal.
LOG_INDEX_STRIDE = 100_000


def _words(data: str) -> list[int]:
    body = data[2:] if data.startswith("0x") else data
    return [int(body[i : i + WORD_HEX], 16) for i in range(0, len(body), WORD_HEX)]


def _address_from_word(word: str) -> str:
    return "0x" + word[-40:].lower()


def _topic_for_int(value: int) -> str:
    return "0x" + format(value, "064x")


def _topic_for_address(address: str) -> str:
    return "0x" + address.lower()[2:].rjust(WORD_HEX, "0")


def _scaled(raw: int, decimals: int) -> Decimal:
    return Decimal(raw) / (Decimal(10) ** decimals)


class ProtocolEvents:
    """Fetches decoded protocol events for one wallet within a block window."""

    def __init__(
        self, source: ChainSource, wallet: str, blocks: tuple[int, int],
        chain: ChainConfig = ARBITRUM,
    ) -> None:
        """Create the reader.

        Args:
            source: Cached chain data client.
            wallet: Wallet address.
            blocks: Inclusive ``(from_block, to_block)`` window to scan.
            chain: Chain whose protocol contracts and tokens are used.
        """
        self._source = source
        self._chain = chain
        self._wallet = wallet.lower()
        self._from_block, self._to_block = blocks
        self._pool_cache: dict[str, PoolTokens | None] = {}

    def _log_time(self, log: dict[str, Any]) -> datetime:
        """Return block time, querying the block when the node omits ``blockTimestamp``."""
        seconds = int(log.get("blockTimestamp") or "0x0", 16)
        if seconds == 0:
            seconds = self._source.block_timestamp(int(log["blockNumber"], 16))
        return datetime.fromtimestamp(seconds, tz=UTC)

    def _logs(self, address: str, topics: list[Any]) -> list[dict[str, Any]]:
        return self._source.logs(address, topics, self._from_block, self._to_block)

    def aave_liquidations(self) -> list[Liquidation]:
        """Return every AAVE V3 ``LiquidationCall`` where the wallet was the borrower."""
        if self._chain.aave_pool is None:
            return []
        logs = self._logs(
            self._chain.aave_pool,
            [TOPIC_LIQUIDATION_CALL, None, None, _topic_for_address(self._wallet)],
        )
        liquidations = []
        for log in logs:
            collateral = self._chain.tokens[_address_from_word(log["topics"][1])]
            debt = self._chain.tokens[_address_from_word(log["topics"][2])]
            debt_raw, collateral_raw, *_ = _words(log["data"])
            liquidations.append(
                Liquidation(
                    tx_hash=log["transactionHash"].lower(),
                    timestamp=self._log_time(log),
                    collateral_class=collateral.asset_class,
                    collateral_quantity=_scaled(collateral_raw, collateral.decimals),
                    debt_class=debt.asset_class,
                    debt_quantity=_scaled(debt_raw, debt.decimals),
                )
            )
        return liquidations

    def revert_token_ids(self) -> dict[int, int]:
        """Return Revert Lend vault positions of the wallet mapped to their first-seen block.

        Replaced positions (``oldTokenId`` of an auto-rebalance) are included; when they were
        never added themselves, the scan window start is used as their first block.
        """
        first_seen: dict[int, int] = {}
        if self._chain.revert_vault is None:
            return first_seen
        for log in self._logs(self._chain.revert_vault, [TOPIC_REVERT_ADD]):
            owner_word, old_token_id = _words(log["data"])[:2]
            if _address_from_word(format(owner_word, "064x")) != self._wallet:
                continue
            block = int(log["blockNumber"], 16)
            first_seen.setdefault(int(log["topics"][1], 16), block)
            if old_token_id:
                first_seen.setdefault(old_token_id, self._from_block)
        return first_seen

    def revert_liquidations(self, token_ids: Iterable[int]) -> list[RevertLiquidation]:
        """Return Revert Lend liquidations of the given positions.

        Scans every vault ``Liquidate`` log with a single-topic filter (nodes reject wide
        block spans for multi-valued topic filters) and keeps the wallet's positions.
        """
        wanted = set(token_ids)
        found: list[RevertLiquidation] = []
        if self._chain.revert_vault is None or not wanted:
            return found
        for log in self._logs(self._chain.revert_vault, [TOPIC_REVERT_LIQUIDATE]):
            token_id = int(log["topics"][1], 16)
            if token_id not in wanted:
                continue
            words = _words(log["data"])
            # Indexed liquidator/owner shift the non-indexed fields left by two words.
            cost_raw = words[1] if len(log["topics"]) == 4 else words[3]
            found.append(
                RevertLiquidation(
                    tx_hash=log["transactionHash"].lower(),
                    token_id=token_id,
                    debt_repaid_usd=_scaled(cost_raw, REVERT_ASSET_DECIMALS),
                )
            )
        return found

    def position_events(self, first_blocks: dict[int, int]) -> dict[int, list[PositionEvent]]:
        """Return Increase/Decrease/Collect events per Uniswap V3 position.

        Args:
            first_blocks: Position id mapped to the first block it can have events in.
        """
        events: dict[int, list[PositionEvent]] = defaultdict(list)
        for token_id, first_block in sorted(first_blocks.items()):
            start = max(first_block, self._from_block)
            logs = self._source.logs(str(self._chain.npm), [None, _topic_for_int(token_id)],
                                     start, self._to_block)
            for log in logs:
                kind = POSITION_TOPICS.get(log["topics"][0].lower())
                if kind is not None:
                    events[token_id].append(self._position_event(log, token_id, kind))
        return events

    def receipt_position_events(self, tx_hashes: Iterable[str]) -> dict[int, list[PositionEvent]]:
        """Decode position events from receipts of the given (wallet-sent) transactions.

        Used on chains where wide ``eth_getLogs`` scans are impractical; every liquidity
        change of a wallet-owned position is sent by the wallet itself.
        """
        events: dict[int, list[PositionEvent]] = defaultdict(list)
        if self._chain.npm is None:
            return events
        for tx_hash in tx_hashes:
            for log in self._source.receipt(tx_hash)["logs"]:
                if log["address"].lower() != self._chain.npm or len(log["topics"]) < 2:
                    continue
                kind = POSITION_TOPICS.get(log["topics"][0].lower())
                if kind is not None:
                    token_id = int(log["topics"][1], 16)
                    events[token_id].append(self._position_event(log, token_id, kind))
        return events

    def _position_event(self, log: dict[str, Any], token_id: int, kind: str) -> PositionEvent:
        first, amount0, amount1 = _words(log["data"])[:3]
        return PositionEvent(
            tx_hash=log["transactionHash"].lower(),
            timestamp=self._log_time(log),
            token_id=token_id,
            kind=kind,
            liquidity=Decimal(first) if kind != "Collect" else Decimal(0),
            amount0=Decimal(amount0),
            amount1=Decimal(amount1),
            log_index=int(log["blockNumber"], 16) * LOG_INDEX_STRIDE + int(log["logIndex"], 16),
        )

    def pool_tokens(self, first_increase: PositionEvent) -> PoolTokens | None:
        """Resolve a position's pool tokens from the pool ``Mint`` log in its mint tx.

        Returns:
            Token classes/decimals, or None if the pool or its tokens are unknown.
        """
        receipt = self._source.receipt(first_increase.tx_hash)
        for log in receipt["logs"]:
            if not log["topics"] or log["topics"][0].lower() != TOPIC_POOL_MINT:
                continue
            words = _words(log["data"])
            if (Decimal(words[2]), Decimal(words[3])) == (
                first_increase.amount0, first_increase.amount1
            ):
                return self._tokens_of_pool(log["address"].lower())
        return None

    def _tokens_of_pool(self, pool: str) -> PoolTokens | None:
        if pool not in self._pool_cache:
            token0 = _address_from_word(self._source.call(pool, SELECTOR_TOKEN0))
            token1 = _address_from_word(self._source.call(pool, SELECTOR_TOKEN1))
            info0, info1 = self._chain.tokens.get(token0), self._chain.tokens.get(token1)
            self._pool_cache[pool] = (
                PoolTokens(info0.asset_class, info0.decimals, info1.asset_class, info1.decimals)
                if info0 and info1
                else None
            )
        return self._pool_cache[pool]
