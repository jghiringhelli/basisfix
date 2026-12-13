"""Taxpayer-supplied facts that chain data cannot show (loaded from a JSON file).

Example ``data/tax/overrides.json`` (kept out of version control)::

    {
      "income": {"0xtxhash": "payment for services from a friend"},
      "counterparty_notes": {"0xaddress": "own funds returned from exchange"}
    }
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Overrides:
    """Documented classifications.

    Attributes:
        income_notes: Tx hash -> note; inbound flows of the tx are ordinary income.
        counterparty_notes: Address -> note appended to review items touching it.
    """

    income_notes: dict[str, str] = field(default_factory=dict)
    counterparty_notes: dict[str, str] = field(default_factory=dict)


def load_overrides(path: Path | None) -> Overrides:
    """Load overrides from JSON (missing path = none); keys are lower-cased."""
    if path is None or not path.exists():
        return Overrides()
    raw = json.loads(path.read_text(encoding="utf-8"))
    return Overrides(
        income_notes={k.lower(): v for k, v in raw.get("income", {}).items()},
        counterparty_notes={k.lower(): v for k, v in raw.get("counterparty_notes", {}).items()},
    )
