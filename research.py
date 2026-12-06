"""
Research run: replays ~2 years of past market data to give an early read on three ideas.

  1. Second-break entry   (v2-style "stocks in play"): first break vs second break of the 5-minute high
  2. Catalyst clock       (v2-style): exit at each catalyst type's typical time-to-peak vs a fixed 3:50 PM exit
  3. Inverse v1           (v1-style gap-and-go): v1's simulated result and its opposite

Read-only: it uses Alpaca market data only and places no orders.
Run from GitHub Actions ("Research run" workflow). Writes CSVs and summary.md into research/.

Simplifications (also written into summary.md):
  - Fills at exact prices, no slippage; costs are shown separately as an assumption in R.
  - "Stocks in play" approximated: liquid stock (price >= $5, ATR >= $0.50, 20-day dollar volume >= $20M)
    gapping >= 3% at the open, first 5-minute volume >= 8% of its 20-day average daily volume
    (about 2x a normal first 5 minutes), first 5-minute candle green. Top 10 gaps per day.
  - Catalyst type from headline keywords (no AI), news from the prior close to 9:30 ET.
  - When a stop and a target are both touched inside the same minute, the stop is assumed first.
  - Includes delisted stocks where Alpaca still has their data, to limit survivorship bias.
"""

import csv
import os
import re
import statistics as st
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
DATA_URL = "https://data.alpaca.markets"
PAPER_URL = "https://paper-api.alpaca.markets"
OUT = Path(__file__).resolve().parent / "research"
START = date.fromisoformat(os.environ.get("RESEARCH_START", "2024-12-01"))
END = date.fromisoformat(os.environ.get("RESEARCH_END", "2026-11-30"))
MAX_EVENTS = int(os.environ.get("RESEARCH_MAX_EVENTS", "9000"))
FEED = "sip"
HEADERS = {}
_last_call = [0.0]
LOG = []


def log(msg):
    line = f"{datetime.now(ET):%H:%M:%S} {msg}"
    print(line, flush=True)
    LOG.append(line)


def api(base, path, params=None):
    for attempt in range(5):
        gap = time.time() - _last_call[0]
        if gap < 0.33:                      # stay under ~180 requests/minute
            time.sleep(0.33 - gap)
        _last_call[0] = time.time()
        try:
            r = requests.get(base + path, headers=HEADERS, params=params, timeout=30)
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


def bars(symbols, timeframe, start, end):
    global FEED
    out, token = {}, None
    while True:
        p = {"symbols": ",".join(symbols), "timeframe": timeframe, "feed": FEED, "limit": 10000,
             "adjustment": "split", "start": start.isoformat(), "end": end.isoformat()}
        if token:
            p["page_token"] = token
        try:
            d = api(DATA_URL, "/v2/stocks/bars", p)
        except RuntimeError as e:
            if FEED == "sip" and ("403" in str(e) or "subscription" in str(e).lower()):
                log("SIP data not allowed on this plan; switching to IEX")
                FEED = "iex"
                return bars(symbols, timeframe, start, end)
            raise
        for s, bs in (d.get("bars") or {}).items():
            out.setdefault(s, []).extend(bs)
        token = d.get("next_page_token")
        if not token:
            return out


def et(b):
    return datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


# ---------------------------------------------------------------- catalyst keywords
KEYWORDS = [
    ("offering", r"\b(offering|priced|pricing of|dilut|shelf|warrants?|at-the-market|registered direct)\b"),
    ("merger", r"\b(acquir|acquisition|merger|merge|buyout|takeover|to be acquired|tender offer)\b"),
    ("fda", r"\b(fda|approval|approved|phase [123i]+|clinical|trial|pdufa|clearance)\b"),
    ("earnings", r"\b(earnings|eps|quarter|q[1-4]\b|results|revenue|sales)\b"),
    ("guidance", r"\b(guidance|outlook|forecast|raises|lowers|reaffirms)\b"),
    ("contract", r"\b(contract|award|order|partnership|agreement|collaboration|deal)\b"),
    ("analyst", r"\b(upgrade|downgrade|price target|initiates|initiated|reiterat|outperform|overweight)\b"),
]


def catalyst_type(headlines):
    if not headlines:
        return "none"
    text = " ".join(headlines).lower()
    for name, pattern in KEYWORDS:
        if re.search(pattern, text):
            return name
    return "other"


def news_for(sym, d, prev_d):
    try:
        res = api(DATA_URL, "/v1beta1/news", {
            "symbols": sym, "start": at(prev_d, 16, 0).isoformat(), "end": at(d, 9, 30).isoformat(),
            "limit": 20, "sort": "desc", "include_content": "false"})
        return [n.get("headline", "") for n in res.get("news", [])]
    except RuntimeError:
        return None


