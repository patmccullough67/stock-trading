"""One-off check: does this Alpaca account get price data for the new overnight session
(9 PM - 4 AM ET, Nasdaq / NYSE Arca, from Dec 6, 2026)? Read-only; places no orders."""
import os
from pathlib import Path
import requests

H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
# Sunday Dec 6 9 PM ET to Monday Dec 7 4 AM ET (the first overnight session)
START, END = "2026-12-07T02:00:00Z", "2026-12-07T09:00:00Z"
out = []
for feed in ["sip", "iex", "boats", "overnight"]:
    try:
        r = requests.get("https://data.alpaca.markets/v2/stocks/bars", headers=H, timeout=30, params={
            "symbols": "SPY,AAPL,TSLA,NVDA", "timeframe": "1Min", "start": START, "end": END,
            "feed": feed, "limit": 10000})
        if r.status_code != 200:
            out.append(f"{feed}: HTTP {r.status_code} {r.text[:150]}")
            continue
        bars = r.json().get("bars") or {}
        for s in ["SPY", "AAPL", "TSLA", "NVDA"]:
            b = bars.get(s, [])
            vol = sum(x["v"] for x in b)
            span = f"{b[0]['t']} to {b[-1]['t']}" if b else "-"
            out.append(f"{feed} {s}: {len(b)} minute bars, volume {vol}, {span}")
    except Exception as e:
        out.append(f"{feed}: error {e}")
text = "\n".join(out)
print(text)
Path("research").mkdir(exist_ok=True)
Path("research/overnight_check.txt").write_text(text + "\n")
