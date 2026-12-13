"""Rebuild a wallet's explorer-style history from an archive JSON-RPC node alone.

Used for chains whose explorer API is unreachable. Every RPC answer is cached by
:class:`ChainSource`, so a rebuilt history is reproducible offline.

* Own transactions: blocks where the account nonce changes (bisection), then the block body.
* Token/NFT transfers of own transactions: decoded from their receipts.
* Inbound transfers: between consecutive own-transaction blocks a balance can only grow,
  so bisecting each token's (and the native) balance finds every receiving block.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from basisfix.chain_source import ChainSource
from basisfix.chains import ChainConfig
from basisfix.registry import TOPIC_ERC20_TRANSFER
from basisfix.wallet_flows import WalletHistory

SELECTOR_BALANCE_OF = "0x70a08231"
ERC721_TOPIC_COUNT = 4
ADDRESS_HEX = 40


def change_blocks(read: Callable[[int], int], low: int, high: int) -> list[int]:
    """Return blocks ``b`` in ``(low, high]`` where ``read(b) != read(b - 1)``.

    Assumes ``read`` is monotonic over the range (nonce; balance with no outflows).
    """
    if high <= low or read(low) == read(high):
        return []
    if high == low + 1:
        return [high]
    middle = (low + high) // 2
    return change_blocks(read, low, middle) + change_blocks(read, middle, high)


def _address(word: str) -> str:
    return "0x" + word[-ADDRESS_HEX:].lower()


def _topic(address: str) -> str:
    return "0x" + address.lower()[2:].rjust(64, "0")


class RpcHistoryBuilder:
    """Builds :class:`WalletHistory` rows for one wallet on one chain from RPC data."""

    def __init__(self, source: ChainSource, chain: ChainConfig, blocks: tuple[int, int]) -> None:
        """Create the builder.

        Args:
            source: Cached client of the chain's archive RPC.
            chain: Chain configuration (token whitelist, position manager).
            blocks: Inclusive window; the wallet's state before ``blocks[0]`` is the opening.
        """
        self._source = source
        self._chain = chain
        self._start, self._end = blocks

    def build(self, wallet: str) -> tuple[WalletHistory, list[dict[str, Any]]]:
        """Return the wallet history plus ERC-721 rows of the chain's position manager."""
        me = wallet.lower()
        own_blocks = change_blocks(lambda b: self._source.transaction_count(me, b),
                                   self._start - 1, self._end)
        transactions: list[dict[str, Any]] = []
        tokens: list[dict[str, Any]] = []
        internals: list[dict[str, Any]] = []
        nfts: list[dict[str, Any]] = []
        for number in own_blocks:
            block = self._source.block(number, with_transactions=True)
            for tx in block["transactions"]:
                if tx["from"].lower() != me:
                    continue
                receipt = self._source.receipt(tx["hash"])
                transactions.append(_tx_row(tx, receipt, block))
                tokens.extend(self._receipt_transfers(receipt, block, me, nfts))
            internals.extend(self._own_block_internal(me, number, transactions))
        # Between own transactions balances only grow: [after own block, before next one].
        starts = [self._start - 1, *own_blocks]
        ends = [number - 1 for number in own_blocks] + [self._end]
        for low, high in zip(starts, ends, strict=True):
            tokens.extend(self._inbound_tokens(me, low, high))
            transactions_in, internals_in = self._inbound_native(me, low, high)
            transactions.extend(transactions_in)
            internals.extend(internals_in)
        return WalletHistory(transactions, tokens, internals), nfts

    def _receipt_transfers(
        self, receipt: dict[str, Any], block: dict[str, Any], me: str, nfts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        rows = []
        for log in receipt["logs"]:
            topics = log["topics"]
            if len(topics) < 3 or topics[0].lower() != TOPIC_ERC20_TRANSFER:
                continue
            sender, receiver = _address(topics[1]), _address(topics[2])
            if me not in (sender, receiver):
                continue
            if len(topics) == ERC721_TOPIC_COUNT:
                if log["address"].lower() == self._chain.npm:
                    nfts.append(_row(log, block, sender, receiver,
                                     tokenID=str(int(topics[3], 16))))
                continue
            rows.append(_row(log, block, sender, receiver, value=str(int(log["data"], 16))))
        return rows

    def _own_block_internal(
        self, me: str, number: int, transactions: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Native received inside own transactions (e.g. WETH unwrapped by a router)."""
        own = [row for row in transactions if int(row["blockNumber"]) == number
               and row["from"].lower() == me]
        change = (self._source.native_balance(me, number)
                  - self._source.native_balance(me, number - 1))
        spent = sum(int(row["value"]) + int(row["gasUsed"]) * int(row["gasPrice"])
                    + int(row.get("l1Fee") or 0) for row in own)
        received = change + spent
        carrier = next((row for row in own if row["input"] != "0x"), None)
        if received <= 0 or carrier is None:
            return []
        return [{"hash": carrier["hash"], "blockNumber": carrier["blockNumber"],
                 "timeStamp": carrier["timeStamp"], "from": carrier["to"], "to": me,
                 "value": str(received), "isError": "0"}]

    def _inbound_tokens(self, me: str, low: int, high: int) -> list[dict[str, Any]]:
        calldata = SELECTOR_BALANCE_OF + me[2:].rjust(64, "0")
        rows = []
        for token in self._chain.tokens:
            def balance(block: int, token: str = token) -> int:
                return int(self._source.call(token, calldata, block), 16)
            for number in change_blocks(balance, low, high):
                logs = self._source.logs(token, [TOPIC_ERC20_TRANSFER, None, _topic(me)],
                                         number, number)
                block = self._source.block(number)
                rows.extend(_row(log, block, _address(log["topics"][1]), me,
                                 value=str(int(log["data"], 16))) for log in logs)
        return rows

    def _inbound_native(
        self, me: str, low: int, high: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        transactions, internals = [], []
        for number in change_blocks(lambda b: self._source.native_balance(me, b), low, high):
            block = self._source.block(number, with_transactions=True)
            direct = [tx for tx in block["transactions"]
                      if (tx.get("to") or "").lower() == me and int(tx["value"], 16) > 0]
            if direct:
                transactions.extend(_tx_row(tx, self._source.receipt(tx["hash"]), block)
                                    for tx in direct)
                continue
            delta = (self._source.native_balance(me, number)
                     - self._source.native_balance(me, number - 1))
            tx = self._carrier_of(me, number, block)
            internals.append({"hash": tx["hash"], "blockNumber": str(number),
                              "timeStamp": str(int(block["timestamp"], 16)),
                              "from": (tx.get("to") or "").lower(), "to": me,
                              "value": str(delta), "isError": "0"})
        return transactions, internals

    def _carrier_of(self, me: str, number: int, block: dict[str, Any]) -> dict[str, Any]:
        """Find the transaction whose logs mention the wallet (e.g. a bridge fill)."""
        needle = me[2:]
        hashes = [log["transactionHash"] for log in self._source.block_logs(number)
                  if needle in log["data"].lower()
                  or any(needle in topic.lower() for topic in log["topics"])]
        by_hash = {tx["hash"]: tx for tx in block["transactions"]}
        for tx_hash in hashes:
            if tx_hash in by_hash:
                return by_hash[tx_hash]
        raise LookupError(f"no transaction in block {number} explains native inflow to {me}")


def _tx_row(tx: dict[str, Any], receipt: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
    return {
        "hash": tx["hash"].lower(), "blockNumber": str(int(tx["blockNumber"], 16)),
        "timeStamp": str(int(block["timestamp"], 16)), "from": tx["from"].lower(),
        "to": (tx.get("to") or "").lower(), "value": str(int(tx["value"], 16)),
        "input": tx["input"], "gasUsed": str(int(receipt["gasUsed"], 16)),
        "gasPrice": str(int(receipt["effectiveGasPrice"], 16)),
        "l1Fee": str(int(receipt.get("l1Fee") or "0x0", 16)),
        "isError": "0" if receipt["status"] == "0x1" else "1",
    }


def _row(
    log: dict[str, Any], block: dict[str, Any], sender: str, receiver: str, **extra: str
) -> dict[str, Any]:
    return {
        "hash": log["transactionHash"].lower(), "blockNumber": str(int(log["blockNumber"], 16)),
        "timeStamp": str(int(block["timestamp"], 16)), "from": sender, "to": receiver,
        "contractAddress": log["address"].lower(), **extra,
    }
