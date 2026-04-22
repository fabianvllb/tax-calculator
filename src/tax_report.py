#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pandas>=2.0.0",
# ]
# ///
"""
Global Tax Report Aggregator
Collects results from all platform processors and prints a unified tax summary.

Usage:
    uv run src/tax_report.py [YEAR]

Adding a new platform:
    1. Create src/<platform>_tax.py with a run() function returning the standard dict.
    2. Import it here and add it to PLATFORMS.
"""

import sys
import os

# Make sure sibling modules are importable when run via uv
sys.path.insert(0, os.path.dirname(__file__))

import coinbase_tax
import etoro_tax

DEFAULT_REPORT_YEAR = 2025

# Each entry: (label, callable) where callable(year) -> result dict
PLATFORMS = [
    ("Coinbase", lambda year: coinbase_tax.run(report_year=year)),
    ("eToro",    lambda year: etoro_tax.run(report_year=year)),
]


def main():
    report_year = DEFAULT_REPORT_YEAR
    for arg in sys.argv[1:]:
        if arg.isdigit() and len(arg) == 4:
            report_year = int(arg)

    print(f"\n{'#' * 60}")
    print(f"  GLOBAL TAX REPORT — {report_year}")
    print(f"{'#' * 60}")

    results: list[dict] = []
    for label, runner in PLATFORMS:
        print(f"\n[{label}] Processing...")
        try:
            result = runner(report_year)
            results.append(result)
        except Exception as e:
            print(f"  [error] Could not process {label}: {e}")

    # ── Per-platform summary ──────────────────────────────────────
    print(f"\n{'=' * 60}")
    print("PER-PLATFORM BREAKDOWN")
    print(f"{'=' * 60}")
    print(f"{'Platform':<12} {'Capital G/L':>14} {'Short-term':>12} {'Long-term':>12} {'Income':>10}")
    print("-" * 62)
    for r in results:
        income = r.get("staking_income", 0.0) or 0.0
        print(
            f"{r['platform']:<12} "
            f"€{r['capital_gain']:>13.2f} "
            f"€{r['capital_gain_short_term']:>11.2f} "
            f"€{r['capital_gain_long_term']:>11.2f} "
            f"€{income:>9.6f}"
        )

    # Show eToro breakdown by asset type if available
    for r in results:
        if "breakdown_by_type" in r and r["breakdown_by_type"]:
            print(f"\n  {r['platform']} breakdown by asset type:")
            for asset_type, gain in sorted(r["breakdown_by_type"].items()):
                print(f"    {asset_type:<10} €{gain:+.2f}")
        if r.get("spread_fees_eur"):
            spread_usd = r.get("spread_fees_usd", "?")
            print(f"  {r['platform']} spread fees deducted: €{r['spread_fees_eur']:.2f}  ({spread_usd} USD)")
        if r.get("overnight_fees"):
            print(f"  {r['platform']} overnight fees paid: €{r['overnight_fees']:.2f}")

    # ── Global totals ─────────────────────────────────────────────
    total_gain = sum(r["capital_gain"] for r in results)
    total_short = sum(r["capital_gain_short_term"] for r in results)
    total_long = sum(r["capital_gain_long_term"] for r in results)
    total_income = sum((r.get("staking_income") or 0.0) for r in results)

    print(f"\n{'=' * 60}")
    print(f"GLOBAL TOTALS — {report_year}")
    print(f"{'=' * 60}")
    print(f"  Total capital gain/loss:     €{total_gain:>10.2f}")
    print(f"    Short-term (≤1 year):      €{total_short:>10.2f}")
    print(f"    Long-term  (>1 year):      €{total_long:>10.2f}")
    print(f"  Total staking/rewards income:€{total_income:>10.6f}")
    print(f"{'=' * 60}\n")


if __name__ == "__main__":
    main()