# ---------------------------------------------------------------- universe and daily data
def universe():
    assets = api(PAPER_URL, "/v2/assets", {"asset_class": "us_equity", "status": "all"})
    keep = [a["symbol"] for a in assets
            if a.get("exchange") in ("NASDAQ", "NYSE", "AMEX", "ARCA", "BATS")
            and a["symbol"].isalpha() and len(a["symbol"]) <= 5]
    log(f"Universe: {len(keep)} symbols (active and delisted)")
    return sorted(set(keep))


def daily_history(symbols):
    start = at(START - timedelta(days=45), 0, 0)
    end = at(END, 23, 59)
    out = {}
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i + 100]
        try:
            out.update(bars(chunk, "1Day", start, end))
        except RuntimeError as e:
            log(f"daily bars error for chunk {i}: {e}")
        if i % 1000 == 0:
            log(f"  daily bars: {min(i + 100, len(symbols))}/{len(symbols)} symbols")
    return out


def find_events(daily):
    """Build v1-style and v2-style candidate days from daily bars (no look-ahead: open vs prior close)."""
    v1, v2 = defaultdict(list), defaultdict(list)
    for sym, bs in daily.items():
        for i in range(21, len(bs)):
            b, prev = bs[i], bs[i - 1]
            d = et(b).date()
            if d < START or d > END or prev["c"] <= 0:
                continue
            gap = (b["o"] - prev["c"]) / prev["c"]
            recent = bs[i - 20:i]
            avg_vol = sum(x["v"] for x in recent) / 20
            dollar = sum(x["c"] * x["v"] for x in recent) / 20
            trs = [max(x["h"] - x["l"], abs(x["h"] - y["c"]), abs(x["l"] - y["c"]))
                   for y, x in zip(bs[i - 15:i - 1], bs[i - 14:i])]
            atr = sum(trs) / len(trs)
            prev_day = et(prev).date()
            if 2 <= prev["c"] <= 20 and gap >= 0.10:
                v1[d].append((gap, sym, prev_day))
            if prev["c"] >= 5 and atr >= 0.5 and dollar >= 20_000_000 and abs(gap) >= 0.03:
                v2[d].append((abs(gap), sym, prev_day, atr, avg_vol))
    v1 = {d: sorted(x, reverse=True)[:5] for d, x in v1.items()}
    v2 = {d: sorted(x, reverse=True)[:10] for d, x in v2.items()}
    return v1, v2


def minute_bars(sym, d):
    got = bars([sym], "1Min", at(d, 9, 30), at(d, 16, 0)).get(sym, [])
    return [b for b in got if at(d, 9, 30) <= et(b) < at(d, 16, 0)]


# ---------------------------------------------------------------- simulations
def sim_long(mb, start_idx, entry, stop, target=None, exit_time=None):
    """R of a long from mb[start_idx]: stop first if touched, then target, else exit at exit_time/last bar."""
    risk = entry - stop
    if risk <= 0:
        return None, None
    last = None
    for b in mb[start_idx:]:
        if exit_time and et(b) >= exit_time:
            break
        if b["l"] <= stop:
            return -1.0, et(b)
        if target and b["h"] >= target:
            return round((target - entry) / risk, 3), et(b)
        last = b
    if last is None:
        return 0.0, None
    return round((last["c"] - entry) / risk, 3), et(last)


def v1_trade(mb, d):
    orb = [b for b in mb if et(b) < at(d, 9, 35)]
    if len(orb) < 3:
        return None
    hi, lo = max(b["h"] for b in orb), min(b["l"] for b in orb)
    if not (0.01 <= (hi - lo) / hi <= 0.10):
        return None
    for i, b in enumerate(mb):
        t = et(b)
        if t < at(d, 9, 35):
            continue
        if t >= at(d, 10, 30):
            return None
        if b["h"] > hi:
            entry = hi + 0.01
            if (entry - lo) / entry > 0.10:
                return None
            r, _ = sim_long(mb, i + 1, entry, lo, target=entry + 2 * (entry - lo), exit_time=at(d, 11, 30))
            return {"entry_time": t.strftime("%H:%M"), "R": r}
    return None


