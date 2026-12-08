"""
Metals research run (follow-up Dec 8: METALS_SYMBOLS=SIL,SILJ,PPLT,PALL tests the metals short on funds it was not found on)

Metals research run: does v2's opening-range breakout work on gold and silver funds?
Read-only (Alpaca market data only, no orders). Run by the "Metals research run" workflow.

Pass line (set Dec 8, 2026, before any results; also in the doc's test plan):
  Primary = v2's rules: first 5-minute candle green and its volume >= 2x the fund's average
  first-5-minute volume over the prior 14 days; buy the break of the 5-minute high between
  9:35 and 10:30 ET; stop at the 5-minute low but no more than 0.5 x the 14-day ATR below entry;
  hold to 3:50 PM. Costs 0.03% each way, converted to R per trade.
  PASSES if the average is >= +0.15R after costs over 100+ trades and >= +0.10R in each half.
  Reported but not judged: no volume filter; short side on red first candles (mirror rules).
"""

import csv
import os
import statistics as st
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
SYMBOLS = os.environ.get("METALS_SYMBOLS", "GLD,SLV,GDX,GDXJ").split(",")
TAG = os.environ.get("METALS_TAG", "")
START = date.fromisoformat(os.environ.get("METALS_START", "2024-12-01"))
END = date.fromisoformat(os.environ.get("METALS_END", "2026-11-30"))
COST_EACH_WAY = 0.0003
OUT = Path(__file__).resolve().parent / "research"
H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}


def get_bars(sym, timeframe, start, end):
    out, token = [], None
    while True:
        p = {"symbols": sym, "timeframe": timeframe, "feed": "sip", "limit": 10000, "adjustment": "split",
             "start": start.isoformat(), "end": end.isoformat()}
        if token:
            p["page_token"] = token
        for attempt in range(5):
            r = requests.get("https://data.alpaca.markets/v2/stocks/bars", headers=H, params=p, timeout=60)
            if r.status_code == 429:
                time.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            break
        d = r.json()
        out.extend((d.get("bars") or {}).get(sym, []))
        token = d.get("next_page_token")
        if not token:
            return out
        time.sleep(0.35)


def ts(b):
    return datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def simulate(bars, idx, entry, stop, side):
    """R of a trade entered at bars[idx] (the breakout bar), held to the last bar (3:49) unless stopped."""
    risk = abs(entry - stop)
    for b in bars[idx:]:
        if side == "long" and b["l"] <= stop:
            return -1.0
        if side == "short" and b["h"] >= stop:
            return -1.0
    last = bars[-1]["c"]
    return (last - entry) / risk if side == "long" else (entry - last) / risk


