#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pandas>=2.0.0",
# ]
# ///
"""
Coinbase Tax Calculator
Processes Coinbase transaction CSV exports and calculates capital gains/losses
and income for tax reporting purposes. Uses FIFO cost basis method.

Usage:
    uv run src/coinbase_tax.py [path/to/coinbase_transactions.csv]
"""

import sys
import csv
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime

DEFAULT_CSVS = [
    "data/2025/coinbase_transactions_2021.csv",
    "data/2025/coinbase_transactions_2022.csv",
    "data/2025/coinbase_transactions_2023.csv",
    "data/2025/coinbase_transactions_2024.csv",
    "data/2025/coinbase_transactions_2025.csv",
]
DEFAULT_REPORT_YEAR = 2025

# Transaction types that constitute a taxable disposal
DISPOSAL_TYPES = {"Advanced Trade Sell", "Sell"}
# Transaction types that constitute acquiring crypto
ACQUISITION_TYPES = {"Advanced Trade Buy", "Buy"}
# Transaction types that are income (taxable at FMV when received)
INCOME_TYPES = {"Staking Income", "Rewards Income", "Coinbase Earn", "Learning Reward", "Reward Income"}
# Paired lot-transfer events: cost basis carries over, no taxable event
# Negative leg = remove from source asset, positive leg = add to destination asset
MIGRATION_TYPES = {"Retail Eth2 Deprecation", "Retail Staking Transfer", "Retail Unstaking Transfer"}
# Transfers to/from external wallets — treated as non-taxable (own-wallet assumption)
TRANSFER_TYPES = {"Receive", "Send"}
# Legacy Coinbase Pro / Vault movements (pre-2023 account types)
# Pro Deposit: negative = asset leaving consumer account to Pro (remove inventory)
# Pro Withdrawal: positive = asset returning from Pro to consumer account (add inventory)
# Vault Withdrawal: positive = asset leaving vault to main account (add inventory)
LEGACY_TRANSFER_TYPES = {"Pro Deposit", "Pro Withdrawal", "Vault Withdrawal"}
# Internal paired transfers (same asset, +/- at same timestamp) — net zero, skip
INTERNAL_TRANSFER_TYPES = {"Transfer"}
# Fiat-only events — no crypto inventory impact
FIAT_TYPES = {"Deposit", "Exchange Deposit"}


