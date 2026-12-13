# basisfix

Rebuild crypto cost basis from on-chain history and exchange exports, and reconcile it
against Form 1099-DA.

**Problem:** from tax year 2025, brokers file Form 1099-DA. For coins that were transferred
in, or bought before 2026 ("noncovered"), the form shows gross proceeds with **no or $0 cost
basis**. If you don't correct it, the IRS match treats the whole proceeds as gain.

**What basisfix does:**

1. Reads wallet history (Arbitrum, Ethereum, Base, Polygon) through Etherscan-compatible
   explorers or an RPC rebuild.
2. Seeds lots from Coinbase and Binance.US exports.
3. Tracks basis across transfers, bridges, swaps, AAVE (including liquidations) and
   Uniswap V3 LP.
4. Applies quality gates: per-wallet and global balance reconciliation against the chain.
5. Writes Form 8949-ready CSVs and a summary.

## Usage

```bash
pip install -e ".[dev]"
basisfix --wallet 0x... --wallets 0x... --chains arbitrum ethereum base \
         --exchange-dir exports/ --out-dir out/
pytest
```

All data stays local. Caches go in `data/` and outputs in `out/`; both are git-ignored.

## Roadmap

- [ ] 1099-DA ingest (CSV from the broker, PDF fallback).
- [ ] Match each zero- or missing-basis disposal to its traced acquisition.
- [ ] Form 8949 output in boxes G–L, with adjustment codes and a CPA explanation note.
- [ ] Config file instead of CLI flags; more exchange parsers.

## Disclaimer

This is software, not tax advice. Review the output with a qualified tax professional
before you file.
