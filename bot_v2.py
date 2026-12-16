"""
Bot v2: Opening-range breakout on "stocks in play" (Alpaca PAPER ONLY).

Built from the "Research for bot v2" section of A Day Trading Philosophy.
Runs beside v1 on a SECOND paper account so both versions trade the same days.

Rules
  Market filter  Long trades only when SPY's last close is above its 10- and 20-day averages.
  Candidates     Top 50 gainers + top 100 most-active stocks at 9:35 ET.
  Liquidity      Price >= $5, 14-day ATR >= $0.50, 20-day avg dollar volume >= $20M.
  In play        First 5-minute volume >= 2x its average over the prior 14 days.
  Direction      Long only, and only if the first 5-minute candle closed green.
  Watchlist      Top 5 by relative volume.
  Entry          9:35-10:30 ET, buy when price breaks above the 5-minute high.
  Stop           5-minute low, tightened to at most 0.5 x ATR below entry. Skip if over 10%.
  Size           Risk 0.5% of equity per trade (halved while 10%+ below peak),
                 position capped at 50% of equity, at most 2 positions open, 3 entries a day.
  Daily limit    No new trades once the day is down 1.5%.
  Exit           Stop held at the broker; anything still open is closed at 3:50 PM ET.

Modes
  python bot_v2.py --morning   (start before 9:30 ET; finds and enters trades until 10:30 ET)
  python bot_v2.py --close     (start before 3:50 PM ET; closes everything and logs the day)
  add --dry-run to log what it would do without placing orders
"""

import csv
import math
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

PAPER_URL = "https://paper-api.alpaca.markets"   # hard-coded: never live
DATA_URL = "https://data.alpaca.markets"

MIN_PRICE = 5.0
MIN_ATR = 0.50
MIN_DOLLAR_VOL = 20_000_000
MIN_RVOL = 2.0
WATCHLIST_SIZE = 5
RISK_PCT = 0.005
MAX_POSITION_PCT = 0.50
MAX_OPEN_POSITIONS = 2
MAX_ENTRIES_PER_DAY = 3
MAX_STOP_ATR = 0.5
MAX_STOP_PCT = 0.10
DAILY_LOSS_LIMIT_PCT = 0.015
DRAWDOWN_HALVE_PCT = 0.10
POLL_SECONDS = 15

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs_v2"
DRY_RUN = "--dry-run" in sys.argv
HEADERS = {}
LOG_LINES = []


# ---------------------------------------------------------------- helpers
def load_env():
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    key = os.environ.get("APCA_V2_KEY_ID") or os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_V2_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Missing APCA_V2_KEY_ID / APCA_V2_SECRET_KEY (paper keys for the v2 account)")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def api(method, base, path, **kw):
    for attempt in range(3):
        try:
            r = requests.request(method, base + path, headers=HEADERS, timeout=20, **kw)
            if r.status_code == 429:
                time.sleep(3 + attempt * 3)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.text else None
        except requests.RequestException as e:
            if attempt == 2:
                raise
            log(f"network error ({e}), retrying")
            time.sleep(3)


def now_et():
    return datetime.now(ET)


def at(hh, mm, day=None):
    d = (day or now_et()).date()
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def sleep_until(t):
    while now_et() < t:
        time.sleep(min(30, max(1, (t - now_et()).total_seconds())))


def log(msg):
    line = f"{now_et():%Y-%m-%d %H:%M:%S} ET  {msg}"
    print(line, flush=True)
    LOG_LINES.append(line)


def save_log(day):
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / f"{day:%Y-%m-%d}.log").open("a") as fh:
        fh.write("\n".join(LOG_LINES) + "\n")


def append_csv(name, row, header):
    LOG_DIR.mkdir(exist_ok=True)
    f = LOG_DIR / name
    new = not f.exists()
    with f.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(header)
        w.writerow(row)


def peak_equity(current):
    f = LOG_DIR / "equity.csv"
    peak = current
    if f.exists():
        with f.open() as fh:
            for row in csv.DictReader(fh):
                try:
                    peak = max(peak, float(row["equity"]))
                except (KeyError, ValueError):
                    pass
    return peak


def rnd(p):
    return round(p, 2) if p >= 1 else round(p, 4)


