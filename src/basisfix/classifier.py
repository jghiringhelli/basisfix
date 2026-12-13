"""Pure transaction categorization from the wallet's point of view."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from basisfix.chains import ARBITRUM, ChainConfig
from basisfix.models import TxFlow
from basisfix.registry import DEBT_BURN_SUFFIX, DEBT_MINT_SUFFIX, ZERO_ADDRESS
from basisfix.wallet_flows import is_poisoning_address

EMPTY_CALLDATA = "0x"
DEBT_MARKERS = (DEBT_MINT_SUFFIX, DEBT_BURN_SUFFIX)


class TxCategory(StrEnum):
    """How a transaction's wallet flows are taxed."""

    LIQUIDATION = "LIQUIDATION"
    REVERT_LIQUIDATION = "REVERT_LIQUIDATION"
    AAVE = "AAVE"
    LP = "LP"
    SWAP = "SWAP"
    BRIDGE = "BRIDGE"
    INBOUND = "INBOUND"
    TRANSFER_OUT = "TRANSFER_OUT"
    UNKNOWN_CONTRACT = "UNKNOWN_CONTRACT"
    POISONING = "POISONING"
    OWN_TRANSFER = "OWN_TRANSFER"
    OTHER_INCOME = "OTHER_INCOME"


@dataclass(frozen=True)
class ClassifierScope:
    """Chain contracts and the taxpayer's own wallets (all lower-cased)."""

    chain: ChainConfig = ARBITRUM
    own_wallets: frozenset[str] = frozenset()


def _category_of(addresses: Iterable[str], chain: ChainConfig) -> TxCategory | None:
    known = set(addresses)
    # Checked in order: the first matching contract set wins.
    for contracts, category in (
        (chain.aave_contracts, TxCategory.AAVE),
        (chain.lp_contracts, TxCategory.LP),
        (chain.swap_contracts, TxCategory.SWAP),
        (chain.bridge_contracts, TxCategory.BRIDGE),
    ):
        if known & contracts:
            return category
    return None


def classify(
    flows: list[TxFlow],
    sent_tx: dict[str, Any] | None,
    special: dict[str, TxCategory],
    wallet: str,
    scope: ClassifierScope | None = None,
) -> TxCategory:
    """Categorize one transaction.

    Args:
        flows: All wallet flows of the transaction.
        sent_tx: Explorer ``txlist`` row if the wallet sent the transaction, else None.
        special: Pre-identified hashes (liquidations) mapped to their category.
        wallet: Lower-cased wallet address.
        scope: Chain contract sets and own wallets (Arbitrum, no other wallets if omitted).

    Returns:
        The tax category for the transaction.
    """
    tx_hash = flows[0].tx_hash
    if tx_hash in special:
        return special[tx_hash]
    counterparties = {address for flow in flows for address in flow.counterparties}
    counterparties.discard(ZERO_ADDRESS)
    if counterparties and all(is_poisoning_address(a, wallet) for a in counterparties):
        return TxCategory.POISONING
    scope = scope or ClassifierScope()
    if counterparties and counterparties <= scope.own_wallets:
        return TxCategory.OWN_TRANSFER
    chain = scope.chain
    if sent_tx is None:
        if any(token.endswith(DEBT_MARKERS) for flow in flows for token in flow.tokens):
            # Debt moved by an approved third-party executor (e.g. repay with collateral).
            return TxCategory.SWAP
        return _category_of(counterparties, chain) or TxCategory.INBOUND
    target = (sent_tx.get("to") or "").lower()
    by_target = _category_of({target}, chain)
    if by_target is TxCategory.AAVE and counterparties - chain.aave_contracts:
        # Pool call routed through a third-party adapter (flash-loan collateral swap).
        return TxCategory.SWAP
    if by_target:
        return by_target
    if target in chain.tokens or (sent_tx.get("input") or EMPTY_CALLDATA) == EMPTY_CALLDATA:
        return TxCategory.TRANSFER_OUT
    return _category_of(counterparties, chain) or TxCategory.UNKNOWN_CONTRACT
