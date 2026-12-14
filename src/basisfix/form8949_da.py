"""Turn matched 1099-DA rows into Form 8949 lines (2025 instructions, digital-asset boxes).

* Basis not reported to the IRS -> box H (short) / K (long): column (e) is the traced basis,
  column (g) is zero.
* Basis reported to the IRS -> box G (short) / J (long): column (e) keeps the reported basis;
  when it is wrong, column (f) gets code ``B`` and column (g) the adjustment
  ``reported - correct`` (Form 8949 "Worksheet for Basis Adjustments in Column (g)").

A sale whose lots straddle the one-year mark is split into a short and a long line; the
broker's proceeds and reported basis are allocated by the traced proceeds of each part.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from basisfix.form1099da import BrokerSale
from basisfix.models import Disposal, Term
from basisfix.reconcile_1099da import BasisMatch

CENT = Decimal("0.01")
CODE_INCORRECT_BASIS = "B"
BOX_NOT_REPORTED = {Term.SHORT: "H", Term.LONG: "K"}
BOX_REPORTED = {Term.SHORT: "G", Term.LONG: "J"}
VARIOUS = "VARIOUS"
DATE_FORMAT = "%m/%d/%Y"
FLAG_STABLECOIN_AT_PAR = "STABLECOIN_AT_PAR"
FLAG_REPORTED_ASSUMED = "BASIS_REPORTED_ASSUMED"


@dataclass(frozen=True)
class Form8949Line:
    """One Form 8949 row; money columns are rounded to cents."""

    box: str
    description: str
    acquired: str
    sold: str
    proceeds: Decimal
    basis: Decimal
    code: str
    adjustment: Decimal
    traced_basis: Decimal
    broker: str
    source_line: int
    flags: tuple[str, ...]

    @property
    def gain(self) -> Decimal:
        """Column (h): proceeds - basis + adjustment."""
        return self.proceeds - self.basis + self.adjustment


def _cents(value: Decimal) -> Decimal:
    return value.quantize(CENT)


def _shares(parts: list[list[Disposal]]) -> list[Decimal]:
    weights = [sum((s.proceeds_usd for s in part), Decimal(0)) for part in parts]
    if sum(weights) <= 0:
        weights = [sum((s.quantity for s in part), Decimal(0)) for part in parts]
    total = sum(weights)
    return [weight / total for weight in weights]


def _line(row: BrokerSale, term: Term, part: list[Disposal], amounts: tuple[Decimal, Decimal]
          ) -> Form8949Line:
    proceeds, reported = amounts
    traced = _cents(sum((s.basis_usd for s in part), Decimal(0)))
    acquired = {s.acquired.date() for s in part}
    flags = [flag for s in part for flag in s.flags[1:]]
    if row.basis_flag_assumed:
        flags.append(FLAG_REPORTED_ASSUMED)
    units = sum((s.quantity for s in part), Decimal(0))
    common = dict(description=f"{units.normalize():f} {row.asset}",
                  acquired=next(iter(acquired)).strftime(DATE_FORMAT) if len(acquired) == 1
                  else VARIOUS, sold=row.sold.strftime(DATE_FORMAT), proceeds=proceeds,
                  traced_basis=traced, broker=row.broker, source_line=row.line,
                  flags=tuple(dict.fromkeys(flags)))
    if not row.basis_reported_to_irs:
        return Form8949Line(box=BOX_NOT_REPORTED[term], basis=traced, code="",
                            adjustment=Decimal(0), **common)
    adjustment = reported - traced
    return Form8949Line(box=BOX_REPORTED[term], basis=reported,
                        code=CODE_INCORRECT_BASIS if adjustment else "",
                        adjustment=adjustment, **common)


def _stablecoin_line(row: BrokerSale) -> Form8949Line:
    proceeds = _cents(row.proceeds_usd)
    reported = _cents(row.reported_basis_usd) if row.reported_basis_usd is not None else None
    box = BOX_REPORTED if row.basis_reported_to_irs else BOX_NOT_REPORTED
    basis = reported if row.basis_reported_to_irs and reported is not None else proceeds
    adjustment = basis - proceeds if row.basis_reported_to_irs else Decimal(0)
    return Form8949Line(box[Term.SHORT], f"{row.units.normalize():f} {row.asset}", VARIOUS,
                        row.sold.strftime(DATE_FORMAT), proceeds, basis,
                        CODE_INCORRECT_BASIS if adjustment else "", adjustment, proceeds,
                        row.broker, row.line, (FLAG_STABLECOIN_AT_PAR,))


def lines_for(match: BasisMatch) -> list[Form8949Line]:
    """Form 8949 lines of one matched 1099-DA row (one per holding term)."""
    row = match.broker_sale
    if not match.slices:
        return [_stablecoin_line(row)]
    by_term = {term: [s for s in match.slices if s.term is term] for term in Term}
    terms = [term for term in Term if by_term[term]]
    parts = [by_term[term] for term in terms]
    reported_total = _cents(row.reported_basis_usd or Decimal(0))
    proceeds_total = _cents(row.proceeds_usd)
    lines, proceeds_left, reported_left = [], proceeds_total, reported_total
    for index, (term, share) in enumerate(zip(terms, _shares(parts), strict=True)):
        last = index == len(terms) - 1
        proceeds = proceeds_left if last else _cents(proceeds_total * share)
        reported = reported_left if last else _cents(reported_total * share)
        proceeds_left, reported_left = proceeds_left - proceeds, reported_left - reported
        lines.append(_line(row, term, parts[index], (proceeds, reported)))
    return lines
