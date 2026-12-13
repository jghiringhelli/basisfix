"""Hourly USD fair-market-value oracle backed by Coinbase Exchange public candles."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import requests

from basisfix.registry import PRICE_PRODUCTS, STABLE_CLASS

CANDLES_URL = "https://api.exchange.coinbase.com/products/{product}/candles"
HOUR_SECONDS = 3600
MAX_CANDLES_PER_REQUEST = 300
REQUEST_TIMEOUT_SECONDS = 30
# Hours to search backwards when the exact hour candle is missing (no trades).
MAX_GAP_HOURS = 48


class PriceUnavailableError(LookupError):
    """Raised when no price exists for an asset class at a timestamp."""


class PriceOracle:
    """Returns the USD open price of the hour containing a timestamp."""

    def __init__(self, cache_dir: Path) -> None:
        """Create the oracle.

        Args:
            cache_dir: Directory for cached candles (one JSON file per product-month).
        """
        self._cache_dir = cache_dir
        self._months: dict[tuple[str, str], dict[int, Decimal]] = {}
        cache_dir.mkdir(parents=True, exist_ok=True)

    def usd(self, asset_class: str, timestamp: datetime) -> Decimal:
        """Return the USD price of one unit of ``asset_class`` at ``timestamp``.

        Args:
            asset_class: Asset class key (``ETH``, ``BTC``, ``USD``...).
            timestamp: Timezone-aware UTC time.

        Returns:
            Price as Decimal. Stablecoins are valued at exactly 1.

        Raises:
            PriceUnavailableError: If the class is unknown or no candle is found.
        """
        if asset_class == STABLE_CLASS:
            return Decimal(1)
        product = PRICE_PRODUCTS.get(asset_class)
        if product is None:
            raise PriceUnavailableError(f"no price product for class {asset_class}")
        hour = int(timestamp.timestamp()) // HOUR_SECONDS * HOUR_SECONDS
        for offset in range(MAX_GAP_HOURS):
            candle_hour = hour - offset * HOUR_SECONDS
            prices = self._month(product, candle_hour)
            if candle_hour in prices:
                return prices[candle_hour]
        raise PriceUnavailableError(f"no {product} candle near {timestamp.isoformat()}")

    def _month(self, product: str, hour: int) -> dict[int, Decimal]:
        moment = datetime.fromtimestamp(hour, tz=UTC)
        month_key = moment.strftime("%Y-%m")
        cache_key = (product, month_key)
        if cache_key not in self._months:
            self._months[cache_key] = self._load_month(product, moment)
        return self._months[cache_key]

    def _load_month(self, product: str, moment: datetime) -> dict[int, Decimal]:
        path = self._cache_dir / f"{product}_{moment:%Y-%m}.json"
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = _download_month(product, moment)
            if _month_is_complete(moment):
                path.write_text(json.dumps(raw), encoding="utf-8")
        return {int(hour): Decimal(price) for hour, price in raw.items()}


def _month_is_complete(moment: datetime) -> bool:
    """Only cache months that are fully in the past."""
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (start + timedelta(days=32)).replace(day=1)
    return next_month <= datetime.now(tz=UTC)


def _download_month(product: str, moment: datetime) -> dict[str, str]:
    """Download hourly open prices for the calendar month containing ``moment``."""
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = min((start + timedelta(days=32)).replace(day=1), datetime.now(tz=UTC))
    opens: dict[str, str] = {}
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + timedelta(hours=MAX_CANDLES_PER_REQUEST), end)
        response = requests.get(
            CANDLES_URL.format(product=product),
            params={"granularity": HOUR_SECONDS, "start": cursor.isoformat(),
                    "end": chunk_end.isoformat()},
            headers={"User-Agent": "basisfix/0.1"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        for candle_time, _low, _high, open_price, *_ in response.json():
            opens[str(int(candle_time))] = str(open_price)
        cursor = chunk_end
    return opens
