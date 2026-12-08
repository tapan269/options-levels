#!/usr/bin/env python3
"""Options-derived support/resistance levels for any tickers, from Alpaca data, with alerts.

Standalone: needs only `requests`. Reads Alpaca keys from the environment:
    APCA_API_KEY_ID, APCA_API_SECRET_KEY
Optional:
    APCA_TRADING_URL  (default https://paper-api.alpaca.markets)
    APCA_OPTIONS_FEED (default "indicative"; use "opra" if you pay for it)

Usage:
    python options_levels.py MU                  # one ticker, expiries in the next 45 days
    python options_levels.py MU NVDA AMD --days 60
    python options_levels.py MU --alert-pct 1.0  # alert when price is within 1% of a level

Each run writes levels/<TICKER>.json. The next run compares against it and prints
ALERT lines when: price is near a level, price crossed the gamma flip, or a wall moved.
Exit code 1 if a ticker failed, 2 if any alert fired (handy for cron / GitHub Actions notifications).

What it computes (all from open interest = positions still open at last close):
    call_wall      strike above spot with the most call OI       -> resistance
    put_wall       strike below spot with the most put OI        -> support
    gamma_flip     price where dealers' net gamma crosses zero   -> regime line
    max_pain       per expiry, strike where option buyers lose most
    top_oi_strikes largest total-OI strikes                      -> magnets / pivots
    expected_move  from the at-the-money straddle of the nearest expiries

Assumption (standard for public GEX tools, and a guess): dealers are long the calls
and short the puts that customers hold. Reality varies by strike.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
from collections import defaultdict

DATA_URL = "https://data.alpaca.markets"


# ---------------------------------------------------------------- data fetch
def _get(session, url, params):
    r = session.get(url, params=params, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"{url} -> HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def fetch(symbol: str, days: int):
    import requests

    key = (os.environ.get("APCA_API_KEY_ID") or "").strip()
    secret = (os.environ.get("APCA_API_SECRET_KEY") or "").strip()
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY")
    trading = os.environ.get("APCA_TRADING_URL", "https://paper-api.alpaca.markets").rstrip("/")
    feed = os.environ.get("APCA_OPTIONS_FEED", "indicative")
    s = requests.Session()
    s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    today = dt.date.today()
    end = today + dt.timedelta(days=days)

    # Spot price
    spot = float(_get(s, f"{DATA_URL}/v2/stocks/{symbol}/trades/latest", {"feed": "iex"})["trade"]["p"])

    # Contracts with open interest (OI is as of the previous close)
    contracts, token = [], None
    while True:
        p = {"underlying_symbols": symbol, "expiration_date_gte": today.isoformat(),
             "expiration_date_lte": end.isoformat(), "limit": 10000, "status": "active"}
        if token:
            p["page_token"] = token
        j = _get(s, f"{trading}/v2/options/contracts", p)
        contracts += j.get("option_contracts") or []
        token = j.get("next_page_token")
        if not token:
            break

    # Snapshots: implied volatility, greeks, quotes
    snaps, token = {}, None
    while True:
        p = {"feed": feed, "limit": 1000, "expiration_date_gte": today.isoformat(),
             "expiration_date_lte": end.isoformat()}
        if token:
            p["page_token"] = token
        j = _get(s, f"{DATA_URL}/v1beta1/options/snapshots/{symbol}", p)
        snaps.update(j.get("snapshots") or {})
        token = j.get("next_page_token")
        if not token:
            break

    rows = []
    for c in contracts:
        sym = c["symbol"]
        sn = snaps.get(sym, {})
        q = sn.get("latestQuote") or {}
        bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
        rows.append({
            "symbol": sym,
            "expiry": c["expiration_date"],
            "type": c["type"],                       # "call" / "put"
            "strike": float(c["strike_price"]),
            "oi": int(float(c.get("open_interest") or 0)),
            "oi_date": c.get("open_interest_date"),
            "iv": float(sn["impliedVolatility"]) if sn.get("impliedVolatility") else None,
            "mid": (bid + ask) / 2 if bid and ask else None,
        })
    return spot, rows


# ---------------------------------------------------------------- math
def bs_gamma(S, K, T, iv, r=0.04):
    if not iv or iv <= 0 or T <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
    return math.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * iv * math.sqrt(T))


def years_to(expiry: str, now: dt.datetime) -> float:
    exp = dt.datetime.fromisoformat(expiry).replace(hour=21, tzinfo=dt.timezone.utc)  # ~4pm ET
    return max((exp - now).total_seconds() / (365 * 24 * 3600), 1 / (365 * 24))  # floor 1 hour


def net_gex(rows, S, now):
    """Dollar gamma per 1% move, dealers long calls / short puts."""
    tot = 0.0
    for o in rows:
        g = bs_gamma(S, o["strike"], years_to(o["expiry"], now), o["iv"])
        sign = 1 if o["type"] == "call" else -1
        tot += sign * g * o["oi"] * 100 * S * S * 0.01
    return tot


def gamma_flip(rows, spot, now, lo=0.75, hi=1.25, steps=200):
    grid = [spot * (lo + (hi - lo) * i / steps) for i in range(steps + 1)]
    vals = [net_gex(rows, x, now) for x in grid]
    crossings = []
    for i in range(1, len(grid)):
        if vals[i - 1] == 0 or (vals[i - 1] < 0) != (vals[i] < 0):
            a, b, va, vb = grid[i - 1], grid[i], vals[i - 1], vals[i]
            crossings.append(a if va == vb else a - va * (b - a) / (vb - va))
    if not crossings:
        return None
    return min(crossings, key=lambda x: abs(x - spot))  # crossing nearest spot


def max_pain(rows):
    strikes = sorted({o["strike"] for o in rows})
    best, best_pay = None, None
    for P in strikes:
        pay = sum(o["oi"] * (max(P - o["strike"], 0) if o["type"] == "call" else max(o["strike"] - P, 0))
                  for o in rows)
        if best_pay is None or pay < best_pay:
            best, best_pay = P, pay
    return best


def expected_move(rows, spot):
    """ATM straddle mid ~ 1-sigma-ish expected move to that expiry."""
    by_k = defaultdict(dict)
    for o in rows:
        by_k[o["strike"]][o["type"]] = o
    ks = [k for k, v in by_k.items() if "call" in v and "put" in v and v["call"]["mid"] and v["put"]["mid"]]
    if not ks:
        return None
    k = min(ks, key=lambda x: abs(x - spot))
    return round(by_k[k]["call"]["mid"] + by_k[k]["put"]["mid"], 2)


def compute(spot, rows, now=None, n_expiries_detail=4):
    now = now or dt.datetime.now(dt.timezone.utc)
    call_oi, put_oi = defaultdict(int), defaultdict(int)
    for o in rows:
        (call_oi if o["type"] == "call" else put_oi)[o["strike"]] += o["oi"]

    above = {k: v for k, v in call_oi.items() if k >= spot}
    below = {k: v for k, v in put_oi.items() if k <= spot}
    call_wall = max(above, key=above.get) if above else None
    put_wall = max(below, key=below.get) if below else None
    total = {k: call_oi.get(k, 0) + put_oi.get(k, 0) for k in set(call_oi) | set(put_oi)}
    top = sorted(total, key=total.get, reverse=True)[:6]

    expiries = sorted({o["expiry"] for o in rows})
    per_exp = []
    for e in expiries[:n_expiries_detail]:
        er = [o for o in rows if o["expiry"] == e]
        per_exp.append({
            "expiry": e,
            "max_pain": max_pain(er),
            "call_oi": sum(o["oi"] for o in er if o["type"] == "call"),
            "put_oi": sum(o["oi"] for o in er if o["type"] == "put"),
            "expected_move": expected_move(er, spot),
        })

    flip = gamma_flip(rows, spot, now)
    gex_now = net_gex(rows, spot, now)
    return {
        "as_of_utc": now.isoformat(timespec="minutes"),
        "oi_date": max((o["oi_date"] for o in rows if o["oi_date"]), default=None),
        "spot": round(spot, 2),
        "expiries_used": [expiries[0], expiries[-1]] if expiries else None,
        "put_wall": {"strike": put_wall, "put_oi": put_oi.get(put_wall)} if put_wall else None,
        "call_wall": {"strike": call_wall, "call_oi": call_oi.get(call_wall)} if call_wall else None,
        "gamma_flip": round(flip, 2) if flip else None,
        "net_gex_per_1pct_usd": round(gex_now),
        "regime": "positive gamma (moves damped)" if gex_now > 0 else "negative gamma (moves amplified)",
        "top_oi_strikes": [{"strike": k, "call_oi": call_oi.get(k, 0), "put_oi": put_oi.get(k, 0)} for k in top],
        "put_call_oi_ratio": round(sum(put_oi.values()) / max(sum(call_oi.values()), 1), 2),
        "near_expiries": per_exp,
        "missing_iv_contracts": sum(1 for o in rows if o["oi"] and not o["iv"]),
    }


def summary(symbol, L):
    lines = [f"{symbol} options levels, spot ${L['spot']} (OI as of {L['oi_date']}, run {L['as_of_utc']} UTC)"]
    if L["call_wall"]:
        lines.append(f"Resistance: call wall ${L['call_wall']['strike']:g} ({L['call_wall']['call_oi']:,} calls)")
    if L["put_wall"]:
        lines.append(f"Support:    put wall ${L['put_wall']['strike']:g} ({L['put_wall']['put_oi']:,} puts)")
    lines.append(f"Gamma flip: ${L['gamma_flip']}  -> now {L['regime']}")
    lines.append("High-OI strikes: " + ", ".join(f"${t['strike']:g}" for t in L["top_oi_strikes"]))
    for e in L["near_expiries"]:
        em = f", expected move ±${e['expected_move']}" if e["expected_move"] else ""
        lines.append(f"  {e['expiry']}: max pain ${e['max_pain']:g}{em}")
    lines.append(f"Put/call OI ratio {L['put_call_oi_ratio']}")
    return "\n".join(lines)


LEVEL_KEYS = ("put_wall", "call_wall")


def _lvl(L, k):
    v = L.get(k)
    return v["strike"] if isinstance(v, dict) else v


def alerts(sym, L, prev, pct):
    out, spot = [], L["spot"]
    named = [("put wall", _lvl(L, "put_wall")), ("call wall", _lvl(L, "call_wall")),
             ("gamma flip", L.get("gamma_flip"))]
    named += [(f"max pain {e['expiry']}", e["max_pain"]) for e in L["near_expiries"][:2]]
    named += [("high-OI strike", t["strike"]) for t in L["top_oi_strikes"][:3]]
    seen = set()
    for name, lvl in named:
        if lvl and abs(spot - lvl) / lvl * 100 <= pct and (name, lvl) not in seen:
            seen.add((name, lvl))
            out.append(f"ALERT {sym}: price ${spot} within {pct}% of {name} ${lvl:g}")
    if prev:
        pf, f = prev.get("gamma_flip"), L.get("gamma_flip")
        ps = prev.get("spot")
        if pf and f and ps and (ps - pf) * (spot - f) < 0:
            side = "above" if spot > f else "below"
            out.append(f"ALERT {sym}: price crossed {side} gamma flip ${f} (was ${ps})")
        for k in LEVEL_KEYS:
            a, b = _lvl(prev, k), _lvl(L, k)
            if a and b and a != b:
                out.append(f"ALERT {sym}: {k.replace('_', ' ')} moved ${a:g} -> ${b:g}")
    return out


def main():
    ap = argparse.ArgumentParser(description="Options-derived support/resistance levels")
    ap.add_argument("symbols", nargs="+", help="tickers, e.g. MU NVDA")
    ap.add_argument("--days", type=int, default=45, help="include expiries up to N days out")
    ap.add_argument("--alert-pct", type=float, default=1.5, help="near-level alert distance in percent")
    ap.add_argument("--dir", default="levels", help="folder for <TICKER>.json outputs")
    a = ap.parse_args()
    os.makedirs(a.dir, exist_ok=True)
    fired = failed = False
    for sym in [x.upper() for x in a.symbols]:
        try:
            spot, rows = fetch(sym, a.days)
            if not rows:
                print(f"{sym}: no option contracts returned\n")
                continue
            L = compute(spot, rows)
        except Exception as e:  # keep going with the other tickers
            print(f"{sym}: failed: {e}\n")
            failed = True
            continue
        path = os.path.join(a.dir, f"{sym}.json")
        prev = json.load(open(path)) if os.path.exists(path) else None
        print(summary(sym, L))
        al = alerts(sym, L, prev, a.alert_pct)
        L["alerts"] = al
        for line in al:
            print(line)
        fired = fired or bool(al)
        with open(path, "w") as f:
            json.dump(L, f, indent=2)
        print()
    sys.exit(1 if failed else 2 if fired else 0)


if __name__ == "__main__":
    main()
