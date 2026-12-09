"""One-off live check of the free news sources (counts only; no headline text saved)."""
import os
from datetime import date
from pathlib import Path
import news_sources, shadow

H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
out = []
for day, syms in [(date(2026, 12, 9), ["CODX", "AVXX", "NUS", "GDHG", "XHG"]),
                  (date(2026, 12, 8), ["CRE", "TWG", "STAK", "USNA", "SMX"])]:
    start, end = shadow.news_window(day)
    for s in syms:
        items, counts, forms, errors = news_sources.gather(s, start, end, H, shadow.DATA_URL, out.append)
        g = {}
        try:
            g = shadow.ai_grade(s, items, out.append) or {}
        except Exception as e:
            out.append(f"AI error {s}: {type(e).__name__} {str(e)[:100]}")
        out.append(f"{day} {s}: total {len(items)} {counts} forms={forms} offering={news_sources.is_offering(forms)} "
                   f"errors={errors} ai={g.get('grade')}/{g.get('catalyst')}/{g.get('direction')}/{g.get('confidence')}")
print("\n".join(out))
Path("research").mkdir(exist_ok=True)
Path("research/news_check.txt").write_text("\n".join(out) + "\n")
