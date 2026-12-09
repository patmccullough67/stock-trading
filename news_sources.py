"""
Free news and filing sources for the shadow news log. No sign-ups or keys needed
(Alpaca uses the bot's existing keys). Every source is optional: if one fails or is
blocked, the others still count. Only items published BEFORE the cutoff (9:35 ET) are
kept, so the log never uses news the bot could not have seen.

Sources
  alpaca   Alpaca news API (Benzinga)
  sec      SEC EDGAR filings (8-K, offerings such as 424B/S-1/S-3/F-1/F-3, 6-K, etc.)
  yahoo    Yahoo Finance headline RSS for the symbol (collects many press-release wires)
  google   Google News RSS search for the symbol and company name
  wires    GlobeNewswire, PR Newswire, Business Wire and Accesswire RSS feeds, matched
           on "(NASDAQ: SYM)" style ticker tags

The public repo stores only counts, filing form types and the AI grade, never headline text.
"""

import os
import re
import time
import xml.etree.ElementTree as ET_XML
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

# SEC asks automated tools to identify themselves with a name and contact email. Set the
# SEC_CONTACT repo secret (e.g. "Your Name you@example.com") to use your own; the fallback may be refused.
SEC_UA = os.environ.get("SEC_CONTACT") or "stock-trading paper-bot research patmccullough67@users.noreply.github.com"
WEB_UA = "Mozilla/5.0 (compatible; stock-trading-paper-bot/1.0; +https://github.com/patmccullough67/stock-trading)"
OFFERING_FORMS = ("424B", "S-1", "S-3", "F-1", "F-3", "S-1/A", "F-1/A")
WIRE_FEEDS = [
    "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
    "https://www.prnewswire.com/rss/news-releases-list.rss",
    "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeGVtRWA==",
    "https://www.accesswire.com/rss/latest",
]
_cik_cache = {}
_wire_cache = {}


def _utc(dt):
    return dt.astimezone(timezone.utc)


def _rss_items(url, timeout=15):
    r = requests.get(url, headers={"User-Agent": WEB_UA}, timeout=timeout)
    r.raise_for_status()
    root = ET_XML.fromstring(r.content)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        desc = (it.findtext("description") or "").strip()
        pub = it.findtext("pubDate")
        try:
            t = parsedate_to_datetime(pub) if pub else None
        except (TypeError, ValueError):
            t = None
        out.append({"headline": title, "summary": re.sub("<[^>]+>", " ", desc)[:400], "time": t})
    return out


def from_alpaca(sym, start, end, headers, data_url):
    r = requests.get(f"{data_url}/v1beta1/news", headers=headers, timeout=20, params={
        "symbols": sym, "start": start.isoformat(), "end": end.isoformat(),
        "limit": 20, "sort": "desc", "include_content": "false"})
    r.raise_for_status()
    return [{"headline": n.get("headline", ""), "summary": n.get("summary", "") or "",
             "time": datetime.fromisoformat(n["created_at"].replace("Z", "+00:00")) if n.get("created_at") else None}
            for n in r.json().get("news", []) or []]


def _cik(sym):
    if not _cik_cache:
        r = requests.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": SEC_UA}, timeout=20)
        r.raise_for_status()
        for v in r.json().values():
            _cik_cache[v["ticker"].upper()] = (int(v["cik_str"]), v.get("title", ""))
    return _cik_cache.get(sym.upper())


def company_name(sym):
    try:
        hit = _cik(sym)
        return hit[1] if hit else ""
    except Exception:
        return ""


def from_sec(sym, start, end):
    hit = _cik(sym)
    if not hit:
        return []
    time.sleep(0.2)                       # SEC asks for at most 10 requests a second
    r = requests.get(f"https://data.sec.gov/submissions/CIK{hit[0]:010d}.json",
                     headers={"User-Agent": SEC_UA}, timeout=20)
    r.raise_for_status()
    rec = r.json().get("filings", {}).get("recent", {})
    out = []
    for form, acc, desc, items in zip(rec.get("form", []), rec.get("acceptanceDateTime", []),
                                      rec.get("primaryDocDescription", []), rec.get("items", [""] * 10000)):
        try:
            t = datetime.fromisoformat(acc.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if _utc(start) <= _utc(t) <= _utc(end):
            label = f"SEC filing {form}" + (f" items {items}" if items else "") + (f": {desc}" if desc else "")
            out.append({"headline": label, "summary": "", "time": t, "form": form})
    return out


def from_yahoo(sym, start, end):
    items = _rss_items(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US")
    return [i for i in items if i["time"] and _utc(start) <= _utc(i["time"]) <= _utc(end)]


def from_google(sym, start, end):
    time.sleep(2)                          # Google rate-limits quick repeated searches
    name = company_name(sym)
    q = f'"{sym}" stock' + (f' OR "{name}"' if name else "")
    url = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q=" + requests.utils.quote(q)
    try:
        items = _rss_items(url)
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 429:
            raise
        time.sleep(20)
        items = _rss_items(url)
    return [i for i in items if i["time"] and _utc(start) <= _utc(i["time"]) <= _utc(end)]


def from_wires(sym, start, end):
    pat = re.compile(r"\((?:NASDAQ|NYSE|NYSE American|NYSE MKT|AMEX|OTC|OTCQB|OTCQX|CBOE)\s*[:\-]\s*"
                     + re.escape(sym) + r"\)", re.I)
    out = []
    for url in WIRE_FEEDS:
        if url not in _wire_cache:
            try:
                _wire_cache[url] = _rss_items(url)
            except Exception:
                _wire_cache[url] = []
        for i in _wire_cache[url]:
            if i["time"] and _utc(start) <= _utc(i["time"]) <= _utc(end) and \
                    (pat.search(i["headline"]) or pat.search(i["summary"])):
                out.append(i)
    return out


def gather(sym, start, end, headers, data_url, log=print):
    """Return (all items de-duplicated, per-source counts, list of SEC form types, errors)."""
    sources = {
        "alpaca": lambda: from_alpaca(sym, start, end, headers, data_url),
        "sec": lambda: from_sec(sym, start, end),
        "yahoo": lambda: from_yahoo(sym, start, end),
        "google": lambda: from_google(sym, start, end),
        "wires": lambda: from_wires(sym, start, end),
    }
    counts, items, forms, errors = {}, [], [], {}
    for name, fn in sources.items():
        try:
            got = fn()
        except Exception as e:
            got = []
            errors[name] = f"{type(e).__name__}"
            log(f"shadow: {name} news error for {sym}: {type(e).__name__} {str(e)[:80]}")
        counts[name] = len(got)
        for g in got:
            g["source"] = name
            if name == "sec":
                forms.append(g["form"])
        items.extend(got)
    seen, unique = set(), []
    for i in sorted(items, key=lambda x: x["time"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True):
        key = re.sub(r"\W+", " ", i["headline"].lower()).strip()[:80]
        if key and key not in seen:
            seen.add(key)
            unique.append(i)
    return unique, counts, forms, errors


def is_offering(forms):
    return any(f.upper().startswith(OFFERING_FORMS) for f in forms)
