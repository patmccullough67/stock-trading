"""
Backtester for the v1 Gap-and-Go bot (bot.py). Read-only: uses Alpaca market data, places no orders.

It replays bot.py's rules minute by minute over past trading days, with the same money rules
($2,000 start, 0.5% risk per trade, 50% position cap, 2 trades a day, one position at a time,
1.5% daily loss limit, risk halved in a 10% drawdown), and then stress-tests them.

Two steps:
  python backtest.py fetch    downloads past data into backtest/data/events.json.gz (needs Alpaca keys)
  python backtest.py report   replays the rules and writes backtest/report.md plus CSVs (no keys needed)

How the past is rebuilt
  - Every US stock (active and delisted, so failed companies are included) gets daily bars.
  - On each day, stocks that opened 5%+ above the prior close are short-listed, and their 1-minute
    bars for the whole session are downloaded (SIP feed, raw prices, so the $2-$20 filter uses the
    price the bot would really have seen, even for stocks that later reverse split).
  - At 9:35 the scan is rebuilt like the live one: % change vs prior close and price at 9:35,
    then the top 5 that pass the filters.

Fill assumptions (the report shows how much they matter)
  - Entry: when a 1-minute bar trades above the opening-range high, buy at that high + 1 cent,
    or at the bar's open if it opened above it, plus slippage.
  - Stop: at the stop price, or at the bar's open if it gapped through, minus slippage.
  - If a stop and a target are both touched in the same minute, the stop is assumed first.
  - Slippage is a % of price on each side (buy and sell), covering spread and late fills.
"""

import csv
import gzip
import json
import math
import os
import random
import statistics as st
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DATA_URL = "https://data.alpaca.markets"
PAPER_URL = "https://paper-api.alpaca.markets"   # only used to list symbols; never for orders
HERE = Path(__file__).resolve().parent
OUT = HERE / "backtest"
CACHE = OUT / "data" / "events.json.gz"

START = date.fromisoformat(os.environ.get("BACKTEST_START", "2023-12-01"))
END = date.fromisoformat(os.environ.get("BACKTEST_END", "2026-12-04"))
PREFILTER_GAP = 0.05          # open vs prior close, to short-list a day's stocks
PREFILTER_TOP = 40            # biggest gaps kept per day before the 9:35 check
KEEP_MIN_PCT, KEEP_MIN_PX, KEEP_MAX_PX = 4.0, 1.0, 60.0   # stored if wide enough for any test

# bot.py's ORIGINAL settings (widest stop 10%; the live bot now uses 7.5%), times in minutes after 9:30 ET
BASE = dict(
    min_price=2.0, max_price=20.0, min_gap=10.0, watchlist=5,
    or_min=5, entry_end=60, exit_min=120,           # range 9:30-9:35, entries to 10:30, exit 11:30
    min_stop=0.01, max_stop=0.10, reward_r=2.0,
    risk_pct=0.005, max_pos=0.50, max_trades=2, daily_loss=0.015, dd_halve=0.10,
    slip=0.002, start_equity=2000.0,
)
COST_LEVELS = [("No costs (perfect fills)", 0.0), ("Realistic (0.2% each way)", 0.002),
               ("Harsh (0.5% each way)", 0.005)]
WINDOW_DAYS = 42              # about 2 months of trading days, the length of the live experiment


def hhmm(minutes):
    t = 9 * 60 + 30 + minutes
    return f"{t // 60}:{t % 60:02d}"


# ================================================================ fetch (needs keys)
HEADERS = {}
_last = [0.0]
LOG = []


def log(msg):
    line = f"{datetime.now(ET):%H:%M:%S} {msg}"
    print(line, flush=True)
    LOG.append(line)


