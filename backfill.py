#!/usr/bin/env python3
"""One-time catch-up: download and extract documents posted since a given date.

Uses the same sources and parsing as watch.py, but never touches the nightly
state (seen.json / health.json). Output:
  data/backfill/<since>.json      list of documents with their best-guess date
  docs/backfill/<source>/<id>.txt extracted text
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlparse

import yaml

import watch

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MAX_PER_SOURCE = 120


def _mk(y, m, d=1):
    try:
        y = int(y)
        y = y + 2000 if y < 100 else y
        return dt.date(y, int(m), int(d))
    except (ValueError, TypeError):
        return None


def guess_date(url: str, text: str) -> tuple[dt.date | None, str]:
    """Best guess at the document's meeting/posting date, and how it was found."""
    u = unquote(url)
    s = f"{text} {u.rsplit('/', 1)[-1]}"
    # Wildwood: /uploads/documents/<unix-time>_name
    m = re.search(r"/uploads/documents/(1[6-9]\d{8})_", u)
    if m:
        return dt.datetime.utcfromtimestamp(int(m.group(1))).date(), "upload-time"
    # CivicPlus: _MMDDYYYY-
    m = re.search(r"_(\d{2})(\d{2})(20\d{2})-", u)
    if m:
        return _mk(m.group(3), m.group(1), m.group(2)), "civicplus"
    # explicit dates in text/filename
    for rx in (r"(\d{1,2})[-/.](\d{1,2})[-/.](20\d{2})", r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})\b"):
        m = re.search(rx, s)
        if m:
            d = _mk(m.group(3), m.group(1), m.group(2))
            if d:
                return d, "text-date"
    m = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", s)
    if m:
        return _mk(m.group(1), m.group(2), m.group(3)), "text-date"
    # "November 16, 2026" / "Nov 16" / "October 2026" / "PB Minutes July 26"
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})", s, re.I)
    if m:
        return _mk(m.group(3), MONTHS[m.group(1).lower()], m.group(2)), "text-date"
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(20\d{2})\b", s, re.I)
    if m:
        return _mk(m.group(2), MONTHS[m.group(1).lower()], 1), "month-year"
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b", s, re.I)
    if m:
        n = int(m.group(2))
        if n in (25, 26, 27) and not re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\s*,", s, re.I):
            # "PB Minutes July 26" style = month + 2-digit year (ambiguous; flag it)
            return _mk(n, MONTHS[m.group(1).lower()], 1), "month-yy?"
        return _mk(watch.TODAY.year, MONTHS[m.group(1).lower()], n), "month-day"
    m = re.search(r"\b(\d{2})(\d{2})(\d{2})\b", s)  # 101926
    if m and 1 <= int(m.group(1)) <= 12:
        d = _mk(m.group(3), m.group(1), m.group(2))
        if d:
            return d, "mmddyy"
    # WordPress upload folder
    m = re.search(r"/wp-content/uploads/(20\d{2})/(\d{2})/", u)
    if m:
        return _mk(m.group(1), m.group(2), 1), "upload-month"
    return None, "unknown"


def last_modified(fetcher, url) -> dt.date | None:
    try:
        r = fetcher.s.head(url, timeout=30, allow_redirects=True)
        lm = r.headers.get("Last-Modified")
        return parsedate_to_datetime(lm).date() if lm else None
    except Exception:
        return None


def main(since: dt.date):
    cfg = yaml.safe_load((watch.ROOT / "sources.yaml").read_text())
    fetcher = watch.Fetcher()
    out, report = [], {}
    # widen the Cape May City meeting feed window back to `since`
    days_back = (watch.TODAY - since).days + 5
    orig_fill = watch.fill

    def fill(t, year=None):
        t = t.replace("{from_date}", (watch.TODAY - dt.timedelta(days=days_back)).strftime("%m%%2F%d%%2F%Y"))
        return orig_fill(t, year)
    watch.fill = fill

    for src in cfg["sources"]:
        sid = src["id"]
        print(f"[{sid}]")
        try:
            docs, raw = watch.crawl(fetcher, src)
        except Exception as e:
            print(f"   FAILED {e}")
            report[sid] = f"failed: {e}"
            continue
        picked = []
        for d in docs:
            date, how = guess_date(d["url"], f"{d['link_text']} {d['context'][:160]}")
            if date is None:
                lm = last_modified(fetcher, d["url"])
                date, how = (lm, "last-modified") if lm else (None, "unknown")
            # future-dated agendas count; drop anything clearly older than `since`
            if date and date >= since and date <= watch.TODAY + dt.timedelta(days=60):
                picked.append((date, how, d))
        picked.sort(key=lambda x: x[0], reverse=True)
        picked = picked[:MAX_PER_SOURCE]
        print(f"   {len(docs)} docs, {len(picked)} since {since}")
        report[sid] = len(picked)
        for date, how, d in picked:
            item = {"id": watch.doc_id(d["url"]), "source_id": sid, "entity": src["entity"],
                    "bodies": src.get("bodies", []), "url": d["url"], "link_text": d["link_text"],
                    "context": d["context"], "date": date.isoformat(), "date_basis": how}
            try:
                data, ctype = fetcher.download(d["url"])
                text, ocr = watch.to_text(data, ctype, d["url"])
                name = urlparse(d["url"]).path.rsplit("/", 1)[-1]
                item["kind"] = watch.guess_kind(f"{d['link_text']} {name} {text[:400]}", src.get("kind"))
                p = watch.DOCS / "backfill" / sid / f"{item['id']}.txt"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"SOURCE: {d['url']}\nENTITY: {src['entity']}\nLINK TEXT: {d['link_text']}\n"
                             f"CONTEXT: {d['context']}\nDATE: {item['date']} ({how})\n\n{text}")
                item.update(text_path=str(p.relative_to(watch.ROOT)), chars=len(text), ocr=ocr)
            except Exception as e:
                item["download_error"] = f"{type(e).__name__}: {e}"[:200]
            out.append(item)
            time.sleep(0.3)
    fetcher.close()
    watch.save_json(watch.ROOT / "data" / "backfill" / f"{since.isoformat()}.json", out)
    watch.save_json(watch.ROOT / "data" / "backfill" / f"{since.isoformat()}-summary.json", report)
    print(f"done: {len(out)} documents")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True, help="YYYY-MM-DD")
    main(dt.date.fromisoformat(ap.parse_args().since))
