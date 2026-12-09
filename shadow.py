"""
Shadow logging: records extra evidence next to each bot's trades WITHOUT changing them.

What it logs (all in the bot's own log folder):
  shadow_news_all.csv (from Dec 10; shadow_news.csv before) news + SEC filings from 5 free sources
  shadow_news.csv    For every watchlist stock: how many news headlines appeared since the
                     previous close (up to 9:35 ET), an AI grade of the news (real catalyst vs hype),
                     the catalyst type, expected direction, confidence, and whether the stock was
                     shortable that morning. Headline text itself is not stored.
  shadow_breaks.csv  (v2) For every watchlist stock: when the first breakout of the 5-minute high
                     came, what it would have earned held to 3:50 PM, whether it failed within
                     15 minutes, and what a second-break entry would have earned instead.

The inverse of each v1 trade needs no extra logging: it is the negative of v1's trade P&L
minus a second round of costs, worked out at review time from trades.csv plus the
shortable column here.

  shadow_overnight.csv  For every watchlist stock: what it did in after-hours (4-8 PM), in the new
                     overnight session (9 PM-4 AM, Nasdaq / NYSE Arca, from Dec 6, 2026) and
                     pre-market (4-9:30 AM), then how it moved from the 9:30 open to 11:00 AM.
                     Logged after the bot's trading is done, so the free data is >15 min old.
  shadow_metals.csv  (v2 close job) Every trading day, for 9 precious-metal funds (GLD, SLV, SIVR,
                     GDX, GDXJ, SIL, SILJ, PPLT, PALL): first 5-minute candle colour and volume vs
                     normal, overnight gap, and what the metals SHORT rule (red first candle, volume
                     >= 2x normal, short the break of the 5-minute low 9:35-10:30, stop at the
                     5-minute high but no more than 0.5 x ATR away, hold to 3:50 PM) would have
                     earned, plus the mirror-image long. No orders.
  shadow_fade.csv    (v1) For every v1 watchlist stock: what a SHORT would have earned if it broke
                     below its 5-minute opening-range low between 9:35 and 10:30 ET (the mirror
                     image of v1's long): stop at the range high, target 2R, out by 11:30 ET.
                     Also records whether the stock was shortable / easy to borrow and whether the
                     short-sale restriction (stock down 10%+ from prior close) was in force.

Every function catches its own errors, so shadow logging can never stop a bot or alter a trade.
"""

import csv
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
DATA_URL = "https://data.alpaca.markets"
PAPER_URL = "https://paper-api.alpaca.markets"
AI_MODEL = "claude-haiku-5-5"
CATALYSTS = ["earnings", "guidance", "fda", "contract", "merger", "offering", "analyst",
             "product", "legal", "macro", "hype", "other", "none"]


