#!/usr/bin/env python3
"""Convert Wealthsimple activities CSV to TXF (Tax Exchange Format).

Reads buy/sell trades, dividends, and interest. Matches trades using
FIFO lot accounting per (account, symbol). Converts CAD to USD using
IRS yearly average exchange rates. Outputs a TXF file for the
specified tax year.

Usage:
    python ws2txf.py <csv_file> --year <YYYY> [-o output.txf]
"""

import argparse
import csv
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta

# IRS yearly average exchange rates: CAD per 1 USD
# Source: https://www.irs.gov/individuals/international-taxpayers/yearly-average-currency-exchange-rates
IRS_CAD_PER_USD = {
    2022: 1.301,
    2023: 1.350,
    2024: 1.370,
    2025: 1.398,
}


def cad_to_usd(cad: float, year: int) -> float:
    rate = IRS_CAD_PER_USD.get(year)
    if rate is None:
        print(f"ERROR: No IRS exchange rate for {year}. Add it to IRS_CAD_PER_USD.", file=sys.stderr)
        sys.exit(1)
    return cad / rate


@dataclass
class BuyLot:
    date: str          # YYYY-MM-DD
    qty: float
    cost: float        # total cost (positive, CAD)


@dataclass
class MatchedTrade:
    symbol: str
    name: str
    account_type: str
    qty: float
    buy_date: str      # YYYY-MM-DD
    sell_date: str     # YYYY-MM-DD
    cost_basis: float  # positive, CAD
    proceeds: float    # positive, CAD


def parse_csv(csv_path: str):
    """Parse the Wealthsimple CSV and return all relevant rows sorted by date."""
    rows = []
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        first_line = f.readline()
        if not first_line.startswith("transaction_date"):
            pass  # skipped metadata line; DictReader reads header next
        else:
            f.seek(0)

        reader = csv.DictReader(f)
        for row in reader:
            activity = row.get("activity_type", "")
            if activity in ("Trade", "Dividend", "Interest"):
                rows.append(row)

    rows.sort(key=lambda r: (r["transaction_date"],
                             0 if r.get("activity_sub_type") == "BUY" else 1))
    return rows


def match_lots(rows: list, tax_year: int) -> list[MatchedTrade]:
    """FIFO lot matching. All buys build the queue; only sells in tax_year are emitted."""
    buy_queues: dict[tuple[str, str], deque[BuyLot]] = defaultdict(deque)
    matched: list[MatchedTrade] = []

    for row in rows:
        if row["activity_type"] != "Trade":
            continue
        account = row["account_id"]
        symbol = row["symbol"]
        name = row["name"]
        account_type = row["account_type"]
        key = (account, symbol)
        qty = abs(float(row["quantity"]))
        cash = float(row["net_cash_amount"])

        if row["activity_sub_type"] == "BUY":
            buy_queues[key].append(BuyLot(
                date=row["transaction_date"],
                qty=qty,
                cost=abs(cash),
            ))
        else:  # SELL
            sell_date = row["transaction_date"]
            sell_year = int(sell_date[:4])
            sell_proceeds = abs(cash)
            remaining_qty = qty
            total_sell_qty = qty

            while remaining_qty > 1e-9 and buy_queues[key]:
                lot = buy_queues[key][0]
                matched_qty = min(lot.qty, remaining_qty)
                fraction_of_lot = matched_qty / lot.qty
                fraction_of_sell = matched_qty / total_sell_qty

                cost = round(lot.cost * fraction_of_lot, 2)
                proceeds = round(sell_proceeds * fraction_of_sell, 2)

                if sell_year == tax_year:
                    matched.append(MatchedTrade(
                        symbol=symbol,
                        name=name,
                        account_type=account_type,
                        qty=matched_qty,
                        buy_date=lot.date,
                        sell_date=sell_date,
                        cost_basis=cost,
                        proceeds=proceeds,
                    ))

                lot.qty -= matched_qty
                lot.cost -= cost
                remaining_qty -= matched_qty

                if lot.qty < 1e-9:
                    buy_queues[key].popleft()

            if remaining_qty > 1e-9:
                print(f"WARNING: Sell of {remaining_qty:.4f} {symbol} on {sell_date} "
                      f"in {account_type} has no matching buy lots", file=sys.stderr)

    return matched


def collect_income(rows: list, tax_year: int):
    """Aggregate interest and dividends by (account_type, account_id) for the tax year."""
    interest: dict[tuple[str, str], float] = defaultdict(float)
    dividends: dict[tuple[str, str], float] = defaultdict(float)

    for row in rows:
        date = row.get("transaction_date", "")
        if not date or int(date[:4]) != tax_year:
            continue
        amount = float(row["net_cash_amount"])
        acct_type = row["account_type"]
        acct_id = row["account_id"]

        if row["activity_type"] == "Interest":
            interest[(acct_type, acct_id)] += amount
        elif row["activity_type"] == "Dividend":
            dividends[(acct_type, acct_id)] += amount

    return interest, dividends


