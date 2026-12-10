"""One-off: does the SEC accept the SEC_CONTACT identification? Prints counts only."""
from datetime import date
import news_sources, shadow
start, end = shadow.news_window(date(2026, 12, 10))
for s in ["VNDA", "MOBX", "LAES", "CIGL", "MATW"]:
    try:
        got = news_sources.from_sec(s, start, end)
        print(f"{s}: OK, {len(got)} filings in window, forms={[g['form'] for g in got]}")
    except Exception as e:
        print(f"{s}: {type(e).__name__} {str(e)[:60]}")
