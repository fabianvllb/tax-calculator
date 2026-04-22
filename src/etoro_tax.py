#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
eToro Tax Calculator
Processes eToro "Closed Positions" CSV exports and calculates profit/loss
per asset type (Stocks, ETF, Crypto) for tax reporting purposes.

eToro already computes Profit(EUR) per closed position, so no FIFO engine
is needed — this script reads and aggregates those figures.

Overnight Fees and Dividends are tracked separately as they may be deductible
or reportable as income depending on your jurisdiction.

Usage:
    uv run src/etoro_tax.py [path/to/closed_positions.csv] [YEAR]
"""

import csv
import sys
from dataclasses import dataclass
from datetime import datetime

DEFAULT_CSV = (
    "data/2025/etoro-account-statement-1-1-2025-12-31-2025.xlsx - Closed Positions.csv"
)
DEFAULT_REPORT_YEAR = 2025


def parse_number(value: str) -> float:
    """
    Parse eToro number strings to float.
    Handles:
      ' 1.23 '     →  1.23
      '(1.23)'     → -1.23   (parentheses = negative)
      '-'           →  0.0   (no value)
    """
    v = value.strip()
    if not v or v == "-":
        return 0.0
    negative = v.startswith("(") and v.endswith(")")
    v = v.strip("()").replace(",", "").strip()
    try:
        result = float(v)
        return -result if negative else result
    except ValueError:
        return 0.0


def parse_date(value: str) -> datetime:
    """Parse eToro date format: 'DD/MM/YYYY HH:MM:SS'."""
    return datetime.strptime(value.strip(), "%d/%m/%Y %H:%M:%S")


@dataclass
class ClosedPosition:
    position_id: str
    action: str           # instrument name, e.g. "Apple (AAPL)"
    asset_type: str       # Stocks | ETF | Crypto
    open_date: datetime
    close_date: datetime
    amount_usd: float     # capital invested (USD)
    profit_eur: float     # gross realised P&L in EUR (spread NOT yet deducted)
    spread_fees_usd: float  # explicit spread fee charged by eToro (USD)
    spread_fees_eur: float  # spread fee converted to EUR via implied FX rate
    net_profit_eur: float   # profit_eur - spread_fees_eur (use this for tax)
    overnight_fees: float # overnight/dividend fees (EUR equivalent)
    is_long: bool


def compute_avg_eur_usd_rate(rows: list[dict]) -> float:
    """
    Derive a weighted average EUR/USD rate from positions that have large enough
    P&L figures to give a reliable rate (|Profit(USD)| > 0.5).
    Used as fallback for breakeven positions where P(USD) ≈ 0.
    """
    total_weight = 0.0
    weighted_sum = 0.0
    for row in rows:
        p_usd = parse_number(row.get("Profit(USD)", "0"))
        p_eur = parse_number(row.get("Profit(EUR)", "0"))
        if abs(p_usd) > 0.5:
            fx = p_eur / p_usd
            weight = abs(p_usd)
            weighted_sum += fx * weight
            total_weight += weight
    return weighted_sum / total_weight if total_weight > 0 else 0.85


def load_positions(csv_path: str) -> list[ClosedPosition]:
    """Load and parse the eToro Closed Positions CSV."""
    positions: list[ClosedPosition] = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    # Compute a reliable average EUR/USD rate for the fallback
    avg_fx = compute_avg_eur_usd_rate(rows)

    for row in rows:
            try:
                profit_usd = parse_number(row["Profit(USD)"])
                profit_eur = parse_number(row["Profit(EUR)"])
                spread_fees_usd = parse_number(row["Spread Fees (USD)"])

                # Per-position implied EUR/USD rate; falls back to weighted average
                # for breakeven positions where rounded P(USD) can't give a reliable rate.
                if abs(profit_usd) > 1e-9:
                    implied_fx = profit_eur / profit_usd
                else:
                    implied_fx = avg_fx
                spread_fees_eur = spread_fees_usd * implied_fx

                pos = ClosedPosition(
                    position_id=row["Position ID"].strip(),
                    action=row["Action"].strip(),
                    asset_type=row["Type"].strip(),
                    open_date=parse_date(row["Open Date"]),
                    close_date=parse_date(row["Close Date"]),
                    amount_usd=parse_number(row["Amount"]),
                    profit_eur=profit_eur,
                    spread_fees_usd=spread_fees_usd,
                    spread_fees_eur=round(spread_fees_eur, 6),
                    net_profit_eur=round(profit_eur - spread_fees_eur, 6),
                    overnight_fees=parse_number(row["Overnight Fees and Dividends"]),
                    is_long=row["Long / Short"].strip().lower() == "long",
                )
                positions.append(pos)
            except (KeyError, ValueError) as e:
                print(f"  [skip] Could not parse row: {row.get('Position ID', '?')} — {e}")

    positions.sort(key=lambda p: p.close_date)
    return positions


def print_report(positions: list[ClosedPosition], tax_year: int | None = None):
    """Print a structured tax summary to stdout."""
    header = "ETORO TAX REPORT"
    if tax_year:
        header += f" — {tax_year}"
    print(f"\n{'=' * 60}")
    print(header)
    print(f"{'=' * 60}\n")

    year_positions = (
        [p for p in positions if p.close_date.year == tax_year]
        if tax_year
        else positions
    )

    if not year_positions:
        print(f"  No closed positions found for {tax_year}.\n")
        return

    # Group by asset type
    type_groups: dict[str, list[ClosedPosition]] = {}
    for p in year_positions:
        type_groups.setdefault(p.asset_type or "Unknown", []).append(p)

    total_gain = 0.0
    total_fees = 0.0
    total_spread = 0.0

    for asset_type, group in sorted(type_groups.items()):
        group_gain = sum(p.net_profit_eur for p in group)
        group_fees = sum(p.overnight_fees for p in group)
        group_spread = sum(p.spread_fees_eur for p in group)
        total_gain += group_gain
        total_fees += group_fees
        total_spread += group_spread

        print(f"{'─' * 60}")
        print(f"{asset_type.upper()} ({len(group)} closed positions)")
        print("-" * 60)
        col = f"{'Close Date':<12} {'Instrument':<35} {'Gross P&L':>10} {'Spread':>8} {'Net P&L':>9}"
        print(col)
        print("-" * len(col))
        for p in group:
            print(
                f"{p.close_date.strftime('%Y-%m-%d'):<12} "
                f"{p.action:<35} "
                f"€{p.profit_eur:>9.2f} "
                f"€{p.spread_fees_eur:>7.2f} "
                f"€{p.net_profit_eur:>8.2f}"
            )
        print(f"\n  Subtotal {asset_type}: gross €{sum(p.profit_eur for p in group):+.2f}  spread €{group_spread:.2f}  net €{group_gain:+.2f}  overnight fees €{group_fees:.2f}\n")

    print(f"{'=' * 60}")
    print("SUMMARY FOR TAX FILING")
    print(f"{'=' * 60}")
    total_spread_usd = sum(p.spread_fees_usd for p in year_positions)
    print(f"  Gross capital gain/loss:     €{sum(p.profit_eur for p in year_positions):>10.2f}")
    print(f"  Total spread fees:           €{total_spread:>10.2f}  ({total_spread_usd:.2f} USD)")
    print(f"  Net capital gain/loss:       €{total_gain:>10.2f}")
    print(f"  Total overnight fees paid:   €{total_fees:>10.2f}")
    print(f"{'=' * 60}\n")


def build_result(positions: list[ClosedPosition], tax_year: int) -> dict:
    """Return a platform-agnostic result dict for use by the aggregator."""
    year_pos = [p for p in positions if p.close_date.year == tax_year]
    by_type: dict[str, float] = {}
    for p in year_pos:
        by_type[p.asset_type] = by_type.get(p.asset_type, 0.0) + p.net_profit_eur
    return {
        "platform": "eToro",
        "tax_year": tax_year,
        "capital_gain": round(sum(p.net_profit_eur for p in year_pos), 2),
        "capital_gain_short_term": round(
            sum(p.net_profit_eur for p in year_pos if (p.close_date - p.open_date).days <= 365), 2
        ),
        "capital_gain_long_term": round(
            sum(p.net_profit_eur for p in year_pos if (p.close_date - p.open_date).days > 365), 2
        ),
        "total_proceeds": None,   # not available in eToro closed-positions format
        "total_cost_basis": None,
        "staking_income": 0.0,
        "num_sales": len(year_pos),
        "breakdown_by_type": {k: round(v, 2) for k, v in by_type.items()},
        "overnight_fees": round(sum(p.overnight_fees for p in year_pos), 2),
        "spread_fees_usd": round(sum(p.spread_fees_usd for p in year_pos), 2),
        "spread_fees_eur": round(sum(p.spread_fees_eur for p in year_pos), 2),
    }


def run(csv_path: str | None = None, report_year: int = DEFAULT_REPORT_YEAR) -> dict:
    """
    Library entry point for use by tax_report.py.
    Loads, processes, and returns results without printing.
    """
    path = csv_path if csv_path is not None else DEFAULT_CSV
    positions = load_positions(path)
    return build_result(positions, report_year)


def main():
    args = sys.argv[1:]
    report_year = DEFAULT_REPORT_YEAR
    csv_path = DEFAULT_CSV

    for arg in args:
        if arg.isdigit() and len(arg) == 4:
            report_year = int(arg)
        else:
            csv_path = arg

    print(f"Loading: {csv_path}")
    positions = load_positions(csv_path)
    years = sorted(set(p.close_date.year for p in positions))
    print(f"Found {len(positions)} closed positions across {years}\n")

    print_report(positions, tax_year=report_year)


if __name__ == "__main__":
    main()