def v2_study(mb, d, atr, avg_vol):
    """Return a row for a v2-style stock in play, or None if it fails the in-play filters."""
    orb = [b for b in mb if et(b) < at(d, 9, 35)]
    if len(orb) < 3:
        return None
    first5_vol = sum(b["v"] for b in orb)
    if first5_vol < 0.08 * avg_vol or orb[-1]["c"] <= orb[0]["o"]:
        return None
    hi, lo = max(b["h"] for b in orb), min(b["l"] for b in orb)
    row = {"or_high": hi, "or_low": lo, "first_break": "", "first_R": "", "time_to_peak_min": "",
           "failed_15m": "", "second_break": "", "second_R": ""}
    first = next((i for i, b in enumerate(mb) if at(d, 9, 35) <= et(b) < at(d, 10, 30) and b["h"] > hi), None)
    if first is None:
        return row
    entry = hi + 0.01
    stop = max(lo, entry - 0.5 * atr)
    r1, exit_t = sim_long(mb, first + 1, entry, stop, exit_time=at(d, 15, 50))
    row["first_break"], row["first_R"] = et(mb[first]).strftime("%H:%M"), r1
    # minutes from entry to the highest high before the exit
    path = [b for b in mb[first:] if et(b) < (exit_t or at(d, 15, 50)) or b is mb[first]]
    if path:
        peak = max(path, key=lambda b: b["h"])
        row["time_to_peak_min"] = int((et(peak) - et(mb[first])).total_seconds() // 60)
    window = mb[first + 1:first + 16]
    failed = any(b["c"] < hi for b in window)
    row["failed_15m"] = failed
    if failed:
        fail_idx = next(i for i in range(first + 1, min(len(mb), first + 16)) if mb[i]["c"] < hi)
        second = next((i for i in range(fail_idx + 1, len(mb)) if et(mb[i]) < at(d, 12, 0) and mb[i]["c"] > hi), None)
        if second is not None and second + 1 < len(mb):
            e2 = mb[second]["c"]
            r2, _ = sim_long(mb, second + 1, e2, max(lo, e2 - 0.5 * atr), exit_time=at(d, 15, 50))
            row["second_break"], row["second_R"] = et(mb[second]).strftime("%H:%M"), r2
    row["_mb"], row["_first"], row["_entry"], row["_stop"] = mb[first:], 0, entry, stop
    return row


# ---------------------------------------------------------------- analysis helpers
def mean(xs):
    return round(sum(xs) / len(xs), 3) if xs else None


def halves(rows):
    rows = sorted(rows, key=lambda r: r["date"])
    mid = len(rows) // 2
    return rows[:mid], rows[mid:]


def write_csv(name, rows, cols):
    OUT.mkdir(exist_ok=True)
    with (OUT / name).open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    global HEADERS
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Missing Alpaca keys")
    HEADERS = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    t0 = time.time()
    log(f"Research run {START} to {END}")

    syms = universe()
    daily = daily_history(syms)
    v1_days, v2_days = find_events(daily)
    log(f"Candidate days: v1 {sum(len(x) for x in v1_days.values())}, v2 {sum(len(x) for x in v2_days.values())}")

    v1_rows, v2_rows, done = [], [], 0
    for d in sorted(set(v1_days) | set(v2_days)):
        for gap, sym, prev_d in v1_days.get(d, []):
            if done >= MAX_EVENTS:
                break
            try:
                mb = minute_bars(sym, d)
            except RuntimeError as e:
                log(f"bars error {sym} {d}: {e}")
                continue
            done += 1
            t = v1_trade(mb, d)
            if t:
                v1_rows.append({"date": d.isoformat(), "symbol": sym, "gap_pct": round(gap * 100, 1), **t})
        for agap, sym, prev_d, atr, avg_vol in v2_days.get(d, []):
            if done >= MAX_EVENTS:
                break
            try:
                mb = minute_bars(sym, d)
            except RuntimeError as e:
                log(f"bars error {sym} {d}: {e}")
                continue
            done += 1
            row = v2_study(mb, d, atr, avg_vol)
            if row is None:
                continue
            heads = news_for(sym, d, prev_d) if row["first_break"] else []
            row.update({"date": d.isoformat(), "symbol": sym, "gap_pct": round(agap * 100, 1),
                        "atr": round(atr, 3), "catalyst": catalyst_type(heads) if heads is not None else "unknown"})
            v2_rows.append(row)
        if done and done % 500 == 0:
            log(f"  {done} event-days processed, {int(time.time() - t0)}s")
        if done >= MAX_EVENTS:
            log(f"Reached the {MAX_EVENTS}-event cap; stopping early at {d}")
            break

    # ---------------- 1. second break
    traded = [r for r in v2_rows if r["first_R"] != "" and r["first_R"] is not None]
    pairs = [r for r in traded if r["second_R"] not in ("", None)]
    first_all = [r["first_R"] for r in traded]
    fail_rate = mean([1.0 if r["failed_15m"] else 0.0 for r in traded])
    h1, h2 = halves(pairs)
    sb = {
        "stocks_in_play": len(v2_rows), "first_break_trades": len(traded),
        "first_break_avg_R": mean(first_all), "failed_within_15m_rate": fail_rate,
        "second_break_cases": len(pairs),
        "first_R_on_those": mean([r["first_R"] for r in pairs]),
        "second_R_on_those": mean([r["second_R"] for r in pairs]),
        "half1_diff": (mean([r["second_R"] - r["first_R"] for r in h1]) if h1 else None),
        "half2_diff": (mean([r["second_R"] - r["first_R"] for r in h2]) if h2 else None),
    }
    sb["passes"] = bool(len(pairs) >= 50 and sb["half1_diff"] is not None and sb["half2_diff"] is not None
                        and sb["half1_diff"] >= 0.15 and sb["half2_diff"] >= 0.15)

    # ---------------- 2. catalyst clock (learn on first half of trades, test on second half)
    train, test = halves(traded)
    clock = {}
    for c in sorted({r["catalyst"] for r in train}):
        ts = [r["time_to_peak_min"] for r in train if r["catalyst"] == c and r["time_to_peak_min"] != ""]
        if len(ts) >= 10:
            clock[c] = int(st.median(ts))
    base_R, clock_R, by_type = [], [], defaultdict(list)
    for r in test:
        base_R.append(r["first_R"])
        minutes = clock.get(r["catalyst"])
        if minutes is None:
            clock_R.append(r["first_R"])
            continue
        exit_t = et(r["_mb"][r["_first"]]) + timedelta(minutes=max(1, minutes))
        rr, _ = sim_long(r["_mb"], r["_first"] + 1, r["_entry"], r["_stop"],
                         exit_time=min(exit_t, at(datetime.fromisoformat(r["date"]).date(), 15, 50)))
        rr = rr if rr is not None else r["first_R"]
        clock_R.append(rr)
        by_type[r["catalyst"]].append((r["first_R"], rr))
    cc = {"learned_minutes_by_type": clock, "test_trades": len(test),
          "fixed_exit_avg_R": mean(base_R), "clock_exit_avg_R": mean(clock_R)}
    cc["improvement_R"] = (round(cc["clock_exit_avg_R"] - cc["fixed_exit_avg_R"], 3)
                           if base_R and clock_R else None)
    cc["passes"] = bool(cc["improvement_R"] is not None and cc["improvement_R"] >= 0.10)

    # ---------------- 3. v1 and its inverse
    v1R = [r["R"] for r in v1_rows if r["R"] is not None]
    v1 = {"v1_trades": len(v1R), "v1_avg_R_before_costs": mean(v1R),
          "v1_win_rate": mean([1.0 if x > 0 else 0.0 for x in v1R]),
          "inverse_avg_R_after_0.1R_costs": round(-mean(v1R) - 0.1, 3) if v1R else None,
          "inverse_avg_R_after_0.2R_costs": round(-mean(v1R) - 0.2, 3) if v1R else None}
    v1["passes_inverse"] = bool(len(v1R) >= 100 and v1["v1_avg_R_before_costs"] is not None
                                and v1["v1_avg_R_before_costs"] - 0.1 <= -0.25)

    # ---------------- write outputs
    write_csv("v2_stocks_in_play.csv", v2_rows, ["date", "symbol", "gap_pct", "atr", "catalyst", "or_high", "or_low",
              "first_break", "first_R", "time_to_peak_min", "failed_15m", "second_break", "second_R"])
    write_csv("v1_trades.csv", v1_rows, ["date", "symbol", "gap_pct", "entry_time", "R"])
    by_cat = {c: {"n": len(v), "fixed": mean([a for a, _ in v]), "clock": mean([b for _, b in v])} for c, v in by_type.items()}
    lines = [
        "# Research run results", "",
        f"Period: {START} to {END}. Data feed: {FEED.upper()}. Event-days processed: {done}. "
        f"Runtime: {int((time.time() - t0) / 60)} min.", "",
        "## 1. Second-break entry", *[f"- {k}: {v}" for k, v in sb.items()], "",
        "## 2. Catalyst clock", *[f"- {k}: {v}" for k, v in cc.items()],
        *[f"  - {c}: {v}" for c, v in sorted(by_cat.items())], "",
        "## 3. v1 gap-and-go and its inverse", *[f"- {k}: {v}" for k, v in v1.items()], "",
        "## Simplifications",
        "- Exact fills, no slippage; costs shown as assumptions in R.",
        "- Stocks in play approximated from daily data plus first-5-minute volume; catalyst type from headline keywords.",
        "- Stop assumed first when stop and target fall in the same minute.",
        "- Delisted stocks included where Alpaca still has data.",
    ]
    OUT.mkdir(exist_ok=True)
    (OUT / "summary.md").write_text("\n".join(lines) + "\n")
    (OUT / "run_log.txt").write_text("\n".join(LOG) + "\n")
    log("Done.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        OUT.mkdir(exist_ok=True)
        (OUT / "run_log.txt").write_text("\n".join(LOG) + "\n")
        raise
