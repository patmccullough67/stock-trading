"""Download ~11 years of daily prices (dividend + split adjusted) for the push/pull study.
Read-only: market data only, no orders. Writes research/pushpull/prices.csv."""
import csv, os, time
from pathlib import Path
import requests

SYMBOLS = ["SPY", "QQQ", "IWM", "DIA", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
           "XLP", "XLRE", "XLU", "XLV", "XLY", "BIL"]
START, END = "2015-01-01", "2026-12-18"
H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
OUT = Path(__file__).resolve().parent / "research" / "pushpull"
OUT.mkdir(parents=True, exist_ok=True)


def get_bars(sym):
    out, token = [], None
    while True:
        p = {"symbols": sym, "timeframe": "1Day", "feed": "sip", "limit": 10000,
             "adjustment": "all", "start": START, "end": END}
        if token:
            p["page_token"] = token
        for attempt in range(5):
            r = requests.get("https://data.alpaca.markets/v2/stocks/bars", headers=H, params=p, timeout=60)
            if r.status_code == 429:
                time.sleep(10 * (attempt + 1)); continue
            r.raise_for_status(); break
        d = r.json()
        out.extend((d.get("bars") or {}).get(sym, []))
        token = d.get("next_page_token")
        if not token:
            return out
        time.sleep(0.35)


rows = []
for s in SYMBOLS:
    bars = get_bars(s)
    print(s, len(bars), bars[0]["t"][:10] if bars else "-", bars[-1]["t"][:10] if bars else "-")
    rows += [[b["t"][:10], s, b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bars]
with open(OUT / "prices.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["date", "symbol", "open", "high", "low", "close", "volume"]); w.writerows(rows)
print("rows", len(rows))
