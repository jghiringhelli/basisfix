"""Apply categorized wallet flows (and gas) to the ledger in chronological order."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby
from typing import Any

from basisfix.carryover import BasisTransit, TransitRegistry
from basisfix.classifier import ClassifierScope, TxCategory, classify
from basisfix.ledger import Ledger, Sale
from basisfix.models import EventKind, IncomeItem, Liquidation, ReviewItem, TxFlow
from basisfix.registry import DEBT_BURN_SUFFIX, DEBT_MINT_SUFFIX, NATIVE_CLASS, STABLE_CLASS
from basisfix.transfers import TransferHandler
from basisfix.valuation import FLAG_UNPRICED, cash_leg, fill_unpriced, priced

_EXCHANGE_CATEGORIES = {
    TxCategory.LP, TxCategory.SWAP, TxCategory.UNKNOWN_CONTRACT,
    TxCategory.REVERT_LIQUIDATION,
}
_EXTERNAL_CATEGORIES = {TxCategory.BRIDGE, TxCategory.INBOUND, TxCategory.TRANSFER_OUT}


@dataclass(frozen=True)
class WalletContext:
    """Inputs the processor needs besides the flows themselves."""

    wallet: str
    sent_txs: dict[str, dict[str, Any]]
    liquidations: dict[str, list[Liquidation]]
    revert_liquidation_hashes: frozenset[str]
    basis_overrides: dict[str, Decimal] = field(default_factory=dict)
    location: str = ""
    scope: ClassifierScope | None = None
    income_notes: dict[str, str] = field(default_factory=dict)
    counterparty_notes: dict[str, str] = field(default_factory=dict)


class WalletProcessor:
    """Turns wallet flows into disposals, income, lots and review items."""

    def __init__(
        self, ledger: Ledger, context: WalletContext, transits: TransitRegistry | None = None,
        transfers: TransferHandler | None = None,
    ) -> None:
        """Create the processor.

        Args:
            ledger: Ledger to write into.
            context: Wallet metadata and pre-decoded protocol events.
            transits: Open LP carryover transits; exchanges in those transactions are
                routed through them instead of being realized.
            transfers: Matched own-account transfers (exchange withdrawals, bridges).
        """
        self._ledger = ledger
        self._context = context
        self._transits = transits or TransitRegistry(ledger, frozenset())
        self._transfers = transfers
        self._special = dict.fromkeys(context.liquidations, TxCategory.LIQUIDATION)
        self._special.update(
            dict.fromkeys(context.revert_liquidation_hashes, TxCategory.REVERT_LIQUIDATION)
        )
        self._special.update(dict.fromkeys(context.income_notes, TxCategory.OTHER_INCOME))

    def run(self, flows: list[TxFlow], gas_by_tx: dict[str, Decimal]) -> dict[str, TxCategory]:
        """Process every transaction in time order.

        Returns:
            Category assigned to each processed transaction hash.
        """
        categories: dict[str, TxCategory] = {}
        for tx_hash, group in groupby(flows, key=lambda flow: flow.tx_hash):
            categories[tx_hash] = self.process_tx(list(group))
        self.remove_gas(gas_by_tx)
        return categories

    def process_tx(self, tx_flows: list[TxFlow]) -> TxCategory:
        """Classify and apply the flows of one transaction.

        Returns:
            The category assigned to the transaction.
        """
        category = self.categorize(tx_flows)
        self._apply(category, tx_flows)
        return category

    def categorize(self, tx_flows: list[TxFlow]) -> TxCategory:
        """Return the category of one transaction without applying it (pure)."""
        sent = self._context.sent_txs.get(tx_flows[0].tx_hash)
        return classify(tx_flows, sent, self._special, self._context.wallet, self._context.scope)

    def remove_gas(self, gas_by_tx: dict[str, Decimal]) -> None:
        """Remove all gas paid from ETH lots (call once, after every transaction)."""
        # Arbitrum gas is negligible; it leaves the book at the end without a recognized loss.
        total = sum(gas_by_tx.values(), Decimal(0))
        self._ledger.report.gas_eth = total
        self._ledger.remove(NATIVE_CLASS, min(total, self._ledger.book.balance(NATIVE_CLASS)))

    def _apply(self, category: TxCategory, flows: list[TxFlow]) -> None:
        if category in (TxCategory.POISONING, TxCategory.OWN_TRANSFER):
            # One lot book spans every own wallet, so own transfers move nothing.
            return
        if category is TxCategory.LIQUIDATION:
            self._liquidation(flows)
            return
        if category is TxCategory.OTHER_INCOME:
            self._other_income(flows)
            return
        remaining = [flow for flow in flows if not self._debt_flow(flow)]
        if category is TxCategory.AAVE:
            for flow in remaining:
                self._aave_balance_change(flow)
        elif category in _EXCHANGE_CATEGORIES:
            transit = self._transits.for_tx(flows[0].tx_hash)
            if transit is not None and category is not TxCategory.REVERT_LIQUIDATION:
                self._into_transit(transit, remaining)
                return
            self._exchange(category, remaining, cash_leg(flows))
        elif category in _EXTERNAL_CATEGORIES:
            for flow in remaining:
                self._external(category, flow)

    def _into_transit(self, transit: BasisTransit, flows: list[TxFlow]) -> None:
        """Deposits feed the LP container's basis; returned tokens draw from it."""
        for flow in flows:
            value = self._ledger.fair_value(flow.asset_class, flow.quantity, flow.timestamp)
            if flow.quantity < 0:
                transit.contribute_lots(flow.asset_class, -flow.quantity, value)
            else:
                transit.claim(flow.asset_class, flow.quantity, value)

    def _debt_flow(self, flow: TxFlow) -> bool:
        """Handle borrow/repay of a non-cash asset; return True if the flow was consumed."""
        borrowed = any(token.endswith(DEBT_MINT_SUFFIX) for token in flow.tokens)
        repaid = any(token.endswith(DEBT_BURN_SUFFIX) for token in flow.tokens)
        if not (borrowed or repaid):
            return False
        if flow.quantity > 0:
            value = self._ledger.fair_value(flow.asset_class, flow.quantity, flow.timestamp)
            self._ledger.acquire(flow.asset_class, flow.quantity, value, flow.timestamp)
        elif flow.quantity < 0:
            self._sell_at_market(flow, EventKind.REPAY_OUT, ("AAVE_REPAY",))
        return True

    def _aave_balance_change(self, flow: TxFlow) -> None:
        if flow.quantity > 0:
            value = self._ledger.fair_value(flow.asset_class, flow.quantity, flow.timestamp)
            self._ledger.income(
                IncomeItem(flow.timestamp, flow.asset_class, flow.quantity, value,
                           EventKind.AAVE_INTEREST, flow.tx_hash)
            )
        elif flow.quantity < 0:
            self._external(TxCategory.TRANSFER_OUT, flow)

    def _liquidation(self, flows: list[TxFlow]) -> None:
        for event in self._context.liquidations[flows[0].tx_hash]:
            seized = next(
                (-f.quantity for f in flows if f.asset_class == event.collateral_class), None
            )
            accrued = event.collateral_quantity - seized if seized is not None else Decimal(0)
            if accrued > 0:
                self._aave_balance_change(_with_quantity(flows[0], event, accrued))
            # The protocol fee leaves the wallet on top of liquidatedCollateralAmount.
            disposed = max(event.collateral_quantity, seized or Decimal(0))
            proceeds = self._ledger.fair_value(event.debt_class, event.debt_quantity,
                                               event.timestamp)
            self._ledger.dispose(
                Sale(event.collateral_class, disposed, proceeds,
                     event.timestamp, EventKind.LIQUIDATION, event.tx_hash, ("AAVE_LIQUIDATION",))
            )

    def _exchange(self, category: TxCategory, flows: list[TxFlow], cash: Decimal) -> None:
        assets = [f for f in flows if f.asset_class != STABLE_CLASS and f.quantity != 0]
        flags = (category.value,)
        markets = {f.asset_class: self._ledger.try_fair_value(f.asset_class, f.quantity,
                                                              f.timestamp) for f in assets}
        values = fill_unpriced(markets, assets, cash)
        for flow in assets:
            value, extra = priced(values[flow.asset_class], cash, flow, len(assets))
            if markets[flow.asset_class] is None:
                value, extra = values[flow.asset_class], (FLAG_UNPRICED,)
            if flow.quantity < 0:
                self._ledger.dispose(
                    Sale(flow.asset_class, -flow.quantity, value, flow.timestamp,
                         EventKind.SWAP_OUT, flow.tx_hash, flags + extra)
                )
            else:
                self._ledger.acquire(flow.asset_class, flow.quantity, value, flow.timestamp,
                                     estimated=markets[flow.asset_class] is None)
        if category is TxCategory.UNKNOWN_CONTRACT:
            for flow in flows:
                self._flag(flow, "unknown contract treated as exchange")

    def _other_income(self, flows: list[TxFlow]) -> None:
        """Receipt documented as payment for services (ordinary income at FMV)."""
        note = self._context.income_notes[flows[0].tx_hash]
        for flow in (f for f in flows if f.quantity > 0):
            value = self._ledger.fair_value(flow.asset_class, flow.quantity, flow.timestamp)
            self._ledger.income(IncomeItem(flow.timestamp, flow.asset_class, flow.quantity,
                                           value, EventKind.OTHER_INCOME, flow.tx_hash, note))
            self._flag(flow, f"OTHER_INCOME: {note}", value)

    def _external(self, category: TxCategory, flow: TxFlow) -> None:
        if self._transfers and self._transfers.handle(self._context.location, flow):
            return
        market = self._ledger.try_fair_value(flow.asset_class, flow.quantity, flow.timestamp)
        value = market if market is not None else Decimal(0)
        unpriced = " (no market price: valued at $0)" if market is None else ""
        if flow.quantity > 0:
            override = self._context.basis_overrides.get(flow.tx_hash)
            basis = override if override is not None else value
            self._ledger.acquire(flow.asset_class, flow.quantity, basis, flow.timestamp,
                                 estimated=override is None)
            reason = f"{category.value}: inbound, basis {'documented' if override else 'FMV'}"
        else:
            self._ledger.remove(flow.asset_class, -flow.quantity)
            reason = f"{category.value}: outbound, lots removed without gain/loss"
        self._flag(flow, reason + unpriced, value)

    def _sell_at_market(self, flow: TxFlow, kind: EventKind, flags: tuple[str, ...]) -> None:
        value = self._ledger.fair_value(flow.asset_class, flow.quantity, flow.timestamp)
        self._ledger.dispose(
            Sale(flow.asset_class, -flow.quantity, value, flow.timestamp, kind,
                 flow.tx_hash, flags)
        )

    def _flag(self, flow: TxFlow, reason: str, value: Decimal | None = None) -> None:
        if value is None:
            value = self._ledger.try_fair_value(flow.asset_class, flow.quantity,
                                                flow.timestamp) or Decimal(0)
        notes = [self._context.counterparty_notes[address] for address in sorted(
            flow.counterparties) if address in self._context.counterparty_notes]
        self._ledger.review(
            ReviewItem(flow.timestamp, flow.tx_hash, flow.asset_class, flow.quantity, value,
                       "; ".join([reason, *notes]), _label(self._context.location, flow))
        )


def _label(location: str, flow: TxFlow) -> str:
    counterparties = " ".join(sorted(flow.counterparties))
    return f"[{location}] {counterparties}" if location else counterparties


def _with_quantity(flow: TxFlow, event: Liquidation, quantity: Decimal) -> TxFlow:
    return TxFlow(flow.tx_hash, event.timestamp, event.collateral_class, quantity,
                  flow.counterparties, flow.tokens)

