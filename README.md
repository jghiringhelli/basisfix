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

## Reconcile Form 1099-DA

```bash
basisfix --wallet 0x... --exchange-dir exports/ --1099da Coinbase=coinbase_1099da.csv
```

The CSV can be the broker's export, or the template
`asset,units,date_sold,proceeds,cost_basis,basis_reported_to_irs`. Each row is matched to a
reconstructed sale (same broker and asset, ±1 day, units within 0.5%). The run writes:

- `form8949_1099da.csv`: per the 2025 Form 8949 instructions.
  - Boxes **H/K** when the broker did not report basis: column (e) holds the traced basis.
  - Boxes **G/J** when it did: column (e) keeps the reported basis, and if that basis is
    wrong, code **B** goes in column (f) and the correction in column (g).
  - Sales whose lots straddle one year are split into short and long lines.
- `unmatched_1099da.csv`: rows only the broker reports, and sales missing from the form.
  Both need review.
- `cpa_note_1099da.md`: totals per box, the method, and counts of adjusted, untraced and
  inferred rows.
- `form8949.csv`: on-chain disposals (boxes I/L). Sales already covered by the 1099-DA lines
  are left out, so nothing is reported twice.

Units without a traceable acquisition get $0 basis and the `NO_BASIS` flag. The tool never
guesses basis upward.

## Roadmap

- [x] 1099-DA CSV ingest, matching, and Form 8949 lines with adjustment codes.
- [ ] PDF 1099-DA ingest.
- [ ] Rows that combine several sales on one line.
- [ ] Config file instead of CLI flags; more exchange parsers.

## Disclaimer

This is software, not tax advice. Review the output with a qualified tax professional
before you file.