def is_long_term(buy_date: str, sell_date: str) -> bool:
    buy = datetime.strptime(buy_date, "%Y-%m-%d")
    sell = datetime.strptime(sell_date, "%Y-%m-%d")
    return (sell - buy) > timedelta(days=365)


def fmt_date(iso_date: str) -> str:
    d = datetime.strptime(iso_date, "%Y-%m-%d")
    return d.strftime("%m/%d/%Y")


def write_txf(matched: list[MatchedTrade], interest, dividends, tax_year: int, out_path: str):
    today = datetime.now().strftime("%m/%d/%Y")
    lines = []

    # Header
    lines.append("V042")
    lines.append("Aws2txf")
    lines.append(f"D{today}")
    lines.append("^")

    # Capital gains (Schedule D / Form 8949)
    for t in matched:
        long_term = is_long_term(t.buy_date, t.sell_date)
        code = "N714" if long_term else "N712"
        desc = f"{t.qty:.4f} {t.symbol} ({t.account_type})"

        cost_usd = cad_to_usd(t.cost_basis, tax_year)
        proceeds_usd = cad_to_usd(t.proceeds, tax_year)

        lines.append("TD")
        lines.append(code)
        lines.append("C1")
        lines.append("L1")
        lines.append(f"P{desc}")
        lines.append(f"D{fmt_date(t.buy_date)}")
        lines.append(f"D{fmt_date(t.sell_date)}")
        lines.append(f"${cost_usd:.2f}")
        lines.append(f"${proceeds_usd:.2f}")
        lines.append("^")

    # Interest income (1099-INT Box 1 -> N40)
    for (acct_type, acct_id), total in sorted(interest.items()):
        if total < 0.005:
            continue
        total_usd = cad_to_usd(total, tax_year)
        lines.append("TD")
        lines.append("N40")
        lines.append("C1")
        lines.append("L1")
        lines.append(f"PWealthsimple {acct_type} ({acct_id})")
        lines.append(f"${total_usd:.2f}")
        lines.append("^")

    # Dividend income (1099-DIV Box 1a -> N32)
    for (acct_type, acct_id), total in sorted(dividends.items()):
        if total < 0.005:
            continue
        total_usd = cad_to_usd(total, tax_year)
        lines.append("TD")
        lines.append("N32")
        lines.append("C1")
        lines.append("L1")
        lines.append(f"PWealthsimple {acct_type} ({acct_id})")
        lines.append(f"${total_usd:.2f}")
        lines.append("^")

    with open(out_path, "w", newline="") as f:
        f.write("\r\n".join(lines) + "\r\n")

    record_count = len(matched) + sum(1 for v in interest.values() if v >= 0.005) + \
                   sum(1 for v in dividends.values() if v >= 0.005)
    print(f"Wrote {record_count} records to {out_path}")


def main():
    parser = argparse.ArgumentParser(description="Convert Wealthsimple CSV to TXF")
    parser.add_argument("csv_file", nargs="?", default="activities-export-2026-04-06(3).csv",
                        help="Wealthsimple activities CSV export")
    parser.add_argument("--year", type=int, required=True,
                        help="Tax year to export (sells/income in this year)")
    parser.add_argument("-o", "--output", default=None,
                        help="Output TXF file (default: <year>.txf)")
    parser.add_argument("--exclude-accounts", nargs="*", default=["RRSP"],
                        help="Account types to exclude (default: RRSP)")
    args = parser.parse_args()

    out_path = args.output or f"{args.year}.txf"

    excluded = set(a.upper() for a in args.exclude_accounts)
    rows = parse_csv(args.csv_file)
    rows = [r for r in rows if r["account_type"].upper() not in excluded]

    trades = [r for r in rows if r["activity_type"] == "Trade"]
    print(f"Found {len(trades)} trades, "
          f"{sum(1 for r in rows if r['activity_type'] == 'Interest')} interest, "
          f"{sum(1 for r in rows if r['activity_type'] == 'Dividend')} dividend rows"
          f" (excluding {', '.join(sorted(excluded)) or 'none'})")

    rate = IRS_CAD_PER_USD.get(args.year)
    if rate:
        print(f"CAD->USD rate for {args.year}: 1 CAD = {1/rate:.4f} USD (IRS avg: {rate} CAD/USD)")
    else:
        print(f"ERROR: No IRS exchange rate for {args.year}. Add it to IRS_CAD_PER_USD.", file=sys.stderr)
        sys.exit(1)

    matched = match_lots(rows, args.year)
    interest, dividends = collect_income(rows, args.year)

    int_total = sum(v for v in interest.values())
    div_total = sum(v for v in dividends.values())
    print(f"Tax year {args.year}: {len(matched)} lot dispositions, "
          f"CAD ${int_total:.2f} interest, CAD ${div_total:.2f} dividends")

    write_txf(matched, interest, dividends, args.year, out_path)


if __name__ == "__main__":
    main()
