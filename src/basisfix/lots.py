"""FIFO cost-basis lot book (pure, Decimal-only)."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from basisfix.models import Term

# IRS: long-term if held more than one year.
LONG_TERM_DAYS = 365
# Quantities below this are treated as rounding dust when consuming lots.
DUST = Decimal("1e-12")


@dataclass
class Lot:
    """Open acquisition lot."""

    quantity: Decimal
    basis_usd: Decimal
    acquired: datetime
    estimated: bool = False


@dataclass(frozen=True)
class LotSlice:
    """Portion of a lot consumed by a disposal or transfer."""

    quantity: Decimal
    basis_usd: Decimal
    acquired: datetime
    estimated: bool


@dataclass(frozen=True)
class Consumption:
    """Result of removing quantity from the book."""

    slices: tuple[LotSlice, ...]
    shortfall: Decimal


class LotBook:
    """FIFO lots keyed by asset (asset class or position id)."""

    def __init__(self) -> None:
        """Create an empty book."""
        self._lots: dict[str, deque[Lot]] = defaultdict(deque)

    def acquire(
        self, asset: str, quantity: Decimal, basis_usd: Decimal, acquired: datetime,
        estimated: bool = False,
    ) -> None:
        """Add a lot.

        Args:
            asset: Asset key.
            quantity: Positive quantity.
            basis_usd: Total USD cost basis of the lot.
            acquired: Acquisition time.
            estimated: True when basis is FMV-estimated rather than documented.

        Raises:
            ValueError: If quantity is not positive or basis is negative.
        """
        if quantity <= 0:
            raise ValueError(f"lot quantity must be positive, got {quantity} for {asset}")
        if basis_usd < 0:
            raise ValueError(f"lot basis must be non-negative, got {basis_usd} for {asset}")
        self._lots[asset].append(Lot(quantity, basis_usd, acquired, estimated))

    def restore(self, asset: str, slices: tuple[LotSlice, ...] | list[LotSlice]) -> None:
        """Re-insert previously consumed slices in acquisition-date order.

        Used when lots move between own wallets, chains or exchanges: the slices keep
        their basis and acquisition date, so FIFO order follows the original dates.

        Args:
            asset: Asset key.
            slices: Slices to insert (non-positive quantities are ignored).
        """
        lots = self._lots[asset]
        for piece in slices:
            if piece.quantity <= 0:
                continue
            position = len(lots)
            while position > 0 and lots[position - 1].acquired > piece.acquired:
                position -= 1
            lots.insert(position, Lot(piece.quantity, max(piece.basis_usd, Decimal(0)),
                                      piece.acquired, piece.estimated))

    def consume(self, asset: str, quantity: Decimal) -> Consumption:
        """Remove ``quantity`` FIFO and return the consumed slices.

        Args:
            asset: Asset key.
            quantity: Positive quantity to remove.

        Returns:
            Slices consumed plus any shortfall (quantity with no lot to back it).
        """
        if quantity <= 0:
            raise ValueError(f"consume quantity must be positive, got {quantity}")
        lots = self._lots[asset]
        remaining = quantity
        slices: list[LotSlice] = []
        while remaining > DUST and lots:
            lot = lots[0]
            take = min(remaining, lot.quantity)
            basis = lot.basis_usd * take / lot.quantity
            slices.append(LotSlice(take, basis, lot.acquired, lot.estimated))
            lot.quantity -= take
            lot.basis_usd -= basis
            remaining -= take
            if lot.quantity <= DUST:
                lots.popleft()
        shortfall = remaining if remaining > DUST else Decimal(0)
        return Consumption(tuple(slices), shortfall)

    def consume_same_day_first(self, asset: str, quantity: Decimal, day: date) -> Consumption:
        """Consume lots acquired on ``day`` first (specific identification), then FIFO.

        Exchanges that buy and send the same day identify the bought units as the ones sent.
        """
        lots = self._lots[asset]
        self._lots[asset] = deque(sorted(lots, key=lambda lot: lot.acquired.date() != day))
        try:
            return self.consume(asset, quantity)
        finally:
            self._lots[asset] = deque(sorted(self._lots[asset], key=lambda lot: lot.acquired))

    def balance(self, asset: str) -> Decimal:
        """Return open quantity for an asset."""
        return sum((lot.quantity for lot in self._lots[asset]), Decimal(0))

    def total_basis(self, asset: str) -> Decimal:
        """Return open USD basis for an asset."""
        return sum((lot.basis_usd for lot in self._lots[asset]), Decimal(0))

    def assets(self) -> list[str]:
        """Return asset keys with open quantity."""
        return [asset for asset, lots in self._lots.items() if lots]


def holding_term(acquired: datetime, sold: datetime) -> Term:
    """Return the IRS holding-period term for a lot sold at ``sold``."""
    return Term.LONG if (sold - acquired).days > LONG_TERM_DAYS else Term.SHORT
