#!/usr/bin/env python3
"""Check live (or hypothetical) accumulator trades against daily closes.

Usage:
  python ko_check.py LMT=622.33 NVO=40.98 --start 2026-12-08
  python ko_check.py LMT=622.33 --start 2026-12-08 --ko 1.02 --strike 0.85 --guarantee 21 --leverage 2

For each trade it prints every daily close since the start date, as % of entry, and flags:
  KO      close at or above the KO barrier (the note knocks out; shares for the rest of the
          guaranteed period are still delivered if the term sheet has a guarantee)
  <K      close below strike (that day accumulates at leverage)
and a running tally of shares (in daily units) and mark-to-market P&L vs strike.
The start date's own close counts as day 0 (trade date, no observation).
"""
import argparse
import datetime as dt

import numpy as np

import accumulator_screen as acc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("trades", nargs="+", help="SYM=entry_spot")
    ap.add_argument("--start", required=True, help="trade date YYYY-MM-DD")
    ap.add_argument("--ko", type=float, default=1.02)
    ap.add_argument("--strike", type=float, default=0.85)
    ap.add_argument("--guarantee", type=int, default=21)
    ap.add_argument("--leverage", type=float, default=2.0)
    a = ap.parse_args()
    start = dt.date.fromisoformat(a.start)
    days_back = (dt.date.today() - start).days + 10
    for t in a.trades:
        sym, spot = t.split("=")
        sym, spot = sym.upper(), float(spot)
        K, B = spot * a.strike, spot * a.ko
        bars = [b for b in acc.fetch_bars(sym, days_back, with_dates=True) if b["d"] >= start]
        print(f"{sym}: entry ${spot:.2f}, KO ${B:.2f}, strike ${K:.2f}")
        ko_day, n, shares, pnl = None, 0, 0.0, 0.0
        for b in bars:
            if b["d"] == start:
                print(f"  {b['d']}  close {b['c']:.2f} ({b['c'] / spot - 1:+.2%})  trade date")
                continue
            n += 1
            alive = ko_day is None or n <= a.guarantee
            flags = []
            if b["c"] >= B:
                flags.append("KO")
                if ko_day is None:
                    ko_day = n
            if b["c"] < K:
                flags.append("<K")
            if alive:
                q = a.leverage if b["c"] < K else 1.0
                shares += q
                pnl += (b["c"] - K) * q
            gp = "GP" if n <= a.guarantee else "  "
            print(f"  {b['d']}  day {n:2} {gp}  close {b['c']:.2f} ({b['c'] / spot - 1:+.2%})  {' '.join(flags)}")
        hi = max((b["c"] for b in bars if b["d"] > start), default=None)
        status = (f"knocked out on day {ko_day}" + (" (inside guaranteed period, deliveries continue to day "
                  f"{a.guarantee})" if ko_day <= a.guarantee else "")) if ko_day else "not knocked out"
        print(f"  -> {status}; highest close {hi:.2f} ({hi / spot - 1:+.2%})" if hi else f"  -> {status}")
        if shares:
            print(f"  -> delivered {shares:g} daily units so far, avg P&L vs strike {pnl / shares / spot:+.2%} of entry")
        print()


if __name__ == "__main__":
    main()