def notify(msg, title="Trading bot"):
    """Send a push alert through ntfy (topic kept in the NTFY_TOPIC secret). Never stops the bot."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
                      headers={"Title": title}, timeout=10)
    except Exception:
        pass


def first_equity(current):
    f = LOG_DIR / "equity.csv"
    if f.exists():
        with f.open() as fh:
            rows = list(csv.DictReader(fh))
        if rows:
            try:
                return float(rows[0]["start_equity"])
            except (KeyError, ValueError):
                pass
    return current


def bars(symbols, timeframe, start, end, feed):
    """All bars for the symbols, following pagination. Returns {symbol: [bar, ...]}."""
    out, token = {}, None
    while True:
        params = {"symbols": ",".join(symbols), "timeframe": timeframe, "feed": feed,
                  "start": start.isoformat(), "end": end.isoformat(), "limit": 10000,
                  "adjustment": "raw"}
        if token:
            params["page_token"] = token
        d = api("GET", DATA_URL, "/v2/stocks/bars", params=params)
        for sym, bs in (d.get("bars") or {}).items():
            out.setdefault(sym, []).extend(bs)
        token = d.get("next_page_token")
        if not token:
            return out


def bar_time_et(b):
    return datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)


def daily_bars(symbols, today, days):
    start = at(0, 0, today) - timedelta(days=days)
    end = at(0, 0, today) - timedelta(minutes=1)          # yesterday's close and earlier
    try:
        return bars(symbols, "1Day", start, end, "sip")
    except RuntimeError:
        return bars(symbols, "1Day", start, end, "iex")


# ---------------------------------------------------------------- filters
def market_ok(today):
    spy = daily_bars(["SPY"], today, 45).get("SPY", [])
    closes = [b["c"] for b in spy]
    if len(closes) < 20:
        log("Market filter: not enough SPY history, allowing trades")
        return True
    last, sma10, sma20 = closes[-1], sum(closes[-10:]) / 10, sum(closes[-20:]) / 20
    ok = last > sma10 and last > sma20
    log(f"Market filter: SPY {last:.2f}, 10-day {sma10:.2f}, 20-day {sma20:.2f} -> "
        + ("OK to buy" if ok else "NO longs today"))
    return ok


def atr14(bs):
    if len(bs) < 15:
        return None
    trs = []
    for prev, b in zip(bs[-15:-1], bs[-14:]):
        trs.append(max(b["h"] - b["l"], abs(b["h"] - prev["c"]), abs(b["l"] - prev["c"])))
    return sum(trs) / len(trs)


def candidates():
    movers = api("GET", DATA_URL, "/v1beta1/screener/stocks/movers", params={"top": 50})
    active = api("GET", DATA_URL, "/v1beta1/screener/stocks/most-actives",
                 params={"by": "volume", "top": 100})
    syms = {g["symbol"] for g in movers.get("gainers", [])}
    syms |= {a["symbol"] for a in active.get("most_actives", [])}
    return sorted(s for s in syms if s.isalpha() and s != "SPY")


def snapshots(symbols):
    out = {}
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i + 100]
        d = api("GET", DATA_URL, "/v2/stocks/snapshots",
                params={"symbols": ",".join(chunk), "feed": "iex"})
        out.update(d or {})
    return out


def first5_and_rvol(sym, today):
    """Today's first 5-minute bar and its volume vs the prior 14 sessions' first 5 minutes."""
    start = at(9, 30, today) - timedelta(days=25)
    got = bars([sym], "5Min", start, at(9, 35, today), "iex").get(sym, [])
    opens = [b for b in got if bar_time_et(b).strftime("%H:%M") == "09:30"]
    if not opens or bar_time_et(opens[-1]).date() != today.date():
        return None, None
    first, history = opens[-1], opens[:-1][-14:]
    if len(history) < 5:
        return first, None
    avg = sum(b["v"] for b in history) / len(history)
    return first, (first["v"] / avg if avg > 0 else None)


def build_watchlist(today):
    syms = candidates()
    log(f"Candidates from screeners: {len(syms)}")
    snaps = snapshots(syms)
    priced = [s for s in syms if (snaps.get(s) or {}).get("latestTrade", {}).get("p", 0) >= MIN_PRICE]
    tradable = []
    for s in priced:
        try:
            a = api("GET", PAPER_URL, f"/v2/assets/{s}")
        except RuntimeError:
            continue
        if a.get("tradable") and a.get("exchange") in ("NASDAQ", "NYSE", "AMEX", "ARCA", "BATS"):
            tradable.append(s)
    daily = daily_bars(tradable, today, 40) if tradable else {}
    liquid = {}
    for s in tradable:
        bs = daily.get(s, [])
        atr = atr14(bs)
        if atr is None or atr < MIN_ATR:
            continue
        recent = bs[-20:]
        dollar_vol = sum(b["c"] * b["v"] for b in recent) / len(recent)
        if dollar_vol < MIN_DOLLAR_VOL:
            continue
        liquid[s] = atr
    log(f"Price >= ${MIN_PRICE:.0f}: {len(priced)}, tradable: {len(tradable)}, liquid: {len(liquid)}")

    ranked = []
    for s, atr in liquid.items():
        try:
            first, rvol = first5_and_rvol(s, today)
        except RuntimeError as e:
            log(f"{s}: bar error {e}")
            continue
        time.sleep(0.2)
        if not first or rvol is None or rvol < MIN_RVOL:
            continue
        if first["c"] <= first["o"]:
            continue                                   # first candle not green
        ranked.append((rvol, s, first, atr))
    ranked.sort(reverse=True)
    plans = {}
    for rvol, s, first, atr in ranked[:WATCHLIST_SIZE]:
        plans[s] = {"hi": first["h"], "lo": first["l"], "atr": atr, "rvol": rvol}
        log(f"{s}: in play x{rvol:.1f}, 5-min range {first['l']:.2f}-{first['h']:.2f}, ATR {atr:.2f}")
    if not plans:
        log("No stocks in play passed the filters today")
    return plans


# ---------------------------------------------------------------- trading
def account():
    return api("GET", PAPER_URL, "/v2/account")


def positions():
    return api("GET", PAPER_URL, "/v2/positions") or []


def latest_price(sym):
    d = api("GET", DATA_URL, f"/v2/stocks/{sym}/trades/latest", params={"feed": "iex"})
    return float(d["trade"]["p"])


def buy_with_stop(sym, qty, stop):
    if DRY_RUN:
        log(f"[dry-run] would BUY {qty} {sym} with stop {rnd(stop)}")
        return
    api("POST", PAPER_URL, "/v2/orders", json={
        "symbol": sym, "qty": str(qty), "side": "buy", "type": "market",
        "time_in_force": "day", "order_class": "oto",
        "stop_loss": {"stop_price": str(rnd(stop))},
    })


def morning():
    today = now_et()
    clock = api("GET", PAPER_URL, "/v2/clock")
    next_open = datetime.fromisoformat(clock["next_open"]).astimezone(ET)
    if not clock["is_open"] and next_open.date() != today.date():
        log("Market is closed today. Nothing to do.")
        return
    if now_et() < at(6, 0):
        print("Started before 6:00 AM ET (a late GitHub run from an earlier day). Nothing to do.")
        sys.exit(0)
    done_log = LOG_DIR / f"{today:%Y-%m-%d}.log"
    if done_log.exists() and "v2 start equity" in done_log.read_text():
        print("Already ran today (backup start). Nothing to do.")
        sys.exit(0)
    if now_et() > at(10, 30):
        log("Too late to start (after 10:30 ET).")
        return

    start_equity = float(account()["equity"])
    peak = peak_equity(start_equity)
    risk_pct = RISK_PCT / 2 if start_equity < peak * (1 - DRAWDOWN_HALVE_PCT) else RISK_PCT
    append_csv("start.csv", [today.strftime("%Y-%m-%d"), round(start_equity, 2)], ["date", "start_equity"])
    log(f"v2 start equity ${start_equity:.2f}, peak ${peak:.2f}, risk/trade {risk_pct*100:.2f}%"
        + ("  [DRY RUN]" if DRY_RUN else ""))

    if not market_ok(today):
        return
    sleep_until(at(9, 35, today) + timedelta(seconds=20))
    plans = build_watchlist(today)

    entries, tried = 0, set()
    while now_et() < at(10, 30, today) and entries < MAX_ENTRIES_PER_DAY and len(tried) < len(plans):
        eq = float(account()["equity"])
        if eq <= start_equity * (1 - DAILY_LOSS_LIMIT_PCT):
            log("Daily loss limit hit. No more entries today.")
            break
        if len(positions()) < MAX_OPEN_POSITIONS:
            for sym, p in plans.items():
                if sym in tried:
                    continue
                try:
                    price = latest_price(sym)
                except RuntimeError as e:
                    log(f"{sym}: price error {e}")
                    continue
                if price <= p["hi"]:
                    continue
                tried.add(sym)
                stop = max(p["lo"], price - MAX_STOP_ATR * p["atr"])
                risk_per_share = price - stop
                if risk_per_share <= 0 or risk_per_share / price > MAX_STOP_PCT:
                    log(f"{sym}: stop too far ({risk_per_share/price*100:.1f}%), skipped")
                    continue
                qty = math.floor(min(eq * risk_pct / risk_per_share, eq * MAX_POSITION_PCT / price))
                if qty < 1:
                    log(f"{sym}: size rounds to 0 shares, skipped")
                    continue
                log(f"ENTRY {sym}: {qty} sh near {price:.2f}, stop {stop:.2f}, risk ${qty*risk_per_share:.2f}")
                buy_with_stop(sym, qty, stop)
                entries += 1
                break
        time.sleep(POLL_SECONDS)
    log(f"Morning done: {entries} entries. Open positions are held with stops until 3:50 PM ET.")
    try:
        import shadow
        shadow.save_watchlist(plans, today, LOG_DIR)
        shadow.log_news("v2", list(plans), today, LOG_DIR, HEADERS, log)
    except Exception as e:
        log(f"shadow logging skipped: {e}")


def close_day():
    today = now_et()
    clock = api("GET", PAPER_URL, "/v2/clock")
    if not clock["is_open"]:
        log("Market not open now. Nothing to close.")
        return
    sleep_until(at(15, 50, today))
    if not DRY_RUN:
        api("DELETE", PAPER_URL, "/v2/orders")
        time.sleep(2)
        api("DELETE", PAPER_URL, "/v2/positions")
        log("3:50 PM exit: orders cancelled, positions closed")
        time.sleep(10)
    fills = api("GET", PAPER_URL, "/v2/account/activities/FILL",
                params={"date": today.strftime("%Y-%m-%d")}) or []
    by_sym = {}
    for f in fills:
        s = by_sym.setdefault(f["symbol"], {"buy_qty": 0, "buy_val": 0.0, "sell_qty": 0, "sell_val": 0.0})
        q, p = float(f["qty"]), float(f["price"])
        side = "buy" if f["side"] == "buy" else "sell"
        s[f"{side}_qty"] += q
        s[f"{side}_val"] += q * p
    for sym, s in by_sym.items():
        if s["buy_qty"] == 0:
            continue
        entry = s["buy_val"] / s["buy_qty"]
        exit_ = s["sell_val"] / s["sell_qty"] if s["sell_qty"] else 0
        pnl = s["sell_val"] - s["buy_val"]
        append_csv("trades.csv",
                   [today.strftime("%Y-%m-%d"), sym, int(s["buy_qty"]), round(entry, 4), round(exit_, 4), round(pnl, 2)],
                   ["date", "symbol", "shares", "avg_entry", "avg_exit", "pnl"])
        log(f"TRADE {sym}: {int(s['buy_qty'])} sh, in {entry:.2f}, out {exit_:.2f}, P&L ${pnl:.2f}")
    eq = float(account()["equity"])
    start_equity = eq
    f = LOG_DIR / "start.csv"
    if f.exists():
        with f.open() as fh:
            for row in csv.DictReader(fh):
                if row["date"] == today.strftime("%Y-%m-%d"):
                    start_equity = float(row["start_equity"])
    append_csv("equity.csv",
               [today.strftime("%Y-%m-%d"), round(start_equity, 2), round(eq, 2), round(eq - start_equity, 2), len(by_sym)],
               ["date", "start_equity", "equity", "day_pnl", "trades"])
    log(f"DAY DONE: equity ${eq:.2f} (day P&L ${eq - start_equity:.2f})")
    base = first_equity(start_equity)
    sign = "+" if eq - start_equity >= 0 else "-"
    notify(f"v2: {sign}${abs(eq - start_equity):.2f} today, {len(by_sym)} trade(s). "
           f"Balance ${eq:,.2f} ({(eq / base - 1) * 100:+.1f}% since start)", title="v2 daily result")
    try:
        import shadow
        shadow.breakout_study(today, LOG_DIR, HEADERS, MAX_STOP_ATR, log=log)
    except Exception as e:
        log(f"shadow logging skipped: {e}")
    try:
        import csv as _csv
        import shadow
        wl = LOG_DIR / "watchlist.csv"
        syms = []
        if wl.exists():
            with wl.open() as fh:
                syms = [r["symbol"] for r in _csv.DictReader(fh) if r["date"] == today.strftime("%Y-%m-%d")]
        shadow.log_overnight("v2", syms, today, LOG_DIR, HEADERS, log)
    except Exception as e:
        log(f"shadow overnight logging skipped: {e}")
    try:
        import shadow
        sleep_until(at(16, 7, today))    # free data is 15 min delayed; need bars up to 3:50 PM
        shadow.log_metals(today, LOG_DIR, HEADERS, log)
    except Exception as e:
        log(f"shadow metals logging skipped: {e}")


def main():
    global HEADERS
    HEADERS = load_env()
    if "--close" in sys.argv:
        close_day()
    else:
        morning()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        notify(f"v2 stopped with an error: {e}"[:300], title="v2 ERROR")
        raise
    finally:
        save_log(now_et())
