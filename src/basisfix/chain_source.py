"""Read-only EVM chain data access (explorer account lists + JSON-RPC) with a disk cache.

Every response is cached as JSON keyed by request, so re-runs are deterministic and
offline-capable. Only public, keyless endpoints are used; no private data is sent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)

BLOCKSCOUT_API = "https://arbitrum.blockscout.com/api"
DEFAULT_RPC = "https://arb1.arbitrum.io/rpc"
# Blockscout serves a bot challenge to non-browser user agents.
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) basisfix/0.1"
REQUEST_TIMEOUT_SECONDS = 60
MAX_ATTEMPTS = 6
BACKOFF_SECONDS = 5.0
MIN_SECONDS_BETWEEN_CALLS = 0.4
# arb1.arbitrum.io accepts eth_getLogs spans up to 10M blocks.
LOG_BLOCK_SPAN = 10_000_000
# Keep OR-topic lists short enough for public RPC request limits.
MAX_TOPIC_ALTERNATIVES = 100
# Node error messages meaning "narrow the block range and retry".
RANGE_ERROR_MARKERS = ("timed out", "timeout", "more than", "too many", "range")

TopicFilter = list[str | list[str] | None]


class ChainSourceError(RuntimeError):
    """Raised when an upstream data source fails after retries."""


class RangeTooLargeError(ChainSourceError):
    """Raised when the node rejects a log query as too heavy for its block range."""


class HistoricalStateUnavailableError(ChainSourceError):
    """Raised when a non-archive node no longer holds state for the requested block."""


HISTORICAL_STATE_MARKER = "historical state"


class ChainSource:
    """Cached client for the explorer and RPC endpoints used by the reconstructor."""

    def __init__(
        self, cache_dir: Path, rpc_url: str = DEFAULT_RPC, explorer_api: str = BLOCKSCOUT_API,
        log_block_span: int = LOG_BLOCK_SPAN,
    ) -> None:
        """Create the client.

        Args:
            cache_dir: Directory for cached JSON responses (created if missing).
            rpc_url: JSON-RPC endpoint (archive for historical balance reads).
            explorer_api: Etherscan-compatible ``/api`` endpoint of the chain's explorer.
            log_block_span: Widest ``eth_getLogs`` block span the RPC accepts.
        """
        self._cache_dir = cache_dir
        self._rpc_url = rpc_url
        self._explorer_api = explorer_api
        self._log_block_span = log_block_span
        self._session = requests.Session()
        self._session.headers["User-Agent"] = USER_AGENT
        self._last_call = 0.0
        cache_dir.mkdir(parents=True, exist_ok=True)

    def account_list(self, action: str, address: str) -> list[dict[str, Any]]:
        """Fetch an Etherscan-compatible account list (txlist, tokentx, ...).

        Args:
            action: ``txlist``, ``tokentx``, ``txlistinternal`` or ``tokennfttx``.
            address: Wallet address.

        Returns:
            All rows in ascending block order.
        """
        params = {"module": "account", "action": action, "address": address,
                  "sort": "asc", "offset": "10000", "page": "1"}
        payload = self._cached("explorer", params, lambda: self._explorer_get(params))
        result = payload.get("result")
        if isinstance(result, list):
            return result
        if str(payload.get("message", "")).lower().startswith("no "):
            return []
        raise ChainSourceError(f"explorer error for {action}: {payload}")

    def logs(
        self, address: str, topics: TopicFilter, from_block: int, to_block: int
    ) -> list[dict[str, Any]]:
        """Fetch event logs via ``eth_getLogs``, chunking blocks and OR-topic lists.

        Args:
            address: Emitting contract.
            topics: Positional topic filter; an inner list means OR.
            from_block: First block (inclusive).
            to_block: Last block (inclusive).

        Returns:
            Matching raw RPC logs, de-duplicated and ordered by block/log index.
        """
        key = {"address": address, "topics": topics, "from": from_block, "to": to_block}

        def fetch_all() -> dict[str, Any]:
            rows: list[dict[str, Any]] = []
            for topic_chunk in _split_topic_alternatives(topics):
                rows.extend(self._logs_adaptive(address, topic_chunk, from_block, to_block))
            return {"result": _dedupe_logs(rows)}

        return self._cached("logs", key, fetch_all)["result"]

    def _logs_adaptive(
        self, address: str, topics: TopicFilter, from_block: int, to_block: int
    ) -> list[dict[str, Any]]:
        """Walk the range with a span that halves on node rejection and regrows on success."""
        rows: list[dict[str, Any]] = []
        span, start = self._log_block_span, from_block
        while start <= to_block:
            end = min(start + span - 1, to_block)
            query = {"address": address, "topics": topics,
                     "fromBlock": hex(start), "toBlock": hex(end)}
            try:
                rows.extend(self._post_rpc("eth_getLogs", [query])["result"])
            except RangeTooLargeError:
                if span == 1:
                    raise
                span = max(span // 2, 1)
                continue
            LOGGER.info("logs %s %d-%d: %d rows (span %d)", address[:10], start, end,
                        len(rows), span)
            start, span = end + 1, min(span * 2, self._log_block_span)
        return rows

    def latest_block(self) -> int:
        """Return the current block number (not cached)."""
        payload = self._post_rpc("eth_blockNumber", [])
        return int(payload["result"], 16)

    def block_timestamp(self, block_number: int) -> int:
        """Return the unix timestamp of a block."""
        block = self._rpc("eth_getBlockByNumber", [hex(block_number), False])
        return int(block["timestamp"], 16)

    def receipt(self, tx_hash: str) -> dict[str, Any]:
        """Return the transaction receipt via JSON-RPC."""
        return self._rpc("eth_getTransactionReceipt", [tx_hash])

    def call(self, to: str, data: str, block: int | None = None) -> str:
        """Execute ``eth_call`` and return the hex result.

        Args:
            to: Contract address.
            data: ABI-encoded calldata.
            block: Block to execute at; latest when omitted.
        """
        tag = hex(block) if block is not None else "latest"
        return self._rpc("eth_call", [{"to": to, "data": data}, tag])

    def native_balance(self, address: str, block: int) -> int:
        """Return the wei balance of ``address`` at ``block``."""
        return int(self._rpc("eth_getBalance", [address, hex(block)]), 16)

    def transaction_count(self, address: str, block: int) -> int:
        """Return the account nonce of ``address`` after ``block`` (archive state)."""
        return int(self._rpc("eth_getTransactionCount", [address, hex(block)]), 16)

    def block(self, block_number: int, with_transactions: bool = False) -> dict[str, Any]:
        """Return a block header, optionally with full transaction objects."""
        return self._rpc("eth_getBlockByNumber", [hex(block_number), with_transactions])

    def block_logs(self, block_number: int) -> list[dict[str, Any]]:
        """Return every log emitted in one block (no address filter)."""
        return self._rpc("eth_getLogs", [{"fromBlock": hex(block_number),
                                          "toBlock": hex(block_number)}])

    def block_at_or_before(self, timestamp: int) -> int:
        """Return the last block whose timestamp is at or before ``timestamp`` (cached probes)."""
        low, high = 0, self._pinned_latest()
        while low < high:
            middle = (low + high + 1) // 2
            if self._at_or_before(middle, timestamp):
                low = middle
            else:
                high = middle - 1
        return low

    def _at_or_before(self, block_number: int, timestamp: int) -> bool:
        try:
            return self.block_timestamp(block_number) <= timestamp
        except ChainSourceError:
            # Pruning nodes drop only ancient headers, which precede any searched time.
            return True

    def _pinned_latest(self) -> int:
        """Latest block number, frozen in the cache so later searches are reproducible."""
        payload = self._cached("pinned", {"method": "eth_blockNumber"},
                               lambda: self._post_rpc("eth_blockNumber", []))
        return int(payload["result"], 16)

    def _rpc(self, method: str, params: list[Any]) -> Any:
        key = {"method": method, "params": params}
        payload = self._cached("rpc", key, lambda: self._post_rpc(method, params))
        return payload["result"]

    def _cached(self, namespace: str, key: Any, fetch: Callable[[], Any]) -> dict[str, Any]:
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:32]
        path = self._cache_dir / f"{namespace}_{digest}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        payload = fetch()
        if payload.get("result", payload) is not None:
            # A null result is how pruned nodes answer; never freeze it in the cache.
            path.write_text(json.dumps(payload), encoding="utf-8")
        return payload

    def _explorer_get(self, params: dict[str, str]) -> dict[str, Any]:
        return self._with_retries(
            lambda: self._session.get(self._explorer_api, params=params,
                                      timeout=REQUEST_TIMEOUT_SECONDS)
        )

    def _post_rpc(self, method: str, params: list[Any]) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        payload = self._with_retries(
            lambda: self._session.post(self._rpc_url, json=body,
                                       timeout=REQUEST_TIMEOUT_SECONDS)
        )
        if "error" in payload:
            message = str(payload["error"].get("message", "")).lower()
            if any(marker in message for marker in RANGE_ERROR_MARKERS):
                raise RangeTooLargeError(f"rpc {method}: {payload['error']}")
            if HISTORICAL_STATE_MARKER in message:
                raise HistoricalStateUnavailableError(f"rpc {method}: {payload['error']}")
            raise ChainSourceError(f"rpc error {method}: {payload['error']}")
        return payload

    def _with_retries(self, send: Callable[[], requests.Response]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            wait = self._last_call + MIN_SECONDS_BETWEEN_CALLS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                response = send()
                response.raise_for_status()
                return response.json()
            except (requests.RequestException, ValueError) as error:
                last_error = error
                time.sleep(BACKOFF_SECONDS * (2**attempt))
        raise ChainSourceError(f"request failed after {MAX_ATTEMPTS} attempts: {last_error}")


def _split_topic_alternatives(topics: TopicFilter) -> list[TopicFilter]:
    """Split any oversized OR-list in the filter into several smaller filters."""
    for position, value in enumerate(topics):
        if isinstance(value, list) and len(value) > MAX_TOPIC_ALTERNATIVES:
            chunks = [value[i : i + MAX_TOPIC_ALTERNATIVES]
                      for i in range(0, len(value), MAX_TOPIC_ALTERNATIVES)]
            return [topics[:position] + [chunk] + topics[position + 1 :] for chunk in chunks]
    return [topics]


def _dedupe_logs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove duplicate logs and order by block number and log index."""
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        unique.setdefault((row["transactionHash"], row["logIndex"]), row)
    return sorted(unique.values(),
                  key=lambda row: (int(row["blockNumber"], 16), int(row["logIndex"], 16)))
