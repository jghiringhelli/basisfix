"""Match Form 1099-DA rows to the reconstructed exchange disposals.

The engine splits one exchange sale into one :class:`Disposal` per consumed lot slice, all
sharing the sale's reference. Slices are grouped back into sales, then each broker row is
paired one-to-one with the closest unused sale of the same broker and asset.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from basisfix.form1099da import BrokerSale
from basisfix.models import Disposal, EventKind
from basisfix.registry import STABLE_CLASS

# Broker forms use local dates; exports use UTC timestamps.
DATE_TOLERANCE_DAYS = 1
# Relative unit difference tolerated (broker rounding of box 1c).
UNITS_TOLERANCE = Decimal("0.005")


@dataclass(frozen=True)
class ExchangeSale:
    """Reconstructed exchange sale: every lot slice of one disposal."""

    broker: str
    asset: str
    sold: date
    slices: tuple[Disposal, ...]

    @property
    def units(self) -> Decimal:
        """Units sold across all slices."""
        return sum((s.quantity for s in self.slices), Decimal(0))


@dataclass(frozen=True)
class BasisMatch:
    """A 1099-DA row with its traced slices (empty for stablecoins valued at par)."""

    broker_sale: BrokerSale
    slices: tuple[Disposal, ...]


@dataclass(frozen=True)
class DaReconciliation:
    """Outcome of matching: paired rows plus what only one side knows about."""

    matches: tuple[BasisMatch, ...]
    unmatched_broker: tuple[BrokerSale, ...]
    unmatched_engine: tuple[ExchangeSale, ...]

    @property
    def matched_slices(self) -> frozenset[Disposal]:
        """Engine disposals now reported through the 1099-DA lines."""
        return frozenset(s for match in self.matches for s in match.slices)


def exchange_sales(disposals: list[Disposal], brokers: set[str]) -> list[ExchangeSale]:
    """Group exchange disposal slices of the given brokers into sales.

    Args:
        disposals: All reconstructed disposals.
        brokers: Lower-cased broker names to keep.

    Returns:
        Sales sorted by date.
    """
    groups: dict[tuple, list[Disposal]] = defaultdict(list)
    for item in disposals:
        if item.source is not EventKind.EXCHANGE_DISPOSAL or not item.flags:
            continue
        broker = item.flags[0]
        if broker.lower() in brokers:
            groups[(broker, item.asset, item.sold, item.tx_hash)].append(item)
    sales = [ExchangeSale(broker, asset, sold.date(), tuple(slices))
             for (broker, asset, sold, _), slices in groups.items()]
    return sorted(sales, key=lambda sale: (sale.sold, sale.broker, sale.asset))


def _unit_gap(row: BrokerSale, sale: ExchangeSale) -> Decimal:
    return abs(sale.units - row.units) / row.units


def _candidate(row: BrokerSale, sale: ExchangeSale) -> bool:
    return (sale.broker.lower() == row.broker.lower() and sale.asset == row.asset
            and abs((sale.sold - row.sold).days) <= DATE_TOLERANCE_DAYS
            and _unit_gap(row, sale) <= UNITS_TOLERANCE)


def reconcile_1099da(rows: list[BrokerSale], disposals: list[Disposal]) -> DaReconciliation:
    """Pair every 1099-DA row with a reconstructed sale.

    Args:
        rows: Broker rows from :func:`basisfix.form1099da.read_1099da`.
        disposals: All reconstructed disposals of the run.

    Returns:
        Matches and the leftovers of both sides (leftovers need human review).
    """
    pool = exchange_sales(disposals, {row.broker.lower() for row in rows})
    used: set[int] = set()
    matches, orphans = [], []
    for row in sorted(rows, key=lambda r: (r.sold, r.line)):
        if row.asset == STABLE_CLASS:
            matches.append(BasisMatch(row, ()))
            continue
        options = [(i, sale) for i, sale in enumerate(pool)
                   if i not in used and _candidate(row, sale)]
        if not options:
            orphans.append(row)
            continue
        index, sale = min(options, key=lambda item: (_unit_gap(row, item[1]),
                                                       abs((item[1].sold - row.sold).days)))
        used.add(index)
        matches.append(BasisMatch(row, sale.slices))
    leftover = tuple(sale for i, sale in enumerate(pool) if i not in used)
    return DaReconciliation(tuple(matches), tuple(orphans), leftover)
