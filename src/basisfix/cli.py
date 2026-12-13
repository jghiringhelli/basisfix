"""Command line entry point: ``python -m basisfix.cli --wallet 0x...``."""

from __future__ import annotations

import argparse
import csv
import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from basisfix.carryover import LpPolicy
from basisfix.chain_source import DEFAULT_RPC
from basisfix.chains import ARBITRUM, CHAINS
from basisfix.engine import RunConfig, reconstruct
from basisfix.overrides import load_overrides
from basisfix.prices import PriceOracle, PriceUnavailableError
from basisfix.registry import PRICE_PRODUCTS
from basisfix.report import write_csvs, write_summary
from basisfix.summary_sections import load_baseline

DEFAULT_CACHE_DIR = Path("data/tax/cache")
DEFAULT_OUT_DIR = Path("data/tax/out")


def load_basis_overrides(path: Path | None) -> dict[str, Decimal]:
    """Load documented cost basis per inbound transaction.

    Args:
        path: CSV with ``tx_hash,cost_usd`` columns (e.g. built from exchange exports).

    Returns:
        Mapping of lower-cased tx hash to USD cost.
    """
    if path is None:
        return {}
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["tx_hash"].strip().lower(): Decimal(row["cost_usd"])
                for row in csv.DictReader(handle)}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rebuild crypto tax lots from on-chain data.")
    parser.add_argument("--wallet", required=True, help="Main wallet address")
    parser.add_argument("--wallets", nargs="*", default=[], help="Other wallets of the taxpayer")
    parser.add_argument("--chains", nargs="+", choices=sorted(CHAINS), default=[ARBITRUM.name])
    parser.add_argument("--exchange-dir", type=Path,
                        help="Folder with Coinbase/ and Binance/ exports (seeds exchange lots)")
    parser.add_argument("--overrides", type=Path,
                        help="JSON of taxpayer-documented income txs and counterparty notes")
    parser.add_argument("--baseline-dir", type=Path,
                        help="Previous run's output folder (for the delta table)")
    parser.add_argument("--basis-csv", type=Path, help="CSV of tx_hash,cost_usd overrides")
    parser.add_argument("--rpc", default=DEFAULT_RPC, help="Arbitrum JSON-RPC URL")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--to-block", type=int, help="Pin the last block (reproducible runs)")
    parser.add_argument("--lp-policy", type=LpPolicy, choices=list(LpPolicy),
                        default=LpPolicy.DISPOSAL,
                        help="disposal: LP moves taxable at FMV; carryover: basis carries through")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    return parser.parse_args()


def main() -> None:
    """Run the reconstruction and write all outputs."""
    args = _parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    result = reconstruct(
        RunConfig(wallet=args.wallet, cache_dir=args.cache_dir, rpc_url=args.rpc,
                  basis_overrides=load_basis_overrides(args.basis_csv),
                  to_block=args.to_block, lp_policy=args.lp_policy,
                  extra_wallets=tuple(args.wallets), chains=tuple(args.chains),
                  exchange_dir=args.exchange_dir, overrides=load_overrides(args.overrides))
    )
    oracle = PriceOracle(args.cache_dir / "prices")
    now = datetime.now(UTC)
    prices = {}
    for asset in PRICE_PRODUCTS:
        try:
            prices[asset] = oracle.usd(asset, now)
        except PriceUnavailableError:
            logging.warning("no current price for %s; left out of the harvest table", asset)
    write_csvs(result, args.out_dir)
    summary = write_summary(result, args.out_dir, prices, load_baseline(args.baseline_dir))
    print(summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