def api(base, path, params=None):
    import requests
    for attempt in range(6):
        gap = time.time() - _last[0]
        if gap < 0.32:
            time.sleep(0.32 - gap)
        _last[0] = time.time()
        try:
            r = requests.get(base + path, headers=HEADERS, params=params, timeout=60)
        except requests.RequestException:
            time.sleep(5)
            continue
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{path} -> {r.status_code}: {r.text[:200]}")
        return r.json()
    raise RuntimeError(f"{path}: too many retries")


def bars(symbols, timeframe, start, end, adjustment):
    out, token = {}, None
    while True:
        p = {"symbols": ",".join(symbols), "timeframe": timeframe, "feed": "sip", "limit": 10000,
             "adjustment": adjustment, "start": start.isoformat(), "end": end.isoformat()}
        if token:
            p["page_token"] = token
        d = api(DATA_URL, "/v2/stocks/bars", p)
        for s, bs in (d.get("bars") or {}).items():
            out.setdefault(s, []).extend(bs)
        token = d.get("next_page_token")
        if not token:
            return out


def to_et(b):
    return datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def fetch():
    global HEADERS
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Missing APCA_API_KEY_ID / APCA_API_SECRET_KEY")
    HEADERS = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    t0 = time.time()
    log(f"Fetching {START} to {END}")

    assets = api(PAPER_URL, "/v2/assets", {"asset_class": "us_equity", "status": "all"})
    syms = sorted({a["symbol"] for a in assets
                   if a.get("exchange") in ("NASDAQ", "NYSE", "AMEX", "ARCA", "BATS")
                   and a["symbol"].isalpha() and len(a["symbol"]) <= 5})
    log(f"Universe: {len(syms)} symbols (active and delisted)")

    # 1. daily bars (split-adjusted, so a split never looks like a gap)
    gaps = defaultdict(list)
    s0, e0 = at(START - timedelta(days=10), 0, 0), at(END, 23, 59)
    for i in range(0, len(syms), 100):
        try:
            daily = bars(syms[i:i + 100], "1Day", s0, e0, "split")
        except RuntimeError as e:
            log(f"daily bars error at {i}: {e}")
            continue
        for s, bs in daily.items():
            for prev, b in zip(bs, bs[1:]):
                d = to_et(b).date()
                if START <= d <= END and prev["c"] > 0:
                    g = b["o"] / prev["c"] - 1
                    if g >= PREFILTER_GAP and b["v"] > 0:
                        gaps[d].append((g, s, prev["c"], b["o"]))
        if i % 2000 == 0:
            log(f"  daily bars {min(i + 100, len(syms))}/{len(syms)}, {int(time.time() - t0)}s")

    # 2. one-minute bars (raw prices) for the short-list of each day
    days = []
    for n, d in enumerate(sorted(gaps)):
        short = sorted(gaps[d], reverse=True)[:PREFILTER_TOP]
        try:
            mins = bars([s for _, s, _, _ in short], "1Min", at(d, 9, 30), at(d, 16, 0), "raw")
        except RuntimeError as e:
            log(f"minute bars error {d}: {e}")
            continue
        stocks = []
        for g, s, adj_prev, adj_open in short:
            mb = []
            for b in mins.get(s, []):
                m = int((to_et(b) - at(d, 9, 30)).total_seconds() // 60)
                if 0 <= m < 390:
                    mb.append([m, round(b["o"], 4), round(b["h"], 4), round(b["l"], 4), round(b["c"], 4)])
            pre = [b for b in mb if b[0] < 5]
            if not pre:
                continue
            raw_open, px935 = pre[0][1], pre[-1][4]
            # % change at 9:35 vs prior close = open gap x move since the open (split-safe)
            pct = ((adj_open / adj_prev) * (px935 / raw_open) - 1) * 100
            if pct >= KEEP_MIN_PCT and KEEP_MIN_PX <= px935 <= KEEP_MAX_PX:
                stocks.append({"sym": s, "pct": round(pct, 2), "px": px935, "bars": mb})
        days.append({"date": d.isoformat(), "stocks": stocks})
        if n % 100 == 0:
            log(f"  minute bars: day {n + 1}/{len(gaps)} ({d}), {int(time.time() - t0)}s")

    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(CACHE, "wt") as fh:
        json.dump({"start": START.isoformat(), "end": END.isoformat(), "days": days}, fh, separators=(",", ":"))
    log(f"Saved {len(days)} days, {sum(len(d['stocks']) for d in days)} stock-days, "
        f"{int((time.time() - t0) / 60)} min")
    OUT.mkdir(exist_ok=True)
    (OUT / "fetch_log.txt").write_text("\n".join(LOG) + "\n")


# ================================================================ simulator (offline)
def load():
    with gzip.open(CACHE, "rt") as fh:
        data = json.load(fh)
    for d in data["days"]:
        for s in d["stocks"]:
            s["by_min"] = {b[0]: b for b in s["bars"]}
    return data


def simulate(days, p):
    """Replay bot.py's rules. Returns (trades, daily) lists."""
    eq = peak = p["start_equity"]
    trades, daily = [], []
    slip = p["slip"]
    for day in days:
        start_eq = eq
        risk_pct = p["risk_pct"] / 2 if eq < peak * (1 - p["dd_halve"]) else p["risk_pct"]
        scan_min = min(p["or_min"], 5)       # the scan runs when the range ends (9:35 live), never later
        scanned = []
        for s in day["stocks"]:
            px, chg = s["px"], s["pct"]
            if scan_min < 5:                   # rebuild the % change at an earlier scan, no peeking at 9:35
                early = [b for b in s["bars"] if b[0] < scan_min]
                if not early:
                    continue
                px = early[-1][4]
                chg = ((1 + s["pct"] / 100) * px / s["px"] - 1) * 100
            if p["min_price"] <= px <= p["max_price"] and chg >= p["min_gap"]:
                scanned.append((chg, s))
        picks = [s for _, s in sorted(scanned, key=lambda x: -x[0])][:p["watchlist"]]
        plans = []
        for s in picks:
            orb = [b for b in s["bars"] if b[0] < p["or_min"]]
            if not orb:
                continue
            hi, lo = max(b[2] for b in orb), min(b[3] for b in orb)
            if p["min_stop"] <= (hi - lo) / hi <= p["max_stop"]:
                plans.append((s, hi, lo))
        tried, n_trades, pos, halted = set(), 0, None, False
        last_close = {}
        for m in range(p["or_min"], 390):
            if pos is None and (m >= p["entry_end"] or n_trades >= p["max_trades"] or halted):
                break
            if pos is not None:
                s = pos["s"]
                b = s["by_min"].get(m)
                exit_px, why = None, None
                if m >= p["exit_min"]:
                    exit_px, why = (b[1] if b else last_close.get(s["sym"], pos["entry"])), "time"
                elif b:
                    if b[1] <= pos["stop"]:
                        exit_px, why = b[1], "stop"
                    elif b[3] <= pos["stop"]:
                        exit_px, why = pos["stop"], "stop"
                    elif pos["target"] and b[1] >= pos["target"]:
                        exit_px, why = b[1], "target"
                    elif pos["target"] and b[2] >= pos["target"]:
                        exit_px, why = pos["target"], "target"
                if b:
                    last_close[s["sym"]] = b[4]
                if exit_px is None and m == 389:
                    exit_px, why = last_close.get(s["sym"], pos["entry"]), "close"
                if exit_px is not None:
                    fill = exit_px * (1 - slip)
                    pnl = (fill - pos["fill"]) * pos["qty"]
                    eq += pnl
                    trades.append({"date": day["date"], "symbol": s["sym"], "gap_pct": s["pct"],
                                   "entry_time": hhmm(pos["m"]), "exit_time": hhmm(m), "exit_reason": why,
                                   "shares": pos["qty"], "entry": round(pos["fill"], 4), "exit": round(fill, 4),
                                   "pnl": round(pnl, 2), "R": round(pnl / pos["risk_dollars"], 3)})
                    pos = None
                    if eq - start_eq <= -p["daily_loss"] * start_eq:
                        halted = True
                continue
            # flat: look for a breakout, in watchlist order, like the live loop
            for s, hi, lo in plans:
                if s["sym"] in tried:
                    continue
                b = s["by_min"].get(m)
                if not b:
                    continue
                last_close[s["sym"]] = b[4]
                if b[2] <= hi:
                    continue
                tried.add(s["sym"])
                entry = max(hi + 0.01, b[1])
                fill = entry * (1 + slip)
                rps = fill - lo
                if rps <= 0 or rps / fill > p["max_stop"]:
                    continue                                    # ran too far past the range
                qty = math.floor(min(eq * risk_pct / rps, eq * p["max_pos"] / fill))
                if qty < 1:
                    continue
                target = entry + p["reward_r"] * (entry - lo) if p["reward_r"] else None
                pos = {"s": s, "m": m, "entry": entry, "fill": fill, "stop": lo, "target": target,
                       "qty": qty, "risk_dollars": qty * rps}
                n_trades += 1
                if b[4] <= lo:                                  # fell back through the stop in the same minute
                    pnl = (lo * (1 - slip) - fill) * qty
                    eq += pnl
                    trades.append({"date": day["date"], "symbol": s["sym"], "gap_pct": s["pct"],
                                   "entry_time": hhmm(m), "exit_time": hhmm(m), "exit_reason": "stop",
                                   "shares": qty, "entry": round(fill, 4), "exit": round(lo * (1 - slip), 4),
                                   "pnl": round(pnl, 2), "R": round(pnl / pos["risk_dollars"], 3)})
                    pos = None
                    if eq - start_eq <= -p["daily_loss"] * start_eq:
                        halted = True
                break
        peak = max(peak, eq)
        daily.append({"date": day["date"], "equity": round(eq, 2), "pnl": round(eq - start_eq, 2)})
    return trades, daily


def metrics(trades, daily, start_equity):
    n = len(trades)
    pnl = [t["pnl"] for t in trades]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    eq, peak, mdd = start_equity, start_equity, 0.0
    for d in daily:
        eq = d["equity"]
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    streak = worst = 0
    for x in pnl:
        streak = streak + 1 if x <= 0 else 0
        worst = max(worst, streak)
    end = daily[-1]["equity"] if daily else start_equity
    return {
        "trades": n,
        "win_rate": round(len(wins) / n, 3) if n else None,
        "avg_R": round(st.mean(t["R"] for t in trades), 3) if n else None,
        "total_pnl": round(end - start_equity, 2),
        "return_pct": round((end / start_equity - 1) * 100, 1),
        "max_drawdown_pct": round(mdd * 100, 1),
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "losing_streak": worst,
    }


def windows(daily, start_equity, length=WINDOW_DAYS, step=5):
    """Returns % for every ~2-month stretch (starting every week), like re-running the live experiment."""
    eqs = [start_equity] + [d["equity"] for d in daily]
    out = []
    for i in range(0, len(eqs) - length, step):
        out.append((eqs[i + length] / eqs[i] - 1) * 100)
    return out


def run(days, **changes):
    p = dict(BASE, **changes)
    t, d = simulate(days, p)
    return t, d, metrics(t, d, p["start_equity"])


# ================================================================ report
def pct(x):
    return "n/a" if x is None else f"{x * 100:.0f}%"


def row(label, m):
    pf = "n/a" if m["profit_factor"] is None else f"{m['profit_factor']:.2f}"
    ar = "n/a" if m["avg_R"] is None else f"{m['avg_R']:+.2f}"
    return (f"| {label} | {m['trades']} | {pct(m['win_rate'])} | {ar} | ${m['total_pnl']:+,.0f} "
            f"| {m['return_pct']:+.1f}% | {m['max_drawdown_pct']:.1f}% | {pf} |")


HEAD = ("| Version | Trades | Win rate | Avg R | Profit/loss on $2,000 | Return | Worst drop | Profit factor |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |")

SWEEPS = [
    ("Minimum gap at 9:35", "min_gap", [5, 7.5, 10, 15, 20, 30], lambda v: f"{v:g}%+"),
    ("Price range", ("min_price", "max_price"), [(1, 10), (2, 10), (2, 20), (5, 20), (2, 50), (5, 50)],
     lambda v: f"${v[0]}-${v[1]}"),
    ("Opening range length", "or_min", [1, 2, 5, 10, 15], lambda v: f"{v} min (to {hhmm(v)}, scan at {hhmm(min(v, 5))})"),
    ("Profit target", "reward_r", [1.0, 1.5, 2.0, 3.0, 5.0, 0], lambda v: f"{v:g}R" if v else "none (time exit only)"),
    ("Last entry time", "entry_end", [15, 30, 60, 90], lambda v: hhmm(v)),
    ("Time exit", "exit_min", [30, 60, 120, 210, 380], lambda v: hhmm(v)),
    ("Widest stop allowed", "max_stop", [0.05, 0.075, 0.10, 0.15, 0.20], lambda v: f"{v * 100:g}%"),
    ("Tightest stop allowed", "min_stop", [0.0, 0.01, 0.02, 0.03], lambda v: f"{v * 100:g}%"),
    ("Stocks on the watchlist", "watchlist", [1, 3, 5, 10], lambda v: str(v)),
    ("Trades per day", "max_trades", [1, 2, 3], lambda v: str(v)),
]

GRID = dict(min_gap=[5, 10, 15, 20], reward_r=[1.5, 2.0, 3.0, 0], entry_end=[15, 30, 60], exit_min=[60, 120, 380],
            max_stop=[0.05, 0.075, 0.10])

# changes that looked promising in the sweeps, re-checked period by period
CANDIDATES = [
    ("Today's rules", {}),
    ("No profit target (hold to 11:30 unless stopped)", {"reward_r": 0}),
    ("Widest stop 7.5% instead of 10%", {"max_stop": 0.075}),
    ("Both of the above", {"reward_r": 0, "max_stop": 0.075}),
    ("Both, and hold to 3:50 PM", {"reward_r": 0, "max_stop": 0.075, "exit_min": 380}),
    ("2-minute opening range (scan at 9:32)", {"or_min": 2}),
]


def write_csv(name, rows):
    if not rows:
        return
    with (OUT / name).open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def report():
    data = load()
    days = data["days"]
    if not days:
        sys.exit("No data. Run: python backtest.py fetch")
    L = []
    first, last = days[0]["date"], days[-1]["date"]
    L += ["# Backtest of the v1 Gap-and-Go bot", "",
          f"Replays bot.py's exact rules on every trading day from {first} to {last} "
          f"({len(days)} days with at least one 5%+ gapper), starting each test with $2,000. "
          "Generated by `python backtest.py report`.", ""]

    # 1. headline at three cost levels
    L += ["## 1. The bot as it is today, at three cost levels", "",
          "Costs are the spread and late fills you pay on the way in and out. Real small-cap gappers "
          "usually cost somewhere between the middle and bottom rows.", "", HEAD]
    base_runs = {}
    for label, slip in COST_LEVELS:
        t, d, m = run(days, slip=slip)
        base_runs[slip] = (t, d, m)
        L.append(row(label, m))
    t, d, m = base_runs[BASE["slip"]]
    write_csv("trades.csv", t)
    write_csv("equity.csv", d)
    reasons = defaultdict(int)
    for x in t:
        reasons[x["exit_reason"]] += 1
    L += ["", "How the realistic-cost trades ended: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) + ".", ""]

    # 2. by period
    L += ["## 2. Does it hold up in every period?", "",
          "Same rules, realistic costs, each half-year tested on its own (each starts again at $2,000).", "", HEAD]
    by_half = defaultdict(list)
    for dd in days:
        y, mo = int(dd["date"][:4]), int(dd["date"][5:7])
        by_half[f"{y} {'Jan-Jun' if mo <= 6 else 'Jul-Dec'}"].append(dd)
    for k in sorted(by_half, key=lambda s: (s[:4], s[5:] != "Jan-Jun")):
        if len(by_half[k]) < 60:
            continue                                    # skip a partial half-year at the start
        L.append(row(k, run(by_half[k])[2]))
    L.append("")

    # 3. two-month windows
    L += ["## 3. What a 2-month experiment could look like", "",
          f"Every {WINDOW_DAYS}-trading-day stretch in the history (one starting each week), realistic costs.", ""]
    for label, slip in COST_LEVELS:
        w = windows(base_runs[slip][1], BASE["start_equity"])
        if w:
            up = sum(1 for x in w if x > 0) / len(w)
            L.append(f"- {label}: made money in {up * 100:.0f}% of {len(w)} stretches. Typical result "
                     f"{st.median(w):+.1f}%, best {max(w):+.1f}%, worst {min(w):+.1f}%.")
    L.append("")

    # 4. one setting at a time
    L += ["## 4. Changing one setting at a time", "",
          "Realistic costs. **Bold** = today's setting. A robust rule should look similar for nearby settings; "
          "if only one exact number works, that is a warning sign of luck.", ""]
    sweep_rows = []
    for title, key, values, fmt in SWEEPS:
        L += [f"### {title}", "", HEAD]
        for v in values:
            ch = dict(zip(key, v)) if isinstance(key, tuple) else {key: v}
            m = run(days, **ch)[2]
            is_base = all(BASE[k] == x for k, x in ch.items())
            lab = f"**{fmt(v)}**" if is_base else fmt(v)
            L.append(row(lab, m))
            sweep_rows.append({"setting": title, "value": fmt(v), **m})
        L.append("")
    write_csv("sensitivity.csv", sweep_rows)

    # 5. walk-forward
    mid = len(days) // 2
    train, test = days[:mid], days[mid:]
    combos = [dict(zip(GRID, vals)) for vals in __import__("itertools").product(*GRID.values())]
    res = []
    for ch in combos:
        mt, mv = run(train, **ch)[2], run(test, **ch)[2]
        res.append((ch, mt, mv))
    res_ok = [r for r in res if r[1]["trades"] >= 40]
    best = max(res_ok, key=lambda r: r[1]["return_pct"])
    both = sum(1 for _, a, b in res if a["return_pct"] > 0 and b["return_pct"] > 0)
    tr_pos = sum(1 for _, a, _ in res if a["return_pct"] > 0)
    te_pos = sum(1 for _, _, b in res if b["return_pct"] > 0)

    def desc(ch):
        return (f"gap {ch['min_gap']}%+, target {ch['reward_r'] or 'none'}"
                f"{'R' if ch['reward_r'] else ''}, entries to {hhmm(ch['entry_end'])}, exit {hhmm(ch['exit_min'])}")
    L += ["## 5. Fair test: tune on the first half, check on the second", "",
          f"{len(combos)} combinations of gap, target, entry cut-off, exit time and widest stop were tried on "
          f"{train[0]['date']} to {train[-1]['date']}; the best one was then run, unchanged, on "
          f"{test[0]['date']} to {test[-1]['date']}, which it had never seen. Realistic costs.", "", HEAD,
          row(f"Best on first half ({desc(best[0])}, widest stop {best[0]['max_stop'] * 100:g}%): first half", best[1]),
          row("Same settings: second half (unseen)", best[2]),
          row("Today's settings: first half", run(train)[2]),
          row("Today's settings: second half", run(test)[2]), "",
          f"- Combinations profitable in the first half: {tr_pos} of {len(combos)}; in the second half: "
          f"{te_pos}; in both: {both}.", ""]
    write_csv("walk_forward.csv", [{**{k: v for k, v in ch.items()},
                                    **{f"first_{k}": v for k, v in a.items()},
                                    **{f"second_{k}": v for k, v in b.items()}} for ch, a, b in res])

    # 5b. promising changes, period by period and with harsh costs
    L += ["## 6. Promising changes, checked every way", "",
          "Each row: realistic costs unless it says harsh. Half-years start again at $2,000. "
          "\"Without the best 10\" removes the 10 biggest winning trades, to see if a few lucky trades carry it.", ""]
    halves_keys = [k for k in sorted(by_half, key=lambda s: (s[:4], s[5:] != "Jan-Jun")) if len(by_half[k]) >= 60]
    L += ["| Version | Trades | Avg R | Return | Worst drop | Harsh-cost return | Without the best 10 | "
          "Half-years up | 2-month stretches up |", "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    cand_rows = []
    for name, ch in CANDIDATES:
        tt, dd_, m = run(days, **ch)
        mh = run(days, **dict(ch, slip=0.005))[2]
        top = sorted((x["pnl"] for x in tt), reverse=True)[:10]
        without = (m["total_pnl"] - sum(top)) / BASE["start_equity"] * 100
        ups = sum(1 for k in halves_keys if run(by_half[k], **ch)[2]["return_pct"] > 0)
        w = windows(dd_, BASE["start_equity"])
        wup = sum(1 for x in w if x > 0) / len(w) * 100 if w else 0
        L.append(f"| {name} | {m['trades']} | {m['avg_R']:+.2f} | {m['return_pct']:+.1f}% | "
                 f"{m['max_drawdown_pct']:.1f}% | {mh['return_pct']:+.1f}% | {without:+.1f}% | "
                 f"{ups} of {len(halves_keys)} | {wup:.0f}% |")
        cand_rows.append({"version": name, **m, "harsh_return_pct": mh["return_pct"],
                          "without_best10_pct": round(without, 1), "half_years_up": ups,
                          "two_month_up_pct": round(wup)})
    write_csv("candidates.csv", cand_rows)
    L.append("")

    # 7. luck check: shuffle trade order
    L += ["## 7. Could the average be luck?", "",
          "Each version's realistic-cost trades were resampled 2,000 times. The range is where the average trade "
          "lands in 95% of cases. If it includes zero, the history can't tell a real edge from luck.", ""]
    random.seed(1)
    for name, ch in CANDIDATES:
        rs = [x["R"] for x in run(days, **ch)[0]]
        if rs:
            boot = sorted(st.mean(random.choices(rs, k=len(rs))) for _ in range(2000))
            L.append(f"- {name}: average {st.mean(rs):+.3f}R, range {boot[50]:+.3f}R to {boot[1949]:+.3f}R.")
    L.append("")

    L += ["## Limits of this test", "",
          "- 1-minute bars: what happened inside a minute is guessed (stop assumed before target).",
          "- The live scan uses Alpaca's top-movers list; here it is rebuilt from SIP prices at 9:35, so a few "
          "picks will differ. The live bot also reads prices from the thinner free IEX feed.",
          "- Stocks that gapped less than 5% at the open but were up 10%+ by 9:35 are missed.",
          "- No halts, short-sale or locate issues, or partial fills are modelled.", ""]
    (OUT / "report.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "fetch":
        try:
            fetch()
        except Exception as e:
            log(f"ERROR: {e}")
            OUT.mkdir(exist_ok=True)
            (OUT / "fetch_log.txt").write_text("\n".join(LOG) + "\n")
            raise
    elif cmd == "report":
        report()
    else:
        sys.exit(__doc__)