def parse_eur(value: str) -> float:
    """Strip the € symbol and parse to float. Returns 0.0 on empty/invalid."""
    if not value or not isinstance(value, str):
        return 0.0
    cleaned = value.replace("€", "").replace(",", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


@dataclass
class Lot:
    """A single acquisition lot tracked in the FIFO inventory."""
    date: datetime
    quantity: float
    cost_per_unit: float  # EUR per unit, fees included


@dataclass
class TaxableSale:
    date: datetime
    asset: str
    quantity: float
    proceeds: float        # EUR received (net of fees)
    cost_basis: float      # EUR paid for the disposed quantity (FIFO)
    gain_loss: float       # proceeds - cost_basis
    holding_days: int      # weighted average holding period


@dataclass
class IncomeEvent:
    date: datetime
    asset: str
    quantity: float
    fmv_eur: float         # fair market value in EUR at time of receipt


def load_transactions(csv_path: str) -> list[dict]:
    """
    Load the Coinbase CSV, which has 2 metadata rows before the real header.

    Row 0: "Transactions"
    Row 1: user info
    Row 2: column headers  ← actual header
    Row 3+: data
    """
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        rows = list(reader)

    # Find the header row (contains "Transaction Type")
    header_idx = None
    for i, row in enumerate(rows):
        if "Transaction Type" in row:
            header_idx = i
            break

    if header_idx is None:
        raise ValueError(f"Could not find 'Transaction Type' column in {csv_path}")

    headers = rows[header_idx]
    transactions = []
    for row in rows[header_idx + 1:]:
        if not row or not any(row):
            continue
        record = dict(zip(headers, row))
        # Only include rows that have a recognisable transaction type
        if record.get("Transaction Type", "").strip():
            transactions.append(record)

    return transactions


def load_multiple(csv_paths: list[str]) -> list[dict]:
    """Load and merge transactions from multiple CSV files."""
    all_raw: list[dict] = []
    for path in csv_paths:
        print(f"  Loading: {path}")
        all_raw.extend(load_transactions(path))
    return all_raw


def parse_transactions(raw: list[dict]) -> list[dict]:
    """Normalise numeric fields in each transaction record."""
    parsed = []
    for r in raw:
        try:
            tx = {
                "id": r.get("ID", "").strip(),
                "date": datetime.strptime(
                    r["Timestamp"].strip(), "%Y-%m-%d %H:%M:%S UTC"
                ),
                "type": r["Transaction Type"].strip(),
                "asset": r["Asset"].strip(),
                "quantity": float(r["Quantity Transacted"].strip()),
                "price_eur": parse_eur(r.get("Price at Transaction", "")),
                "subtotal": parse_eur(r.get("Subtotal", "")),
                "total": parse_eur(r.get("Total (inclusive of fees and/or spread)", "")),
                "fees": parse_eur(r.get("Fees and/or Spread", "")),
                "notes": r.get("Notes", "").strip(),
            }
            parsed.append(tx)
        except (KeyError, ValueError) as e:
            print(f"  [skip] Could not parse row: {r} — {e}")

    # Sort chronologically so FIFO works correctly
    parsed.sort(key=lambda x: x["date"])
    return parsed


class FifoInventory:
    """Per-asset FIFO inventory for cost basis tracking."""

    def __init__(self):
        self._lots: dict[str, deque[Lot]] = defaultdict(deque)

    def add(self, asset: str, quantity: float, total_cost_eur: float, date: datetime):
        """Record an acquisition lot."""
        if quantity <= 0:
            return
        cost_per_unit = total_cost_eur / quantity if quantity else 0.0
        self._lots[asset].append(Lot(date=date, quantity=quantity, cost_per_unit=cost_per_unit))

    def remove(self, asset: str, quantity: float, sale_date: datetime) -> tuple[float, int]:
        """
        Consume `quantity` units from FIFO lots.
        Returns (total_cost_basis, weighted_avg_holding_days).
        """
        lots = self._lots[asset]
        remaining = abs(quantity)
        total_cost = 0.0
        weighted_days = 0.0

        while remaining > 1e-12 and lots:
            lot = lots[0]
            if lot.quantity <= remaining + 1e-12:
                # Consume the whole lot
                used = lot.quantity
                total_cost += used * lot.cost_per_unit
                weighted_days += used * (sale_date - lot.date).days
                remaining -= used
                lots.popleft()
            else:
                # Partially consume the lot
                used = remaining
                total_cost += used * lot.cost_per_unit
                weighted_days += used * (sale_date - lot.date).days
                lot.quantity -= used
                remaining = 0.0

        if remaining > 1e-8:
            print(
                f"  [warn] Sold {remaining:.8f} {asset} with no matching purchase "
                f"(missing cost basis). Zero cost basis assumed."
            )

        sold_qty = abs(quantity)
        avg_days = int(weighted_days / sold_qty) if sold_qty > 0 else 0
        return total_cost, avg_days

    def transfer(self, from_asset: str, to_asset: str, quantity: float):
        """Move lots from one asset to another (e.g. ETH2 → ETH migration)."""
        from_lots = self._lots[from_asset]
        to_lots = self._lots[to_asset]
        remaining = abs(quantity)

        while remaining > 1e-12 and from_lots:
            lot = from_lots[0]
            if lot.quantity <= remaining + 1e-12:
                to_lots.append(lot)
                remaining -= lot.quantity
                from_lots.popleft()
            else:
                # Split the lot
                moved_lot = Lot(
                    date=lot.date,
                    quantity=remaining,
                    cost_per_unit=lot.cost_per_unit,
                )
                to_lots.append(moved_lot)
                lot.quantity -= remaining
                remaining = 0.0


def process(transactions: list[dict]) -> tuple[list[TaxableSale], list[IncomeEvent]]:
    """
    Walk through all transactions in chronological order and produce:
    - taxable_sales: capital gain/loss events
    - income_events: staking / earn income events
    """
    inventory = FifoInventory()
    taxable_sales: list[TaxableSale] = []
    income_events: list[IncomeEvent] = []

    # Group migration pairs by timestamp so we can process them together
    # Retail Eth2 Deprecation comes as a paired remove/add at the same timestamp
    migration_buffer: dict[str, dict] = {}  # timestamp_str -> {asset: tx}

    for tx in transactions:
        tx_type = tx["type"]
        asset = tx["asset"]
        date = tx["date"]
        quantity = tx["quantity"]

        # --- Acquisitions ---
        if tx_type in ACQUISITION_TYPES:
            # Total is positive: what you paid including fees → full cost basis
            cost = abs(tx["total"])
            inventory.add(asset, abs(quantity), cost, date)

        # --- Disposals ---
        elif tx_type in DISPOSAL_TYPES:
            proceeds = abs(tx["total"])  # net EUR received after fees
            qty_sold = abs(quantity)
            cost_basis, avg_days = inventory.remove(asset, qty_sold, date)
            gain = proceeds - cost_basis
            taxable_sales.append(
                TaxableSale(
                    date=date,
                    asset=asset,
                    quantity=qty_sold,
                    proceeds=proceeds,
                    cost_basis=cost_basis,
                    gain_loss=gain,
                    holding_days=avg_days,
                )
            )

        # --- Income (staking, rewards, learn-and-earn) ---
        elif tx_type in INCOME_TYPES:
            qty = abs(quantity)
            # Use |total| as FMV; fall back to price * qty for micro-amounts
            fmv = abs(tx["total"]) if abs(tx["total"]) > 1e-9 else abs(tx["price_eur"]) * qty
            income_events.append(
                IncomeEvent(date=date, asset=asset, quantity=qty, fmv_eur=fmv)
            )
            # Add to inventory at FMV so future disposals have a cost basis
            inventory.add(asset, qty, fmv, date)

        # --- Paired lot-transfer events (staking in/out, token migrations) ---
        elif tx_type in MIGRATION_TYPES:
            # Negative quantity = remove the old token
            # Positive quantity = add the new token (paired record at same timestamp)
            # Buffer both sides; transfer lots when we see the complementary leg
            key = (date.strftime("%Y%m%d%H%M%S"), tx_type)
            migration_buffer.setdefault(key, {})[asset] = tx

            group = migration_buffer[key]
            neg_assets = [a for a, t in group.items() if t["quantity"] < 0]
            pos_assets = [a for a, t in group.items() if t["quantity"] > 0]

            if neg_assets and pos_assets:
                from_asset = neg_assets[0]
                to_asset = pos_assets[0]
                qty = abs(group[from_asset]["quantity"])
                inventory.transfer(from_asset, to_asset, qty)
                del migration_buffer[key]

        # --- Convert (e.g. USDT → USDC) ---
        elif tx_type == "Convert":
            # The record carries only the disposed asset (negative quantity).
            # Parse the Notes field to get the acquired asset and quantity.
            # Notes format: "Converted X ASSET1 to Y ASSET2"
            notes = tx["notes"]
            acquired_qty: float | None = None
            acquired_asset: str | None = None
            try:
                parts = notes.split(" to ")
                if len(parts) == 2:
                    rhs = parts[1].strip().split()
                    acquired_qty = float(rhs[0])
                    acquired_asset = rhs[1]
            except (IndexError, ValueError):
                pass

            disposed_qty = abs(quantity)
            proceeds_eur = abs(tx["total"])  # EUR value of disposed asset
            cost_basis, avg_days = inventory.remove(asset, disposed_qty, date)
            gain = proceeds_eur - cost_basis
            taxable_sales.append(
                TaxableSale(
                    date=date,
                    asset=asset,
                    quantity=disposed_qty,
                    proceeds=proceeds_eur,
                    cost_basis=cost_basis,
                    gain_loss=gain,
                    holding_days=avg_days,
                )
            )
            # Add acquired asset to inventory at same EUR cost
            if acquired_asset and acquired_qty:
                inventory.add(acquired_asset, acquired_qty, proceeds_eur, date)

        # --- External transfers (own-wallet assumption → non-taxable) ---
        elif tx_type in TRANSFER_TYPES:
            if quantity < 0:
                # Outbound: remove from inventory without recording a taxable event
                inventory.remove(asset, abs(quantity), date)
            else:
                # Inbound: add to inventory at current market price as cost basis
                qty = abs(quantity)
                fmv = abs(tx["total"]) if abs(tx["total"]) > 1e-9 else abs(tx["price_eur"]) * qty
                inventory.add(asset, qty, fmv, date)

        # --- Legacy Coinbase Pro / Vault movements (pre-2023) ---
        elif tx_type in LEGACY_TRANSFER_TYPES:
            if asset == "EUR":
                pass  # Fiat movements have no crypto inventory impact
            elif quantity < 0:
                # Asset moving out to Coinbase Pro — remove from inventory
                inventory.remove(asset, abs(quantity), date)
            else:
                # Asset returning from Coinbase Pro / Vault — add at FMV
                # (original Pro cost basis is unavailable without a Pro export)
                qty = abs(quantity)
                fmv = abs(tx["total"]) if abs(tx["total"]) > 1e-9 else abs(tx["price_eur"]) * qty
                inventory.add(asset, qty, fmv, date)

        # --- Internal paired transfers (net zero, no inventory change) ---
        elif tx_type in INTERNAL_TRANSFER_TYPES:
            pass  # +/- legs cancel out; cost basis is unaffected

        # --- Fiat deposits / exchange routing (no crypto impact) ---
        elif tx_type in FIAT_TYPES:
            pass

        else:
            # Unrecognised type — log it and skip
            print(f"  [info] Unhandled transaction type '{tx_type}' on {date.date()} for {asset}")

    return taxable_sales, income_events


def print_report(
    taxable_sales: list[TaxableSale],
    income_events: list[IncomeEvent],
    tax_year: int | None = None,
):
    """Print a structured tax summary to stdout."""
    header = f"COINBASE TAX REPORT"
    if tax_year:
        header += f" — {tax_year}"
    print(f"\n{'=' * 60}")
    print(header)
    print(f"{'=' * 60}\n")

    # Filter by year if requested
    sales = (
        [s for s in taxable_sales if s.date.year == tax_year]
        if tax_year
        else taxable_sales
    )
    income = (
        [e for e in income_events if e.date.year == tax_year]
        if tax_year
        else income_events
    )

    # ── Capital Gains/Losses ─────────────────────────────────────
    print("CAPITAL GAINS / LOSSES (Sales)")
    print("-" * 60)
    if not sales:
        print("  No disposal events found.\n")
    else:
        header_row = f"{'Date':<12} {'Asset':<8} {'Qty':>12} {'Proceeds':>12} {'Cost Basis':>12} {'Gain/Loss':>12} {'Days':>6}"
        print(header_row)
        print("-" * len(header_row))
        for s in sales:
            print(
                f"{s.date.strftime('%Y-%m-%d'):<12} {s.asset:<8} {s.quantity:>12.6f} "
                f"€{s.proceeds:>11.2f} €{s.cost_basis:>11.2f} "
                f"€{s.gain_loss:>11.2f} {s.holding_days:>6}"
            )

    total_proceeds = sum(s.proceeds for s in sales)
    total_cost = sum(s.cost_basis for s in sales)
    total_gain = sum(s.gain_loss for s in sales)
    short_term = sum(s.gain_loss for s in sales if s.holding_days <= 365)
    long_term = sum(s.gain_loss for s in sales if s.holding_days > 365)

    print()
    print(f"  Total proceeds:          €{total_proceeds:>10.2f}")
    print(f"  Total cost basis:        €{total_cost:>10.2f}")
    print(f"  Net capital gain/loss:   €{total_gain:>10.2f}")
    print(f"    Short-term (≤1 year):  €{short_term:>10.2f}")
    print(f"    Long-term  (>1 year):  €{long_term:>10.2f}")

    # Per-asset breakdown
    by_asset: dict[str, dict] = {}
    for s in sales:
        a = by_asset.setdefault(s.asset, {"proceeds": 0.0, "cost": 0.0, "gain": 0.0, "count": 0})
        a["proceeds"] += s.proceeds
        a["cost"] += s.cost_basis
        a["gain"] += s.gain_loss
        a["count"] += 1

    if by_asset:
        print(f"\n  Per-asset breakdown:")
        for asset, data in sorted(by_asset.items()):
            print(
                f"    {asset:<8} {data['count']:>2} sales  "
                f"proceeds €{data['proceeds']:.2f}  "
                f"gain/loss €{data['gain']:+.2f}"
            )

    # ── Staking / Income ─────────────────────────────────────────
    print(f"\n{'─' * 60}")
    print("INCOME (Staking / Rewards)")
    print("-" * 60)
    if not income:
        print("  No income events found.\n")
    else:
        by_type: dict[str, float] = {}
        for e in income:
            by_type[e.asset] = by_type.get(e.asset, 0.0) + e.fmv_eur

        for asset, total in sorted(by_type.items()):
            count = sum(1 for e in income if e.asset == asset)
            print(f"  {asset:<8} {count:>4} events   FMV income: €{total:.6f}")

    total_income = sum(e.fmv_eur for e in income)
    print(f"\n  Total staking/rewards income: €{total_income:.6f}")

    # ── Overall summary ───────────────────────────────────────────
    print(f"\n{'=' * 60}")
    print("SUMMARY FOR TAX FILING")
    print(f"{'=' * 60}")
    print(f"  Capital gain/loss to report: €{total_gain:>10.2f}")
    print(f"  Staking income to report:    €{total_income:>10.6f}")
    print(f"{'=' * 60}\n")


def main():
    # Accept CSV paths as positional args, or fall back to defaults.
    # Optionally specify the report year as the last numeric argument.
    args = sys.argv[1:]
    report_year = DEFAULT_REPORT_YEAR
    csv_paths: list[str] = []

    for arg in args:
        if arg.isdigit() and len(arg) == 4:
            report_year = int(arg)
        else:
            csv_paths.append(arg)

    if not csv_paths:
        csv_paths = DEFAULT_CSVS

    print(f"Loading transactions from {len(csv_paths)} file(s):")
    raw = load_multiple(csv_paths)
    transactions = parse_transactions(raw)

    tx_types = set(t["type"] for t in transactions)
    years = sorted(set(t["date"].year for t in transactions))
    print(
        f"Found {len(transactions)} transactions across {years} "
        f"— types: {', '.join(sorted(tx_types))}\n"
    )

    sales, income = process(transactions)
    print_report(sales, income, tax_year=report_year)
    return build_result(sales, income, report_year)


def build_result(
    sales: list[TaxableSale],
    income: list[IncomeEvent],
    tax_year: int,
) -> dict:
    """Return a platform-agnostic result dict for use by the aggregator."""
    year_sales = [s for s in sales if s.date.year == tax_year]
    year_income = [e for e in income if e.date.year == tax_year]
    return {
        "platform": "Coinbase",
        "tax_year": tax_year,
        "capital_gain": round(sum(s.gain_loss for s in year_sales), 2),
        "capital_gain_short_term": round(
            sum(s.gain_loss for s in year_sales if s.holding_days <= 365), 2
        ),
        "capital_gain_long_term": round(
            sum(s.gain_loss for s in year_sales if s.holding_days > 365), 2
        ),
        "total_proceeds": round(sum(s.proceeds for s in year_sales), 2),
        "total_cost_basis": round(sum(s.cost_basis for s in year_sales), 2),
        "staking_income": round(sum(e.fmv_eur for e in year_income), 6),
        "num_sales": len(year_sales),
    }


def run(csv_paths: list[str] | None = None, report_year: int = DEFAULT_REPORT_YEAR) -> dict:
    """
    Library entry point for use by tax_report.py.
    Loads, processes, and returns results without printing.
    Pass csv_paths=None to use the module defaults.
    """
    paths = csv_paths if csv_paths is not None else DEFAULT_CSVS
    raw = load_multiple(paths)
    transactions = parse_transactions(raw)
    sales, income = process(transactions)
    return build_result(sales, income, report_year)


if __name__ == "__main__":
    main()
