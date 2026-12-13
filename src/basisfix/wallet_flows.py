"""Collapse raw explorer rows into per-transaction, per-asset-class net wallet flows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from basisfix.models import TxFlow
from basisfix.registry import (
    DEBT_BURN_SUFFIX,
    DEBT_MINT_SUFFIX,
    NATIVE_CLASS,
    NATIVE_DECIMALS,
    TOKENS,
    TokenInfo,
    TokenKind,
)

POISON_PREFIX_CHARS = 6  # "0x" + 4 hex characters
POISON_SUFFIX_CHARS = 4


@dataclass
class _Accumulator:
    timestamp: datetime
    quantity: Decimal = Decimal(0)
    counterparties: set[str] = field(default_factory=set)
    tokens: set[str] = field(default_factory=set)
    debt_change: Decimal = Decimal(0)


@dataclass(frozen=True)
class WalletHistory:
    """Raw explorer rows for one wallet."""

    transactions: list[dict[str, Any]]
    token_transfers: list[dict[str, Any]]
    internal_transfers: list[dict[str, Any]]


def is_poisoning_address(candidate: str, wallet: str) -> bool:
    """Return True when ``candidate`` imitates ``wallet`` (address-poisoning attack).

    Args:
        candidate: Lower-cased counterparty address.
        wallet: Lower-cased wallet address.

    Returns:
        True if prefix and suffix match but the address differs.
    """
    return (
        candidate != wallet
        and candidate[:POISON_PREFIX_CHARS] == wallet[:POISON_PREFIX_CHARS]
        and candidate[-POISON_SUFFIX_CHARS:] == wallet[-POISON_SUFFIX_CHARS:]
    )


def build_flows(
    history: WalletHistory, wallet: str, tokens: Mapping[str, TokenInfo] | None = None,
    native_class: str = NATIVE_CLASS,
) -> list[TxFlow]:
    """Build net per-class flows for every transaction touching the wallet.

    Args:
        history: Explorer rows (txlist, tokentx, txlistinternal).
        wallet: Wallet address (any case).
        tokens: Token whitelist of the chain (Arbitrum registry when omitted).
        native_class: Asset class of the chain's gas token.

    Returns:
        Flows sorted by time then hash. Debt-token movements contribute no quantity; they
        are recorded in ``tokens`` (borrow/repay markers) and in ``debt_change``.
    """
    me = wallet.lower()
    buckets: dict[tuple[str, str], _Accumulator] = {}
    for row in history.transactions:
        if row.get("isError") == "1":
            continue
        _add_native(buckets, row, me, native_class)
    for row in history.internal_transfers:
        if row.get("isError", "0") == "0":
            _add_native(buckets, row, me, native_class)
    whitelist = TOKENS if tokens is None else tokens
    for row in history.token_transfers:
        _add_token(buckets, row, me, whitelist)
    flows = [
        TxFlow(
            tx_hash=tx_hash,
            timestamp=acc.timestamp,
            asset_class=asset_class,
            quantity=acc.quantity,
            counterparties=frozenset(acc.counterparties),
            tokens=frozenset(acc.tokens),
            debt_change=acc.debt_change,
        )
        for (tx_hash, asset_class), acc in buckets.items()
        if acc.quantity != 0 or any(token.startswith("debt:") for token in acc.tokens)
    ]
    return sorted(flows, key=lambda flow: (flow.timestamp, flow.tx_hash, flow.asset_class))


def gas_paid_eth(transactions: Iterable[dict[str, Any]], wallet: str) -> dict[str, Decimal]:
    """Return native gas paid per transaction sent by the wallet (including failed ones).

    Rollups that charge a separate L1 data fee (Base) report it as ``l1Fee``.
    """
    me = wallet.lower()
    scale = Decimal(10) ** NATIVE_DECIMALS
    return {
        row["hash"].lower(): (Decimal(row["gasUsed"]) * Decimal(row["gasPrice"])
                              + Decimal(row.get("l1Fee") or 0)) / scale
        for row in transactions
        if row["from"].lower() == me
    }


def _timestamp(row: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(int(row["timeStamp"]), tz=UTC)


def _bucket(
    buckets: dict[tuple[str, str], _Accumulator], row: dict[str, Any], asset_class: str
) -> _Accumulator:
    tx_hash = row.get("hash") or row["transactionHash"]
    key = (tx_hash.lower(), asset_class)
    if key not in buckets:
        buckets[key] = _Accumulator(timestamp=_timestamp(row))
    return buckets[key]


def _signed_counterparty(row: dict[str, Any], me: str) -> tuple[int, str] | None:
    sender, receiver = row["from"].lower(), (row.get("to") or "").lower()
    if sender == me and receiver == me:
        return None
    if receiver == me:
        return 1, sender
    if sender == me:
        return -1, receiver
    return None


def _add_native(
    buckets: dict[tuple[str, str], _Accumulator], row: dict[str, Any], me: str,
    native_class: str,
) -> None:
    value = Decimal(row.get("value") or 0)
    direction = _signed_counterparty(row, me)
    if value == 0 or direction is None:
        return
    sign, counterparty = direction
    acc = _bucket(buckets, row, native_class)
    acc.quantity += sign * value / (Decimal(10) ** NATIVE_DECIMALS)
    acc.counterparties.add(counterparty)
    acc.tokens.add(native_class)


def _add_token(
    buckets: dict[tuple[str, str], _Accumulator], row: dict[str, Any], me: str,
    tokens: Mapping[str, TokenInfo],
) -> None:
    info = tokens.get(row["contractAddress"].lower())
    direction = _signed_counterparty(row, me)
    if info is None or direction is None:
        return
    sign, counterparty = direction
    acc = _bucket(buckets, row, info.asset_class)
    acc.tokens.add(info.key)
    if info.kind is TokenKind.DEBT:
        acc.tokens.add(info.key + (DEBT_MINT_SUFFIX if sign > 0 else DEBT_BURN_SUFFIX))
        acc.debt_change += sign * Decimal(row["value"]) / (Decimal(10) ** info.decimals)
        return
    acc.quantity += sign * Decimal(row["value"]) / (Decimal(10) ** info.decimals)
    acc.counterparties.add(counterparty)
