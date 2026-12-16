"""
Gap-and-Go paper trading bot for Alpaca (PAPER ONLY).

Rules (from "A Day Trading Philosophy"):
  Scan     9:35 ET  top gainers, price $2-$20, up >= 10% vs prior close,
                    listed on NASDAQ/NYSE/AMEX, tradable. Keep top 5.
  Range    9:30-9:35 ET opening range (high/low of the first 5 one-minute bars).
  Entry    9:35-10:30 ET, buy when price breaks above the opening-range high.
  Stop     opening-range low. Skip if stop distance is under 1% or over 7.5% (was 10%; changed after the backtest).
  Target   2R (twice the risk distance above entry).
  Size     risk 0.5% of equity per trade, position capped at 50% of equity.
           Risk is halved while equity is 10%+ below its peak.
  Limits   max 2 trades a day, one position at a time, one try per symbol,
           no new trades once the day is down 1.5%.
  Exit     anything still open is closed at 11:30 ET.

Run it each trading day before 9:30 ET:  python bot.py
Dry run (no orders, just logs what it would do):  python bot.py --dry-run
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

# ---------------------------------------------------------------- settings
PAPER_URL = "https://paper-api.alpaca.markets"   # hard-coded: never live
DATA_URL = "https://data.alpaca.markets"
FEED = "iex"                                     # free data feed

MIN_PRICE, MAX_PRICE = 2.0, 20.0
MIN_GAP_PCT = 10.0
WATCHLIST_SIZE = 5
RISK_PCT = 0.005              # 0.5% of equity per trade
MAX_POSITION_PCT = 0.50       # position value cap
MIN_STOP_PCT, MAX_STOP_PCT = 0.01, 0.075   # widest stop 7.5% (backtest: backtest/report.md)
REWARD_R = 2.0
MAX_TRADES_PER_DAY = 2
DAILY_LOSS_LIMIT_PCT = 0.015
DRAWDOWN_HALVE_PCT = 0.10
POLL_SECONDS = 15

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"
DRY_RUN = "--dry-run" in sys.argv


# ---------------------------------------------------------------- helpers
def load_env():
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Missing APCA_API_KEY_ID / APCA_API_SECRET_KEY. Put your PAPER keys in .env")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


HEADERS = {}


def api(method, base, path, **kw):
    for attempt in range(3):
        try:
            r = requests.request(method, base + path, headers=HEADERS, timeout=15, **kw)
            if r.status_code == 429:
                time.sleep(2 + attempt * 2)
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


LOG_LINES = []


def log(msg):
    line = f"{now_et():%Y-%m-%d %H:%M:%S} ET  {msg}"
    print(line, flush=True)
    LOG_LINES.append(line)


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


# ---------------------------------------------------------------- market data
def account():
    return api("GET", PAPER_URL, "/v2/account")


def latest_price(sym):
    d = api("GET", DATA_URL, f"/v2/stocks/{sym}/trades/latest", params={"feed": FEED})
    return float(d["trade"]["p"])


def opening_range(sym, day):
    start, end = at(9, 30, day), at(9, 35, day)
    d = api("GET", DATA_URL, "/v2/stocks/bars", params={
        "symbols": sym, "timeframe": "1Min", "feed": FEED,
        "start": start.isoformat(), "end": end.isoformat(), "limit": 10})
    bars = (d.get("bars") or {}).get(sym) or []
    if not bars:
        return None
    return max(b["h"] for b in bars), min(b["l"] for b in bars)


def scan():
    d = api("GET", DATA_URL, "/v1beta1/screener/stocks/movers", params={"top": 50})
    picks = []
    for g in d.get("gainers", []):
        sym, pct, price = g["symbol"], float(g["percent_change"]), float(g["price"])
        if not sym.isalpha() or pct < MIN_GAP_PCT or not (MIN_PRICE <= price <= MAX_PRICE):
            continue
        try:
            a = api("GET", PAPER_URL, f"/v2/assets/{sym}")
        except RuntimeError:
            continue
        if not a.get("tradable") or a.get("exchange") not in ("NASDAQ", "NYSE", "AMEX", "ARCA", "BATS"):
            continue
        picks.append((sym, pct, price))
        if len(picks) >= WATCHLIST_SIZE:
            break
    return picks


# ---------------------------------------------------------------- trading
def has_position():
    return bool(api("GET", PAPER_URL, "/v2/positions"))


def buy_bracket(sym, qty, stop, target):
    if DRY_RUN:
        log(f"[dry-run] would BUY {qty} {sym}, stop {stop}, target {target}")
        return
    api("POST", PAPER_URL, "/v2/orders", json={
        "symbol": sym, "qty": str(qty), "side": "buy", "type": "market",
        "time_in_force": "day", "order_class": "bracket",
        "take_profit": {"limit_price": str(rnd(target))},
        "stop_loss": {"stop_price": str(rnd(stop))},
    })


def flatten():
    if DRY_RUN:
        return
    api("DELETE", PAPER_URL, "/v2/orders")
    time.sleep(2)
    api("DELETE", PAPER_URL, "/v2/positions")


def summarize_day(day, start_equity):
    time.sleep(5)
    fills = api("GET", PAPER_URL, "/v2/account/activities/FILL",
                params={"date": day.strftime("%Y-%m-%d")}) or []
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
                   [day.strftime("%Y-%m-%d"), sym, int(s["buy_qty"]), round(entry, 4), round(exit_, 4), round(pnl, 2)],
                   ["date", "symbol", "shares", "avg_entry", "avg_exit", "pnl"])
        log(f"TRADE {sym}: {int(s['buy_qty'])} sh, in {entry:.2f}, out {exit_:.2f}, P&L ${pnl:.2f}")
    eq = float(account()["equity"])
    append_csv("equity.csv",
               [day.strftime("%Y-%m-%d"), round(start_equity, 2), round(eq, 2), round(eq - start_equity, 2), len(by_sym)],
               ["date", "start_equity", "equity", "day_pnl", "trades"])
    log(f"DAY DONE: equity ${eq:.2f} (day P&L ${eq - start_equity:.2f})")
    base = first_equity(start_equity)
    sign = "+" if eq - start_equity >= 0 else "-"
    notify(f"v1: {sign}${abs(eq - start_equity):.2f} today, {len(by_sym)} trade(s). "
           f"Balance ${eq:,.2f} ({(eq / base - 1) * 100:+.1f}% since start)", title="v1 daily result")


# ---------------------------------------------------------------- main
def main():
    global HEADERS
    HEADERS = load_env()
    clock = api("GET", PAPER_URL, "/v2/clock")
    today = now_et()
    next_open = datetime.fromisoformat(clock["next_open"]).astimezone(ET)
    if not clock["is_open"] and next_open.date() != today.date():
        log("Market is closed today. Nothing to do.")
        return
    if now_et() < at(6, 0):
        print("Started before 6:00 AM ET (a late GitHub run from an earlier day). Nothing to do.")
        return
    done_log = LOG_DIR / f"{today:%Y-%m-%d}.log"
    if done_log.exists() and "Start equity" in done_log.read_text():
        print("Already ran today (backup start). Nothing to do.")
        return
    if now_et() > at(10, 30):
        log("Too late to start (after 10:30 ET). Run before 9:30 ET tomorrow.")
        return

    acct = account()
    start_equity = float(acct["equity"])
    peak = peak_equity(start_equity)
    risk_pct = RISK_PCT / 2 if start_equity < peak * (1 - DRAWDOWN_HALVE_PCT) else RISK_PCT
    log(f"Start equity ${start_equity:.2f}, peak ${peak:.2f}, risk/trade {risk_pct*100:.2f}%"
        + ("  [DRY RUN]" if DRY_RUN else ""))

    sleep_until(at(9, 35))
    picks = scan()
    log("Watchlist: " + (", ".join(f"{s} +{p:.0f}% ${px:.2f}" for s, p, px in picks) or "none"))

    plans = {}
    for sym, pct, px in picks:
        rng = opening_range(sym, today)
        if not rng:
            log(f"{sym}: no opening-range bars on IEX, skipped")
            continue
        hi, lo = rng
        stop_pct = (hi - lo) / hi
        if not (MIN_STOP_PCT <= stop_pct <= MAX_STOP_PCT):
            log(f"{sym}: range {stop_pct*100:.1f}% outside 1-7.5%, skipped")
            continue
        plans[sym] = {"hi": hi, "lo": lo}
        log(f"{sym}: opening range {lo:.2f}-{hi:.2f}, entry above {hi:.2f}")

    trades, tried = 0, set()
    while now_et() < at(10, 30) and plans and trades < MAX_TRADES_PER_DAY:
        eq = float(account()["equity"])
        if eq <= start_equity * (1 - DAILY_LOSS_LIMIT_PCT):
            log("Daily loss limit hit. No more trades today.")
            break
        if not has_position():
            for sym, p in plans.items():
                if sym in tried:
                    continue
                try:
                    price = latest_price(sym)
                except RuntimeError as e:
                    log(f"{sym}: price error {e}")
                    continue
                if price > p["hi"]:
                    risk_per_share = price - p["lo"]
                    if risk_per_share <= 0 or risk_per_share / price > MAX_STOP_PCT:
                        tried.add(sym)
                        log(f"{sym}: ran too far past the range (stop {risk_per_share/price*100:.1f}% away), skipped")
                        continue
                    qty = math.floor(min(eq * risk_pct / risk_per_share, eq * MAX_POSITION_PCT / price))
                    tried.add(sym)
                    if qty < 1:
                        log(f"{sym}: size rounds to 0 shares, skipped")
                        continue
                    target = price + REWARD_R * risk_per_share
                    log(f"ENTRY {sym}: {qty} sh near {price:.2f}, stop {p['lo']:.2f}, target {target:.2f}, "
                        f"risk ${qty*risk_per_share:.2f}")
                    buy_bracket(sym, qty, p["lo"], target)
                    trades += 1
                    break
        time.sleep(POLL_SECONDS)

    if has_position() or DRY_RUN:
        log("Holding until 11:30 ET time exit (stop/target orders stay live)")
        sleep_until(at(11, 30))
        flatten()
        log("Time exit: all orders cancelled, positions closed")

    if not DRY_RUN:
        summarize_day(today, start_equity)
    try:
        import shadow
        shadow.log_news("v1", [s for s, _, _ in picks], today, LOG_DIR, HEADERS, log)
    except Exception as e:
        log(f"shadow logging skipped: {e}")
    try:
        import shadow
        sleep_until(at(11, 20))    # free price data is 15 min delayed; need bars up to 11:00
        shadow.log_overnight("v1", [s for s, _, _ in picks], today, LOG_DIR, HEADERS, log)
    except Exception as e:
        log(f"shadow overnight logging skipped: {e}")
    try:
        import shadow
        sleep_until(at(11, 47))    # free price data is 15 min delayed; need bars up to 11:30
        shadow.log_fade([s for s, _, _ in picks], today, LOG_DIR, HEADERS, MIN_STOP_PCT, MAX_STOP_PCT, log)
    except Exception as e:
        log(f"shadow fade logging skipped: {e}")
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / f"{today:%Y-%m-%d}.log").open("a") as fh:
        fh.write("\n".join(LOG_LINES) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        notify(f"v1 stopped with an error: {e}"[:300], title="v1 ERROR")
        LOG_DIR.mkdir(exist_ok=True)
        with (LOG_DIR / f"{now_et():%Y-%m-%d}.log").open("a") as fh:
            fh.write("\n".join(LOG_LINES) + "\n")
        raise
