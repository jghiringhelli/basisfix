"""Tax ledger: applies acquisitions, disposals, income and review items to a lot book."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from basisfix.lots import LotBook, LotSlice, holding_term
from basisfix.models import Disposal, EventKind, IncomeItem, ReviewItem, TaxReport
from basisfix.prices import PriceOracle, PriceUnavailableError
from basisfix.registry import STABLE_CLASS

FLAG_ESTIMATED_BASIS = "FMV_BASIS"
FLAG_NO_BASIS = "NO_BASIS"
QUANTITY_FORMAT = ".8f"


@dataclass(frozen=True)
class Sale:
    """One disposal to realize (parameter object for :meth:`Ledger.dispose`)."""

    asset: str
    quantity: Decimal
    proceeds_usd: Decimal
    at: datetime
    source: EventKind
    tx_hash: str
    flags: tuple[str, ...] = ()


class Ledger:
    """Mutable accounting state for one reconstruction run.

    Stablecoins (``USD`` class) are cash: they never create lots or disposals.
    """

    def __init__(self, oracle: PriceOracle) -> None:
        """Create an empty ledger.

        Args:
            oracle: Historical USD price source.
        """
        self.oracle = oracle
        self.book = LotBook()
        self.report = TaxReport()

    def fair_value(self, asset_class: str, quantity: Decimal, at: datetime) -> Decimal:
        """Return the USD fair market value of ``quantity`` units of a class at ``at``."""
        return abs(quantity) * self.oracle.usd(asset_class, at)

    def try_fair_value(self, asset_class: str, quantity: Decimal, at: datetime) -> Decimal | None:
        """Return the fair value, or None when the class has no market price."""
        try:
            return self.fair_value(asset_class, quantity, at)
        except PriceUnavailableError:
            return None

    def take(self, asset: str, quantity: Decimal, at: datetime) -> tuple[LotSlice, ...]:
        """Remove ``quantity`` FIFO and return the slices (shortfall as a no-basis slice).

        Args:
            asset: Asset class.
            quantity: Positive quantity leaving the book.
            at: Time used as acquisition date of any unbacked shortfall.
        """
        if asset == STABLE_CLASS or quantity <= 0:
            return ()
        consumption = self.book.consume(asset, quantity)
        if not consumption.shortfall:
            return consumption.slices
        return (*consumption.slices, LotSlice(consumption.shortfall, Decimal(0), at, True))

    def restore(self, asset: str, slices: Sequence[LotSlice], quantity: Decimal) -> None:
        """Put moved slices back, rescaled to the ``quantity`` that arrived.

        The full basis is kept, so a transfer or bridge fee paid in the asset itself
        is absorbed into the basis of what arrived (no gain or loss is recognized).
        """
        moved = sum((piece.quantity for piece in slices), Decimal(0))
        if asset == STABLE_CLASS or quantity <= 0 or moved <= 0:
            return
        scale = quantity / moved
        self.book.restore(asset, [
            LotSlice(piece.quantity * scale, piece.basis_usd, piece.acquired, piece.estimated)
            for piece in slices
        ])

    def acquire(
        self, asset: str, quantity: Decimal, basis_usd: Decimal, at: datetime,
        estimated: bool = False,
    ) -> None:
        """Open a lot (no-op for cash).

        Args:
            asset: Asset class or position key.
            quantity: Positive quantity.
            basis_usd: USD cost basis.
            at: Acquisition time.
            estimated: True when basis is an FMV estimate rather than documented cost.
        """
        if asset == STABLE_CLASS or quantity <= 0:
            return
        self.book.acquire(asset, quantity, max(basis_usd, Decimal(0)), at, estimated)

    def dispose(self, sale: Sale) -> None:
        """Realize a disposal FIFO, writing one Form 8949 row per consumed lot slice."""
        if sale.asset == STABLE_CLASS or sale.quantity <= 0:
            return
        consumption = self.book.consume(sale.asset, sale.quantity)
        parts = list(consumption.slices)
        if consumption.shortfall:
            parts.append(LotSlice(consumption.shortfall, Decimal(0), sale.at, True))
        self.realize(parts, sale)

    def realize(self, parts: Sequence[LotSlice], sale: Sale) -> None:
        """Write Form 8949 rows for already-removed basis slices.

        Args:
            parts: Slices whose quantities sum to ``sale.quantity``.
            sale: Disposal being realized; proceeds are split by slice quantity.
        """
        for part in parts:
            quantity, basis, acquired, estimated = (
                part.quantity, part.basis_usd, part.acquired, part.estimated
            )
            if quantity <= 0:
                continue
            flags = list(sale.flags)
            if estimated:
                flags.append(FLAG_NO_BASIS if basis == 0 else FLAG_ESTIMATED_BASIS)
            self.report.disposals.append(
                Disposal(
                    description=f"{quantity:{QUANTITY_FORMAT}} {sale.asset}",
                    acquired=acquired,
                    sold=sale.at,
                    proceeds_usd=sale.proceeds_usd * quantity / sale.quantity,
                    basis_usd=basis,
                    term=holding_term(acquired, sale.at),
                    source=sale.source,
                    tx_hash=sale.tx_hash,
                    flags=tuple(dict.fromkeys(flags)),
                    asset=sale.asset,
                    quantity=quantity,
                )
            )

    def remove(self, asset: str, quantity: Decimal) -> Decimal:
        """Remove lots without recognizing gain (own-wallet transfers, gas).

        Returns:
            USD basis that left the book.
        """
        if asset == STABLE_CLASS or quantity <= 0:
            return Decimal(0)
        consumption = self.book.consume(asset, quantity)
        return sum((piece.basis_usd for piece in consumption.slices), Decimal(0))

    def income(self, item: IncomeItem) -> None:
        """Record ordinary income and open a lot at its fair value."""
        self.report.income.append(item)
        self.acquire(item.asset_class, item.quantity, item.value_usd, item.timestamp)

    def review(self, item: ReviewItem) -> None:
        """Record an item that needs human confirmation."""
        self.report.review.append(item)