def main():
    rows = []
    log = []
    for sym in SYMBOLS:
        daily = get_bars(sym, "1Day", at(START - timedelta(days=40), 0, 0), at(END, 23, 0))
        mins = get_bars(sym, "1Min", at(START, 9, 30), at(END, 16, 0))
        by_day = {}
        for b in mins:
            t = ts(b)
            if at(t.date(), 9, 30) <= t < at(t.date(), 15, 50):
                by_day.setdefault(t.date(), []).append(b)
        dates = [ts(b).date() for b in daily]
        first5_hist = []
        n = 0
        for i, b in enumerate(daily):
            d = dates[i]
            if d < START or d > END or i < 15 or d not in by_day:
                continue
            trs = [max(x["h"] - x["l"], abs(x["h"] - y["c"]), abs(x["l"] - y["c"]))
                   for y, x in zip(daily[i - 15:i - 1], daily[i - 14:i])]
            atr = sum(trs) / len(trs)
            bars = by_day[d]
            orb = [x for x in bars if ts(x) < at(d, 9, 35)]
            if len(orb) < 3:
                continue
            v5 = sum(x["v"] for x in orb)
            avg5 = st.mean(first5_hist[-14:]) if len(first5_hist) >= 5 else None
            first5_hist.append(v5)
            rvol = v5 / avg5 if avg5 else None
            hi, lo = max(x["h"] for x in orb), min(x["l"] for x in orb)
            o, c = orb[0]["o"], orb[-1]["c"]
            side = "long" if c > o else ("short" if c < o else None)
            if side is None or rvol is None:
                continue
            idx = None
            for j, x in enumerate(bars):
                t = ts(x)
                if t < at(d, 9, 35):
                    continue
                if t >= at(d, 10, 30):
                    break
                if (side == "long" and x["h"] > hi) or (side == "short" and x["l"] < lo):
                    idx = j
                    break
            if idx is None:
                continue
            if side == "long":
                entry = hi + 0.01
                stop = max(lo, entry - 0.5 * atr)
            else:
                entry = lo - 0.01
                stop = min(hi, entry + 0.5 * atr)
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            r = simulate(bars, idx, entry, stop, side)
            cost_r = 2 * COST_EACH_WAY * entry / risk
            rows.append({"date": d.isoformat(), "symbol": sym, "side": side, "rvol": round(rvol, 2),
                         "entry_time": ts(bars[idx]).strftime("%H:%M"), "entry": round(entry, 2),
                         "stop": round(stop, 2), "R_before_costs": round(r, 3), "cost_R": round(cost_r, 3),
                         "R": round(r - cost_r, 3)})
            n += 1
        log.append(f"{sym}: {len(daily)} daily bars, {len(by_day)} days of minute bars, {n} breakout trades")

    def stats(sel):
        rs = [x["R"] for x in sel]
        if not rs:
            return {"trades": 0}
        sel = sorted(sel, key=lambda x: x["date"])
        h = len(sel) // 2
        half = lambda s: round(st.mean([x["R"] for x in s]), 3) if s else None
        se = st.stdev(rs) / len(rs) ** 0.5 if len(rs) > 1 else 0
        return {"trades": len(rs), "avg_R": round(st.mean(rs), 3),
                "range_95": f"{st.mean(rs) - 1.96 * se:+.3f} to {st.mean(rs) + 1.96 * se:+.3f}",
                "win_rate": round(sum(1 for x in rs if x > 0) / len(rs), 3),
                "half1": half(sel[:h]), "half2": half(sel[h:]),
                "avg_cost_R": round(st.mean([x["cost_R"] for x in sel]), 3)}

    longs = [x for x in rows if x["side"] == "long"]
    primary = [x for x in longs if x["rvol"] >= 2]
    p = stats(primary)
    passes = bool(p.get("trades", 0) >= 100 and p["avg_R"] >= 0.15 and p["half1"] >= 0.10 and p["half2"] >= 0.10)
    fu = stats([x for x in rows if x["side"] == "short" and x["rvol"] >= 2])
    fu_pass = bool(fu.get("trades", 0) >= 40 and fu["avg_R"] >= 0.2 and fu["half1"] >= 0.10 and fu["half2"] >= 0.10)
    lines = ["# Metals research run", "",
             f"Period {START} to {END}, SIP minute data, symbols {', '.join(SYMBOLS)}. Costs 0.03% each way.", "",
             "## Primary test (v2 rules: green first candle, RVOL >= 2, long only)",
             *[f"- {k}: {v}" for k, v in p.items()], f"- PASSES: {passes}", "",
             "## By fund (primary)",
             *[f"- {s}: {stats([x for x in primary if x['symbol'] == s])}" for s in SYMBOLS], "",
             "## Reported, not judged",
             f"- Long, no volume filter: {stats(longs)}",
             f"- Short on red first candle, RVOL >= 2: {stats([x for x in rows if x['side'] == 'short' and x['rvol'] >= 2])}",
             f"- Short, no volume filter: {stats([x for x in rows if x['side'] == 'short'])}", "",
             "## Follow-up pass line (set Dec 8, 2026 before this run): short on red first candle, RVOL >= 2",
             f"- {fu}", f"- PASSES (>= +0.2R after costs over 40+ trades, >= +0.1R in each half): {fu_pass}", "",
             "## Data", *[f"- {x}" for x in log]]
    OUT.mkdir(exist_ok=True)
    (OUT / f"metals{TAG}_summary.md").write_text("\n".join(lines) + "\n")
    with (OUT / f"metals{TAG}_trades.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["date"])
        w.writeheader()
        w.writerows(rows)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
