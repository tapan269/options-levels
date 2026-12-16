#!/usr/bin/env python3
"""Accumulator entry screen: should we strike an accumulator on these names at today's spot?

Combines three things for each ticker:
  1. Technicals from daily bars (trend, RSI, ATR, recent range)
  2. Options levels from options_levels.py (walls, gamma flip, max pain, implied vol)
  3. A Monte Carlo of the accumulator itself, using implied vol from the options market

Default terms (Tapan's standard, 2026-12-08; 18M is --tenor 378):
  --tenor 252       trading days (12 months)
  --guarantee 21    guaranteed trading days (1 month): a KO inside it ends the trade and the
                    client still receives the full guaranteed period's shares
  --ko 1.02         knock-out barrier as a fraction of spot, observed on daily closes
  --strike 0.85     accumulation price as a fraction of spot
  --leverage 2      shares per day multiplier on days that close below strike

The outcome Tapan wants: the note knocks out at 102% and the client still collects the full
guaranteed period, without the price falling below strike (where leverage doubles the buying
at an above-market price). So the screen rewards:
  - a high chance of knocking out within the tenor
  - a low chance of closing below strike during the guaranteed period
  - support (put wall, gamma flip, moving averages) between strike and spot
  - no heavy resistance (call wall, big call OI) between spot and the KO level
  - a trend that is not falling and not overbought

Usage:
  python accumulator_screen.py MU NVDA AMD
  python accumulator_screen.py MU --tenor 126 --guarantee 42 --strike 0.88

Output: a verdict per name (ENTER / WAIT / AVOID) with reasons, plus screen/<TICKER>.json.
The thresholds in `verdict()` are first guesses, not calibrated. This is a screening aid,
not investment advice.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys

import numpy as np

import options_levels as ol


# ---------------------------------------------------------------- data
def fetch_bars(symbol: str, days: int = 400, with_dates: bool = False):
    import requests

    s = requests.Session()
    s.headers.update({"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
                      "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]})
    start = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    bars, token = [], None
    while True:
        p = {"timeframe": "1Day", "start": start, "feed": "iex", "adjustment": "all", "limit": 10000}
        if token:
            p["page_token"] = token
        j = ol._get(s, f"{ol.DATA_URL}/v2/stocks/{symbol}/bars", p)
        bars += j.get("bars") or []
        token = j.get("next_page_token")
        if not token:
            break
    out = [{"h": float(b["h"]), "l": float(b["l"]), "c": float(b["c"])} for b in bars]
    if with_dates:
        for o, b in zip(out, bars):
            o["d"] = dt.date.fromisoformat(b["t"][:10])
    return out


# ---------------------------------------------------------------- technicals
def sma(x, n):
    return sum(x[-n:]) / n if len(x) >= n else None


def rsi(c, n=14):
    if len(c) <= n:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = c[i] - c[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(c)):  # Wilder smoothing
        d = c[i] - c[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr(bars, n=14):
    if len(bars) <= n:
        return None
    trs = [max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"])) for p, b in zip(bars, bars[1:])]
    return sum(trs[-n:]) / n


def technicals(bars, spot):
    c = [b["c"] for b in bars]
    t = {
        "sma20": sma(c, 20), "sma50": sma(c, 50), "sma200": sma(c, 200),
        "rsi14": rsi(c), "atr14": atr(bars),
        "high20": max(b["h"] for b in bars[-20:]) if len(bars) >= 20 else None,
        "low20": min(b["l"] for b in bars[-20:]) if len(bars) >= 20 else None,
    }
    if len(c) >= 21:
        r = np.diff(np.log(c[-21:]))
        t["realized_vol20"] = float(r.std(ddof=1) * math.sqrt(252))
    t["atr_pct"] = t["atr14"] / spot if t["atr14"] else None
    up = [k for k in ("sma20", "sma50", "sma200") if t[k] and spot > t[k]]
    t["trend"] = {3: "up", 2: "mostly up", 1: "mostly down", 0: "down"}[len(up)] if t["sma200"] else "unknown"
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()}


# ---------------------------------------------------------------- options inputs
def atm_iv(rows, spot, target_days):
    """Implied vol at the money for the expiry closest to target_days out."""
    today = dt.date.today()
    exps = sorted({o["expiry"] for o in rows})
    if not exps:
        return None
    e = min(exps, key=lambda x: abs((dt.date.fromisoformat(x) - today).days - target_days))
    cands = [o for o in rows if o["expiry"] == e and o["iv"]]
    if not cands:
        return None
    k = min({o["strike"] for o in cands}, key=lambda x: abs(x - spot))
    ivs = [o["iv"] for o in cands if o["strike"] == k]
    return sum(ivs) / len(ivs)


# ---------------------------------------------------------------- simulation
def simulate(spot, vol, tenor, guarantee, ko, strike, leverage, drift=0.0, paths=20000, seed=7, vol_near=None):
    """GBM daily closes. Returns probabilities and P&L per unit of daily notional.

    ASSUMPTIONS: lognormal moves at implied vol (1-month IV in the guaranteed period, tenor IV after) (no jumps, no vol smile), zero drift by default,
    KO checked on closes. A KO inside the guaranteed period ends the trade and the client gets the
    full guaranteed period's shares (remaining days at 1x, at strike). After it, KO just ends the trade.
    """
    rng = np.random.default_rng(seed)
    dtau = 1 / 252
    z = rng.standard_normal((paths, tenor))
    # Near-term implied vol for the guaranteed period, tenor implied vol after it
    v = np.full(tenor, vol)
    if vol_near:
        v[:guarantee] = vol_near
    logp = np.cumsum((drift - 0.5 * v * v) * dtau + v * math.sqrt(dtau) * z, axis=1)
    S = spot * np.exp(logp)                                  # paths x days
    K, B = strike * spot, ko * spot

    hit = S >= B
    ko_day = np.where(hit.any(axis=1), hit.argmax(axis=1) + 1, tenor + 1)  # 1-based, tenor+1 = never
    day = np.arange(1, tenor + 1)
    # Normal accumulation on days before KO (KO day itself accumulates nothing)
    before = day[None, :] < ko_day[:, None]
    qty = np.where(S < K, leverage, 1.0) * before
    shares = qty.sum(axis=1)
    pnl = ((S - K) * qty).sum(axis=1)
    # KO inside the guaranteed period: the trade ends, and the client receives the rest of the
    # guaranteed period's shares (1x, no leverage) at strike, valued at the KO-day close.
    ko_in_g = ko_day <= guarantee
    rest = np.where(ko_in_g, guarantee - (ko_day - 1), 0)
    S_ko = S[np.arange(paths), np.minimum(ko_day, tenor) - 1]
    shares = shares + rest
    pnl = (pnl + rest * (S_ko - K)) / spot              # in units of (1 share/day x spot)

    # Below-strike risk only counts while the trade is still alive (before any KO)
    gmask = before[:, :guarantee]
    below_g = ((S[:, :guarantee] < K) & gmask).any(axis=1)
    return {
        "p_ko_in_guarantee": float((ko_day <= guarantee).mean()),
        "p_ko_after_guarantee": float(((ko_day > guarantee) & (ko_day <= tenor)).mean()),
        "p_ko_by_tenor": float((ko_day <= tenor).mean()),
        "p_below_strike_in_guarantee": float(below_g.mean()),
        "p_below_strike_any_time_alive": float(((S < K) & before).any(axis=1).mean()),
        "median_ko_day": float(np.median(ko_day[ko_day <= tenor])) if (ko_day <= tenor).any() else None,
        "exp_shares_days": float(shares.mean()),
        "exp_pnl_pct": float(pnl.mean() / max(shares.mean(), 1) * 100),   # per share delivered, % of spot
        "pnl_median_pct": float(np.median(pnl / np.maximum(shares, 1)) * 100),
        "pnl_p5_pct": float(np.percentile(pnl / np.maximum(shares, 1), 5) * 100),
    }


# ---------------------------------------------------------------- verdict
def verdict(spot, terms, L, tech, sim, earnings=None):
    K, B = terms["strike"] * spot, terms["ko"] * spot
    good, bad = [], []
    earn_in_g = False
    if earnings:
        bdays = np.busday_count(dt.date.today(), dt.date.fromisoformat(earnings))
        if 0 <= bdays <= terms["guarantee"]:
            earn_in_g = True
            bad.append(f"earnings {earnings} fall inside the guaranteed period (gap risk below strike if not yet KO'd)")
        elif 0 <= bdays <= terms["tenor"]:
            bad.append(f"earnings {earnings} fall inside the tenor")

    # Resistance between spot and KO makes the knock-out harder
    cw = L.get("call_wall", {}) or {}
    if cw.get("strike") and spot < cw["strike"] <= B:
        bad.append(f"call wall ${cw['strike']:g} sits between spot and the KO level ${B:.2f}")
    heavy_calls = [t for t in L["top_oi_strikes"] if spot < t["strike"] <= B and t["call_oi"] > t["put_oi"]]
    if heavy_calls:
        bad.append("heavy call OI before KO at " + ", ".join(f"${t['strike']:g}" for t in heavy_calls))
    mp = [e["max_pain"] for e in L["near_expiries"][:2] if e["max_pain"]]
    if mp and all(m >= B for m in mp):
        good.append(f"near-term max pain ({', '.join(f'${m:g}' for m in mp)}) is at or above the KO level")

    # Support between strike and spot protects the guaranteed period
    pw = L.get("put_wall", {}) or {}
    if pw.get("strike") and K <= pw["strike"] < spot:
        good.append(f"put wall ${pw['strike']:g} is support above the strike ${K:.2f}")
    elif pw.get("strike") and pw["strike"] < K:
        bad.append(f"put wall ${pw['strike']:g} is below the strike, so little options support above it")
    flip = L.get("gamma_flip")
    if flip:
        (good if spot > flip else bad).append(
            f"price is {'above' if spot > flip else 'below'} the gamma flip ${flip} "
            f"({'moves damped' if spot > flip else 'moves amplified'})")

    # Technicals
    if tech["trend"] in ("up", "mostly up"):
        good.append(f"trend {tech['trend']} (price above most of 20/50/200-day averages)")
    elif tech["trend"] in ("down", "mostly down"):
        bad.append(f"trend {tech['trend']} (price below most of 20/50/200-day averages)")
    if tech["rsi14"] is not None:
        if tech["rsi14"] >= 70:
            bad.append(f"RSI {tech['rsi14']:.0f} is overbought, pullback risk into the guaranteed period")
        elif tech["rsi14"] <= 30:
            bad.append(f"RSI {tech['rsi14']:.0f} is oversold, momentum still down")
    if tech.get("high20") and tech["high20"] >= B:
        good.append(f"price traded at ${tech['high20']:.2f} in the last 20 days, above the KO level")

    # Simulation thresholds (FIRST GUESSES, tune with Tapan)
    pk, pb = sim["p_ko_by_tenor"], sim["p_below_strike_in_guarantee"]
    if pb > 0.20:
        bad.append(f"{pb:.0%} chance of closing below strike during the guaranteed period")
    if pk < 0.5:
        bad.append(f"only {pk:.0%} chance of knocking out within the tenor")

    if pb > 0.40 or tech["trend"] == "down" or earn_in_g:
        v = "AVOID"
    elif pk >= 0.6 and pb <= 0.20 and len(good) > len(bad):
        v = "ENTER"
    else:
        v = "WAIT"
    return v, good, bad


# ---------------------------------------------------------------- main
US_EXCHANGES = {"NASDAQ", "NYSE", "NYSE ARCA", "NYSEARCA", "AMEX", "NYSE AMERICAN", "BATS", "CBOE BZX"}


def read_watchlist(path):
    """Symbols like AMD.O / BABA.K -> AMD / BABA; non-US listings, indices and FX are skipped."""
    import csv
    syms, earn, skipped = [], {}, []
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            raw, exch = (row.get("Symbol") or "").strip(), (row.get("Exchange") or "").strip().upper()
            if not raw:
                continue
            sym = raw.split(".")[0].upper()
            if exch not in US_EXCHANGES or sym in ("VIX",) or "/" in raw:
                skipped.append(f"{raw} ({exch})")
                continue
            syms.append(sym)
            d = (row.get("Next Earnings Date") or "").strip()
            try:
                earn[sym] = dt.datetime.strptime(d, "%b %d, %Y").date().isoformat()
            except ValueError:
                pass
    return syms, earn, skipped


def screen(sym, terms, days_opts=None, earnings=None):
    spot, rows = ol.fetch(sym, days_opts or max(45, int(terms["tenor"] * 365 / 252) + 10))
    # Walls / flip / max pain from near-term expiries (where hedging flows act);
    # implied vol from the expiry closest to the tenor.
    cutoff = (dt.date.today() + dt.timedelta(days=45)).isoformat()
    L = ol.compute(spot, [o for o in rows if o["expiry"] <= cutoff] or rows)
    tech = technicals(fetch_bars(sym), spot)
    vol = atm_iv(rows, spot, int(terms["tenor"] * 365 / 252)) or tech.get("realized_vol20")
    vol_near = atm_iv(rows, spot, int(terms["guarantee"] * 365 / 252)) or vol
    sim = simulate(spot, vol, vol_near=vol_near, **terms)
    v, good, bad = verdict(spot, terms, L, tech, sim, earnings)
    return {"symbol": sym, "spot": spot, "verdict": v, "vol_used": round(vol, 4), "vol_near": round(vol_near, 4),
            "strike_price": round(terms["strike"] * spot, 2), "ko_price": round(terms["ko"] * spot, 2),
            "terms": terms, "earnings": earnings, "for": good, "against": bad, "simulation": sim,
            "technicals": tech, "options_levels": L}


def report(r, detail=False):
    s = r["simulation"]
    out = [f"{r['symbol']}: {r['verdict']}  spot ${r['spot']:.2f}, strike ${r['strike_price']}, "
           f"KO ${r['ko_price']}, vol 1M {r['vol_near']:.0%} / tenor {r['vol_used']:.0%}",
           f"  KO within guarantee {s['p_ko_in_guarantee']:.0%}, after guarantee {s['p_ko_after_guarantee']:.0%}, "
           f"by tenor {s['p_ko_by_tenor']:.0%}; below strike during guarantee {s['p_below_strike_in_guarantee']:.0%}",
           f"  P&L per share delivered: median {s['pnl_median_pct']:+.1f}%, avg {s['exp_pnl_pct']:+.1f}%, 5th pct {s['pnl_p5_pct']:+.1f}% of spot"]
    out += [f"  + {g}" for g in r["for"]] + [f"  - {b}" for b in r["against"]]
    if detail:
        t, L = r["technicals"], r["options_levels"]
        f = lambda x, d=2: "n/a" if x is None else f"{x:.{d}f}"
        out.append(f"  tech: SMA20 {f(t['sma20'])}, SMA50 {f(t['sma50'])}, SMA200 {f(t['sma200'])}, "
                   f"RSI {f(t['rsi14'], 0)}, ATR {f((t['atr_pct'] or 0) * 100, 1)}%, "
                   f"20d range {f(t['low20'])}-{f(t['high20'])}, realized vol {f((t.get('realized_vol20') or 0) * 100, 0)}%")
        out.append(f"  options: call wall {L['call_wall']}, put wall {L['put_wall']}, flip {L['gamma_flip']}, "
                   f"{L['regime']}, P/C OI {L['put_call_oi_ratio']}, OI date {L['oi_date']}")
        out.append("  top OI (strike call/put): " + ", ".join(
            f"{x['strike']:g} {x['call_oi']:,}/{x['put_oi']:,}" for x in L["top_oi_strikes"]))
        out.append("  expiries (max pain, exp. move): " + ", ".join(
            f"{e['expiry']} {e['max_pain']:g} ±{e['expected_move']}" for e in L["near_expiries"]))
        out.append(f"  sim: median KO day {s['median_ko_day']}, exp. delivery days {s['exp_shares_days']:.0f}")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="Accumulator entry screen")
    ap.add_argument("symbols", nargs="*")
    ap.add_argument("--csv", help="watchlist CSV with Symbol, Exchange and Next Earnings Date columns")
    ap.add_argument("--earnings", default="", help="SYM=YYYY-MM-DD,SYM=YYYY-MM-DD")
    ap.add_argument("--tenor", type=int, default=252, help="trading days")
    ap.add_argument("--guarantee", type=int, default=21, help="guaranteed trading days")
    ap.add_argument("--ko", type=float, default=1.02, help="KO barrier, fraction of spot")
    ap.add_argument("--strike", type=float, default=0.85, help="strike, fraction of spot")
    ap.add_argument("--leverage", type=float, default=2.0)
    ap.add_argument("--strikes", default="", help="per-name strikes, SYM=0.7841,SYM=0.8223 (fraction or %%)")
    ap.add_argument("--dir", default="screen")
    ap.add_argument("--detail", action="store_true", help="print technicals and options levels per name")
    a = ap.parse_args()
    terms = dict(tenor=a.tenor, guarantee=a.guarantee, ko=a.ko, strike=a.strike, leverage=a.leverage)
    os.makedirs(a.dir, exist_ok=True)
    syms = [x.upper() for x in a.symbols]
    earn = dict(kv.split("=") for kv in a.earnings.split(",") if "=" in kv)
    strikes = {}
    for kv in a.strikes.split(","):
        if "=" in kv:
            k, v = kv.split("=")
            v = float(v.rstrip("%"))
            strikes[k.upper()] = v / 100 if v > 2 else v
    skipped = []
    if a.csv:
        csyms, cearn, skipped = read_watchlist(a.csv)
        syms += [x for x in csyms if x not in syms]
        earn = {**cearn, **earn}
    if skipped:
        print("Skipped (no US-listed options on Alpaca): " + ", ".join(skipped) + "\n")
    print(f"Terms: {terms}\n")
    results = []
    for sym in syms:
        try:
            t = dict(terms)
            if sym in strikes:
                t["strike"] = strikes[sym]
            r = screen(sym, t, earnings=earn.get(sym))
            results.append(r)
        except Exception as e:
            print(f"{sym}: failed: {e}\n")
            continue
        print(report(r, a.detail) + "\n")
        with open(os.path.join(a.dir, f"{sym}.json"), "w") as f:
            json.dump(r, f, indent=2, default=str)
    order = {"ENTER": 0, "WAIT": 1, "AVOID": 2}
    print("SUMMARY")
    for r in sorted(results, key=lambda r: (order[r["verdict"]], -r["simulation"]["p_ko_by_tenor"])):
        s = r["simulation"]
        print(f"  {r['verdict']:5} {r['symbol']:6} strike {r['terms']['strike']:.2%}, KO by tenor {s['p_ko_by_tenor']:.0%}, "
              f"below strike in guarantee {s['p_below_strike_in_guarantee']:.0%}, vol 1M {r['vol_near']:.0%} / tenor {r['vol_used']:.0%}")


if __name__ == "__main__":
    main()