def _append(path, row, header):
    path.parent.mkdir(exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(header)
        w.writerow(row)


def _at(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=ET)


def _prev_weekday(day):
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _get(url, headers, params):
    r = requests.get(url, headers=headers, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def news_window(day):
    """From the close two trading days back up to 9:35 ET today (only news the bot could have seen)."""
    return _at(_prev_weekday(_prev_weekday(day)), 16, 0), _at(day, 9, 35)


def ai_grade(sym, items, log=print):
    """Ask Claude to grade the news. Returns a dict, or None if no key or no news."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not items:
        return None
    lines = "\n".join(f"- [{n.get('source', '')}] {n.get('headline', '')} | {(n.get('summary') or '')[:300]}"
                      for n in items[:12])
    prompt = (
        f"You are grading pre-market news for the stock {sym}, which is moving at today's open.\n"
        f"Headlines, press releases and SEC filings since two closes ago:\n{lines}\n\n"
        "An offering, warrant or shelf filing (424B, S-1, S-3, F-1, F-3) usually means the company is selling "
        "new shares, which tends to push the price down.\n"
        "Reply with ONLY a JSON object, no other text, with these keys:\n"
        '  "grade": "real" if a concrete, material catalyst explains a big move, "hype" if the news is '
        'promotional, vague, recycled or immaterial, or "none" if nothing here explains a move;\n'
        f'  "catalyst": one of {json.dumps(CATALYSTS)};\n'
        '  "direction": "up", "down" or "neutral" (the likely effect on the stock price);\n'
        '  "confidence": an integer from 1 (low) to 5 (high);\n'
        '  "reason": at most 15 words.'
    )
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=60, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": AI_MODEL, "max_tokens": 2000,
              "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    body = r.json()
    text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
    text = re.sub(r"```(?:json)?", "", text)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        out = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        out = None
    if not isinstance(out, dict) or "grade" not in out:
        log(f"shadow: AI reply for {sym} not readable (stop={body.get('stop_reason')}, "
            f"{len(text)} chars, starts {text[:60]!r})")
        return {"grade": "unreadable", "catalyst": "", "direction": "", "confidence": "", "reason": ""}
    return {
        "grade": str(out.get("grade", ""))[:10],
        "catalyst": out.get("catalyst") if out.get("catalyst") in CATALYSTS else "other",
        "direction": str(out.get("direction", ""))[:10],
        "confidence": out.get("confidence", ""),
        "reason": str(out.get("reason", ""))[:120].replace("\n", " "),
    }


def log_news(bot, symbols, day, log_dir, headers, log=print):
    """Gather free news and filings for each watchlist symbol, grade them, append to shadow_news_all.csv.
    Stores counts, filing form types and the AI grade only, never headline text."""
    import news_sources
    header = ["date", "bot", "symbol", "headlines", "alpaca", "sec", "yahoo", "google", "wires",
              "sec_forms", "offering_filing", "ai_grade", "catalyst", "direction", "confidence", "reason",
              "shortable", "borrow_status", "source_errors"]
    start, end = news_window(day)
    graded = 0
    for sym in symbols:
        items, counts, forms, errors = news_sources.gather(sym, start, end, headers, DATA_URL, log)
        try:
            g = ai_grade(sym, items, log) or {}
            if g.get("grade") and g["grade"] != "unreadable":
                graded += 1
        except Exception as e:
            log(f"shadow: AI grade error for {sym}: {type(e).__name__} {str(e)[:80]}")
            g = {}
        try:
            a = _get(f"{PAPER_URL}/v2/assets/{sym}", headers, {})
            shortable, borrow = a.get("shortable", ""), a.get("borrow_status", a.get("easy_to_borrow", ""))
        except Exception:
            shortable, borrow = "", ""
        _append(log_dir / "shadow_news_all.csv",
                [day.strftime("%Y-%m-%d"), bot, sym, len(items), counts.get("alpaca", 0), counts.get("sec", 0),
                 counts.get("yahoo", 0), counts.get("google", 0), counts.get("wires", 0), ";".join(forms),
                 news_sources.is_offering(forms), g.get("grade", ""), g.get("catalyst", ""),
                 g.get("direction", ""), g.get("confidence", ""), g.get("reason", ""), shortable, borrow,
                 ";".join(f"{k}:{v}" for k, v in errors.items())], header)
    log(f"shadow: news logged for {len(symbols)} symbol(s) from 5 free sources, {graded} AI-graded")


def save_watchlist(plans, day, log_dir):
    for sym, p in plans.items():
        _append(log_dir / "watchlist.csv",
                [day.strftime("%Y-%m-%d"), sym, p["hi"], p["lo"], round(p["atr"], 4), round(p["rvol"], 2)],
                ["date", "symbol", "or_high", "or_low", "atr", "rvol"])


def _sim_long(bars, start_idx, entry, stop):
    """R-multiple of a long from bar start_idx, stopped at `stop`, else exited at the last close."""
    risk = entry - stop
    if risk <= 0:
        return None
    for b in bars[start_idx:]:
        if b["l"] <= stop:
            return -1.0
    return round((bars[-1]["c"] - entry) / risk, 2)


def breakout_study(day, log_dir, headers, max_stop_atr=0.5, fail_window=15, log=print):
    """For each v2 watchlist stock today, compare a first-break entry with a second-break entry."""
    f = log_dir / "watchlist.csv"
    if not f.exists():
        return
    with f.open() as fh:
        rows = [r for r in csv.DictReader(fh) if r["date"] == day.strftime("%Y-%m-%d")]
    header = ["date", "symbol", "first_break", "first_break_R", "failed_within_15m",
              "second_break", "second_break_R"]
    for r in rows:
        sym, hi, lo, atr = r["symbol"], float(r["or_high"]), float(r["or_low"]), float(r["atr"])
        try:
            d = _get(f"{DATA_URL}/v2/stocks/bars", headers, {
                "symbols": sym, "timeframe": "1Min", "feed": "iex", "limit": 10000,
                "start": _at(day, 9, 35).isoformat(), "end": _at(day, 15, 50).isoformat()})
            bars = (d.get("bars") or {}).get(sym) or []
        except Exception as e:
            log(f"shadow: bars error for {sym}: {e}")
            continue
        first = next((i for i, b in enumerate(bars) if b["h"] > hi), None)
        first_R = second = second_R = ""
        failed = ""
        if first is not None:
            entry = hi + 0.01
            stop = max(lo, entry - max_stop_atr * atr)
            first_R = _sim_long(bars, first, entry, stop)
            window = bars[first + 1:first + 1 + fail_window]
            failed = any(b["c"] < hi for b in window)
            if failed:
                fail_idx = next(i for i in range(first + 1, min(len(bars), first + 1 + fail_window))
                                if bars[i]["c"] < hi)
                second = next((i for i in range(fail_idx + 1, len(bars)) if bars[i]["c"] > hi), None)
                if second is not None:
                    e2 = bars[second]["c"]
                    s2 = max(lo, e2 - max_stop_atr * atr)
                    second_R = _sim_long(bars, second + 1, e2, s2) if second + 1 < len(bars) else ""
        t = lambda i: (datetime.fromisoformat(bars[i]["t"].replace("Z", "+00:00")).astimezone(ET).strftime("%H:%M")
                       if isinstance(i, int) else "")
        _append(log_dir / "shadow_breaks.csv",
                [day.strftime("%Y-%m-%d"), sym, t(first), first_R, failed, t(second) if second != "" else "", second_R],
                header)
    log(f"shadow: breakout study logged for {len(rows)} symbol(s)")


def _ts(b):
    return datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)


def _pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else ""


def log_overnight(bot, symbols, day, log_dir, headers, log=print):
    """Record each watchlist stock's after-hours, overnight and pre-market trading, then its first 90 minutes."""
    header = ["date", "bot", "symbol", "prev_close", "avg_daily_vol", "after_hours_vol", "overnight_vol",
              "overnight_vol_pct_of_avg", "overnight_high", "overnight_low", "overnight_last",
              "overnight_move_pct", "premarket_vol", "open", "gap_pct", "gap_share_done_overnight",
              "open_vs_overnight_high_pct", "open_to_1100_pct", "high_to_1100_pct"]
    prev = _prev_weekday(day)
    done = 0
    for sym in dict.fromkeys(symbols):
        try:
            daily = (_get(f"{DATA_URL}/v2/stocks/bars", headers, {
                "symbols": sym, "timeframe": "1Day", "feed": "sip", "limit": 100,
                "start": _at(day - timedelta(days=45), 0, 0).isoformat(),
                "end": _at(prev, 23, 0).isoformat()}).get("bars") or {}).get(sym) or []
            mins = (_get(f"{DATA_URL}/v2/stocks/bars", headers, {
                "symbols": sym, "timeframe": "1Min", "feed": "sip", "limit": 10000,
                "start": _at(prev, 16, 0).isoformat(), "end": _at(day, 11, 0).isoformat()}).get("bars") or {}).get(sym) or []
        except Exception as e:
            log(f"shadow: overnight data error for {sym}: {e}")
            continue
        if not daily:
            continue
        prev_close = daily[-1]["c"]
        recent = daily[-20:]
        avg_vol = sum(b["v"] for b in recent) / len(recent)
        night_start = _at(day - timedelta(days=1), 21, 0)

        def window(a, b):
            return [x for x in mins if a <= _ts(x) < b]

        ah = window(_at(prev, 16, 0), _at(prev, 20, 0))
        night = window(night_start, _at(day, 4, 0))
        pre = window(_at(day, 4, 0), _at(day, 9, 30))
        session = window(_at(day, 9, 30), _at(day, 11, 0))
        n_vol = sum(b["v"] for b in night)
        n_hi = max((b["h"] for b in night), default="")
        n_lo = min((b["l"] for b in night), default="")
        n_last = night[-1]["c"] if night else ""
        opn = session[0]["o"] if session else ""
        gap = _pct(opn, prev_close)
        n_move = _pct(n_last, prev_close)
        share = round(n_move / gap, 2) if n_move != "" and gap not in ("", 0) else ""
        _append(log_dir / "shadow_overnight.csv", [
            day.strftime("%Y-%m-%d"), bot, sym, prev_close, int(avg_vol), int(sum(b["v"] for b in ah)), int(n_vol),
            round(n_vol / avg_vol * 100, 2) if avg_vol else "", n_hi, n_lo, n_last, n_move,
            int(sum(b["v"] for b in pre)), opn, gap, share, _pct(opn, n_hi),
            _pct(session[-1]["c"], opn) if session else "",
            _pct(max(b["h"] for b in session), opn) if session else ""], header)
        done += 1
    log(f"shadow: overnight session logged for {done} symbol(s)")


def log_fade(symbols, day, log_dir, headers, min_stop=0.01, max_stop=0.075, log=print):
    """Simulate a short on each v1 watchlist stock when it breaks its opening-range low. No orders."""
    header = ["date", "symbol", "prev_close", "or_high", "or_low", "range_pct", "entry_time", "entry",
              "stop", "R", "exit", "ssr_active", "shortable", "borrow_status", "note"]
    prev = _prev_weekday(day)
    n = 0
    for sym in dict.fromkeys(symbols):
        note, entry_t, entry, stop, R, how, ssr = "", "", "", "", "", "", ""
        try:
            daily = (_get(f"{DATA_URL}/v2/stocks/bars", headers, {
                "symbols": sym, "timeframe": "1Day", "feed": "sip", "limit": 10,
                "start": _at(day - timedelta(days=10), 0, 0).isoformat(),
                "end": _at(prev, 23, 0).isoformat()}).get("bars") or {}).get(sym) or []
            bars = (_get(f"{DATA_URL}/v2/stocks/bars", headers, {
                "symbols": sym, "timeframe": "1Min", "feed": "sip", "limit": 10000,
                "start": _at(day, 9, 30).isoformat(), "end": _at(day, 11, 30).isoformat()}).get("bars") or {}).get(sym) or []
        except Exception as e:
            log(f"shadow: fade data error for {sym}: {e}")
            continue
        try:
            a = _get(f"{PAPER_URL}/v2/assets/{sym}", headers, {})
            shortable, borrow = a.get("shortable", ""), a.get("borrow_status", a.get("easy_to_borrow", ""))
        except Exception:
            shortable, borrow = "", ""
        prev_close = daily[-1]["c"] if daily else ""
        orb = [b for b in bars if _ts(b) < _at(day, 9, 35)]
        hi = max((b["h"] for b in orb), default="")
        lo = min((b["l"] for b in orb), default="")
        rng = round((hi - lo) / hi * 100, 2) if orb else ""
        if len(orb) < 3:
            note = "no opening range"
        elif not (min_stop * 100 <= rng <= 10):
            note = "range outside 1-10%"
        else:
            idx = next((i for i, b in enumerate(bars) if _at(day, 9, 35) <= _ts(b) < _at(day, 10, 30) and b["l"] < lo), None)
            if idx is None:
                note = "no breakdown before 10:30"
            else:
                entry = round(lo - 0.01, 4)
                stop = hi
                if (stop - entry) / entry > max_stop:
                    note = "stop too far"
                    entry, stop = "", ""
                else:
                    risk = stop - entry
                    target = entry - 2 * risk
                    entry_t = _ts(bars[idx]).strftime("%H:%M")
                    ssr = bool(prev_close and min(b["l"] for b in bars[:idx + 1]) <= prev_close * 0.9)
                    R, how = None, "11:30"
                    for b in bars[idx:]:
                        if b["h"] >= stop:          # stop assumed first if both touched in one minute
                            R, how = -1.0, "stop"
                            break
                        if b["l"] <= target:
                            R, how = 2.0, "target"
                            break
                    if R is None:
                        R = round((entry - bars[-1]["c"]) / risk, 2)
        _append(log_dir / "shadow_fade.csv",
                [day.strftime("%Y-%m-%d"), sym, prev_close, hi, lo, rng, entry_t, entry, stop, R, how,
                 ssr, shortable, borrow, note], header)
        n += 1
    log(f"shadow: short-fade study logged for {n} symbol(s)")


METAL_FUNDS = ["GLD", "SLV", "SIVR", "GDX", "GDXJ", "SIL", "SILJ", "PPLT", "PALL"]
METAL_COST_EACH_WAY = 0.0003


def _bars(sym, tf, start, end, headers):
    out, token = [], None
    while True:
        params = {"symbols": sym, "timeframe": tf, "feed": "sip", "limit": 10000,
                  "start": start.isoformat(), "end": end.isoformat()}
        if token:
            params["page_token"] = token
        d = _get(f"{DATA_URL}/v2/stocks/bars", headers, params)
        out.extend((d.get("bars") or {}).get(sym) or [])
        token = d.get("next_page_token")
        if not token:
            return out


def log_metals(day, log_dir, headers, log=print):
    """Daily record of the metals short rule (and its long mirror) on precious-metal funds. No orders."""
    header = ["date", "symbol", "prev_close", "gap_pct", "or_open", "or_close", "or_high", "or_low",
              "first_candle", "first5_vol", "rvol", "atr", "side", "entry_time", "entry", "stop",
              "R_before_costs", "cost_R", "R", "rule_trade", "note"]
    n = 0
    for sym in METAL_FUNDS:
        try:
            daily = _bars(sym, "1Day", _at(day - timedelta(days=40), 0, 0), _at(_prev_weekday(day), 23, 0), headers)
            fives = _bars(sym, "5Min", _at(day - timedelta(days=35), 9, 30), _at(_prev_weekday(day), 16, 0), headers)
            mins = _bars(sym, "1Min", _at(day, 9, 30), _at(day, 15, 50), headers)
        except Exception as e:
            log(f"shadow: metals data error for {sym}: {e}")
            continue
        if len(daily) < 15 or not mins:
            continue
        prev_close = daily[-1]["c"]
        trs = [max(x["h"] - x["l"], abs(x["h"] - y["c"]), abs(x["l"] - y["c"]))
               for y, x in zip(daily[-15:-1], daily[-14:])]
        atr = sum(trs) / len(trs)
        hist = [b["v"] for b in fives if _ts(b).hour == 9 and _ts(b).minute == 30][-14:]
        orb = [b for b in mins if _ts(b) < _at(day, 9, 35)]
        note = side = entry_t = entry = stop = r = cost_r = net = ""
        rule = False
        if len(orb) < 3 or len(hist) < 5:
            note = "not enough data"
            o = c = hi = lo = v5 = rvol = ""
            colour = ""
        else:
            o, c = round(orb[0]["o"], 4), round(orb[-1]["c"], 4)
            hi, lo = round(max(b["h"] for b in orb), 4), round(min(b["l"] for b in orb), 4)
            v5 = sum(b["v"] for b in orb)
            rvol = round(v5 / (sum(hist) / len(hist)), 2)
            colour = "green" if c > o else ("red" if c < o else "flat")
            side = {"red": "short", "green": "long"}.get(colour, "")
            idx = None
            for j, b in enumerate(mins):
                t = _ts(b)
                if t < _at(day, 9, 35):
                    continue
                if t >= _at(day, 10, 30):
                    break
                if (side == "short" and b["l"] < lo) or (side == "long" and b["h"] > hi):
                    idx = j
                    break
            if not side:
                note = "flat first candle"
            elif idx is None:
                note = "no break before 10:30"
            else:
                if side == "short":
                    entry = round(lo - 0.01, 4)
                    stop = min(hi, entry + 0.5 * atr)
                else:
                    entry = round(hi + 0.01, 4)
                    stop = max(lo, entry - 0.5 * atr)
                risk = abs(entry - stop)
                hit = False
                for b in mins[idx:]:
                    if (side == "short" and b["h"] >= stop) or (side == "long" and b["l"] <= stop):
                        hit = True
                        break
                last = mins[-1]["c"]
                r = -1.0 if hit else ((entry - last) if side == "short" else (last - entry)) / risk
                cost_r = 2 * METAL_COST_EACH_WAY * entry / risk
                net = round(r - cost_r, 3)
                r, cost_r, stop = round(r, 3), round(cost_r, 3), round(stop, 4)
                entry_t = _ts(mins[idx]).strftime("%H:%M")
                rule = side == "short" and rvol >= 2
        _append(log_dir / "shadow_metals.csv",
                [day.strftime("%Y-%m-%d"), sym, prev_close, _pct(mins[0]["o"], prev_close), o, c, hi, lo, colour,
                 v5, rvol, round(atr, 4), side, entry_t, entry, stop, r, cost_r, net, rule, note], header)
        n += 1
    log(f"shadow: metals logged for {n} fund(s)")
