#!/usr/bin/env python3
"""Municipal Activity Watch: nightly change detector.

For every page in sources.yaml:
  1. fetch the page (plain HTTP first, real browser as a fallback)
  2. collect document links (and open sub-pages listed by `follow`)
  3. compare with state/seen.json
  4. download each new document, extract its text into docs/
  5. write the night's new items to data/new/YYYY-MM-DD.json

It also tracks each page's health in state/health.json and opens a GitHub
issue when a page has failed two nights in a row (closing it on recovery).

No AI here: this step is deterministic, and quiet nights cost nothing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urldefrag, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
DOCS = ROOT / "docs"
NEW = ROOT / "data" / "new"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DOC_EXT = re.compile(r"\.(pdf|docx?|PDF|DOCX?)($|\?)")
MAX_SUBPAGES = 40
MAX_TEXT = 400_000          # chars of text kept per document
MAX_DOWNLOAD = 60_000_000   # skip binaries bigger than this
FAIL_ALERT_AFTER = 2        # consecutive bad nights before an issue opens
TODAY = dt.date.today()


# ---------------------------------------------------------------- helpers
def fill(template: str, year: int | None = None) -> str:
    y = year or TODAY.year
    frm = (TODAY - dt.timedelta(days=75)).strftime("%m%%2F%d%%2F%Y")
    to = (TODAY + dt.timedelta(days=45)).strftime("%m%%2F%d%%2F%Y")
    return (template.replace("{year}", str(y)).replace("{yy}", f"{y % 100:02d}")
            .replace("{from_date}", frm).replace("{to_date}", to))


def json_to_html(obj) -> str:
    """Flatten every string in a JSON response so embedded HTML links can be parsed."""
    out = []
    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            out.append(o)
    walk(obj)
    return "<div>" + "\n".join(out) + "</div>"


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, sort_keys=True))


def norm(url: str) -> str:
    url, _ = urldefrag(url.strip())
    return url.replace(" ", "%20")


def doc_id(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def guess_kind(text: str, default: str | None) -> str:
    t = text.lower()
    if re.search(r"\bnod\b|decision|memorializ", t):
        return "decision"
    if "resolution" in t:
        return "resolution"
    if re.search(r"\bmin(ute)?s?\b|mins\b", t):
        return "minutes"
    if "agenda" in t or "pkt" in t or "packet" in t:
        return "agenda"
    if re.search(r"notice|ordinance|hearing", t):
        return "notice"
    return default or "unknown"


# ---------------------------------------------------------------- fetching
class Fetcher:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        self._browser = None
        self._pw = None
        self.last: dict = {}  # what the most recent fetch actually returned

    @staticmethod
    def _describe(html: str) -> dict:
        soup = BeautifulSoup(html or "", "lxml")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        body = soup.get_text(" ", strip=True)
        return {"title": title[:120], "anchors": len(soup.find_all("a", href=True)),
                "bytes": len(html or ""), "text": body[:300]}

    def html(self, url: str) -> str:
        """Return page HTML. Falls back to a headless browser on errors/blocks."""
        err = None
        try:
            r = self.s.get(url, timeout=45)
            self.last = {"via": "http", "status": r.status_code, "final_url": r.url,
                         "server": r.headers.get("Server", ""),
                         "ctype": r.headers.get("Content-Type", ""),
                         **self._describe(r.text if "html" in r.headers.get("Content-Type", "") else "")}
            if r.status_code == 200 and "json" in r.headers.get("Content-Type", ""):
                return json_to_html(r.json())
            if r.status_code == 200 and "<a" in r.text.lower():
                return r.text
            err = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            err = type(e).__name__
        html = self._browser_html(url)
        if html:
            return html
        raise RuntimeError(err or "empty page")

    def _browser_html(self, url: str) -> str | None:
        try:
            if self._browser is None:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch()
            page = self._browser.new_page(user_agent=UA)
            page.goto(url, wait_until="networkidle", timeout=60_000)
            html = page.content()
            self.last = {"via": "browser", "final_url": page.url, **self._describe(html)}
            page.close()
            return html
        except Exception as e:  # playwright missing or page failed
            print(f"    browser fallback failed: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    def download(self, url: str) -> tuple[bytes, str]:
        r = self.s.get(url, timeout=90, stream=True)
        r.raise_for_status()
        ctype = r.headers.get("Content-Type", "").lower()
        buf = io.BytesIO()
        for chunk in r.iter_content(65536):
            buf.write(chunk)
            if buf.tell() > MAX_DOWNLOAD:
                raise RuntimeError("file too large")
        return buf.getvalue(), ctype

    def close(self):
        if self._browser:
            self._browser.close()
            self._pw.stop()


# ---------------------------------------------------------------- parsing
HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5", "strong", "caption"]


def context_for(a) -> str:
    """Nearby text that says which board/meeting a link belongs to."""
    parts = []
    heading = a.find_previous(HEADING_TAGS)
    if heading:
        parts.append(heading.get_text(" ", strip=True)[:120])
    row = a.find_parent(["tr", "li", "p", "div"])
    if row:
        parts.append(row.get_text(" ", strip=True)[:200])
    return " | ".join(p for p in parts if p)


def extract_links(html: str, base: str, src: dict) -> tuple[list[dict], list[str]]:
    """Return (documents, follow_urls) found on a page."""
    soup = BeautifulSoup(html, "lxml")
    pats = [re.compile(fill(p), re.I) for p in src.get("doc_patterns", [])]
    follow = re.compile(fill(src["follow"]), re.I) if src.get("follow") else None
    base_host = urlparse(base).netloc.lower().removeprefix("www.")
    docs, subs, seen = [], [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = norm(urljoin(base, href))
        host = urlparse(url).netloc.lower().removeprefix("www.")
        if url in seen:
            continue
        seen.add(url)
        text = a.get_text(" ", strip=True)
        if text.lower() in ("download selected", "download all"):
            continue  # bulk-download buttons, not documents
        is_doc = bool(DOC_EXT.search(url)) or any(p.search(url) for p in pats)
        if is_doc and host == base_host:
            docs.append({"url": url, "link_text": text[:200], "context": context_for(a)})
        elif follow and host == base_host and follow.search(url) and url != base:
            subs.append(url)
    return docs, subs


def crawl(fetcher: Fetcher, src: dict) -> tuple[list[dict], int]:
    """Collect all document links for a source (page + followed sub-pages)."""
    start = fill(src["url"])
    depth = min(int(src.get("depth", 1)), 2)
    docs = []
    try:
        html = fetcher.html(start)
    except Exception:
        # Early January: the new year's folder may not exist yet.
        if "{year}" in src["url"] and TODAY.month == 1:
            start = fill(src["url"], TODAY.year - 1)
            html = fetcher.html(start)
        else:
            raise
    found, subs = extract_links(html, start, src)
    if not found and not subs and hasattr(fetcher, "_browser_html"):
        rendered = fetcher._browser_html(start)
        if rendered:
            found, subs = extract_links(rendered, start, src)
    docs.extend(found)
    visited = {start}
    frontier = subs
    for _level in range(depth if src.get("follow") else 0):
        nxt = []
        for url in frontier[:MAX_SUBPAGES]:
            if url in visited:
                continue
            visited.add(url)
            try:
                found, more = extract_links(fetcher.html(url), url, src)
                for d in found:
                    d.setdefault("found_on", url)
                docs.extend(found)
                nxt.extend(more)
            except Exception as e:
                print(f"    sub-page failed {url}: {e}", file=sys.stderr)
            time.sleep(0.5)
        frontier = nxt
    # de-duplicate
    uniq = {}
    for d in docs:
        uniq.setdefault(d["url"], d)
    docs = list(uniq.values())
    raw_count = len(docs)
    if src.get("include_context"):
        rx = re.compile(src["include_context"], re.I)
        docs = [d for d in docs if rx.search(d["link_text"] + " " + d["context"])]
    return docs, raw_count


# ---------------------------------------------------------------- text
def to_text(data: bytes, ctype: str, url: str) -> tuple[str, bool]:
    """Return (text, ocr_used)."""
    is_pdf = "pdf" in ctype or data[:4] == b"%PDF"
    is_docx = "officedocument" in ctype or data[:2] == b"PK"
    text, ocr = "", False
    try:
        if is_pdf:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((p.extract_text() or "") for p in reader.pages[:150])
            if len(text.strip()) < 200:
                text, ocr = ocr_pdf(data), True
        elif is_docx:
            import docx
            d = docx.Document(io.BytesIO(data))
            text = "\n".join(p.text for p in d.paragraphs)
            for t in d.tables:
                for row in t.rows:
                    text += "\n" + " | ".join(c.text for c in row.cells)
        elif "html" in ctype:
            text = BeautifulSoup(data, "lxml").get_text("\n", strip=True)
    except Exception as e:
        text = f"[text extraction failed: {type(e).__name__}]"
    return text[:MAX_TEXT], ocr


def ocr_pdf(data: bytes, pages: int = 12) -> str:
    try:
        import pypdfium2 as pdfium
        import pytesseract
        pdf = pdfium.PdfDocument(data)
        out = []
        for i in range(min(len(pdf), pages)):
            img = pdf[i].render(scale=2).to_pil()
            out.append(pytesseract.image_to_string(img))
        return "\n".join(out)
    except Exception as e:
        return f"[scanned PDF; OCR unavailable: {type(e).__name__}]"


# ---------------------------------------------------------------- alerts
def gh_api(method: str, path: str, **kw):
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    r = requests.request(method, f"https://api.github.com/repos/{repo}{path}",
                         headers={"Authorization": f"Bearer {token}",
                                  "Accept": "application/vnd.github+json"},
                         timeout=30, **kw)
    return r.json() if r.ok and r.text else None


def sync_issues(health: dict, sources: dict) -> None:
    """Open an issue per broken source; close it when the source recovers."""
    open_issues = gh_api("GET", "/issues", params={"state": "open", "labels": "source-broken",
                                                   "per_page": 100}) or []
    by_src = {}
    for i in open_issues:
        m = re.search(r"\[(.+?)\]", i.get("title", ""))
        if m:
            by_src[m.group(1)] = i
    for sid, h in health.items():
        broken = h.get("consecutive_failures", 0) >= FAIL_ALERT_AFTER
        if broken and sid not in by_src:
            src = sources.get(sid, {})
            body = (f"**{src.get('entity', '?')} – {', '.join(src.get('bodies', []))}**\n\n"
                    f"Page: {fill(src.get('url', ''))}\n\n"
                    f"Failed {h['consecutive_failures']} nights in a row.\n"
                    f"Last error: `{h.get('last_error')}`\n"
                    f"Last good run: {h.get('last_ok') or 'never'}\n\n"
                    "Likely causes: site redesign or moved page, site down, or bot blocking. "
                    "Ask Claude to fix `sources.yaml` for this source.")
            gh_api("POST", "/issues", json={"title": f"Source broken: [{sid}]", "body": body,
                                            "labels": ["source-broken"]})
        elif not broken and sid in by_src and h.get("consecutive_failures", 0) == 0:
            num = by_src[sid]["number"]
            gh_api("POST", f"/issues/{num}/comments", json={"body": "Recovered automatically."})
            gh_api("PATCH", f"/issues/{num}", json={"state": "closed"})


# ---------------------------------------------------------------- main
def run(only: str | None = None, dry: bool = False) -> int:
    cfg = yaml.safe_load((ROOT / "sources.yaml").read_text())
    sources = {s["id"]: s for s in cfg["sources"]}
    seen = load_json(STATE / "seen.json", {})
    health = load_json(STATE / "health.json", {})
    manifest_path = NEW / f"{TODAY.isoformat()}.json"
    manifest = load_json(manifest_path, [])
    fetcher = Fetcher()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    new_total = 0

    for sid, src in sources.items():
        if only and sid not in only.split(","):
            continue
        h = health.setdefault(sid, {})
        print(f"[{sid}] {fill(src['url'])}")
        try:
            docs, raw = crawl(fetcher, src)
            if raw == 0:
                d = getattr(fetcher, "last", {}) or {}
                print(f"    diag: {json.dumps(d)[:900]}", file=sys.stderr)
                what = f"{d.get('via')} HTTP {d.get('status', '?')}, title {d.get('title')!r}, {d.get('anchors')} links"
                raise RuntimeError(f"no document links found (page changed or blocked?) [{what}]")
        except Exception as e:
            h["consecutive_failures"] = h.get("consecutive_failures", 0) + 1
            h["last_error"] = f"{type(e).__name__}: {e}"[:300]
            h["last_attempt"] = now
            print(f"    FAILED: {h['last_error']}")
            continue

        h.update(consecutive_failures=0, last_error=None, last_ok=now, last_attempt=now,
                 link_count=len(docs))
        baseline = sid not in seen
        known = set(seen.get(sid, []))
        fresh = [d for d in docs if d["url"] not in known]
        if baseline:
            print(f"    baseline: {len(docs)} existing documents recorded, none reported")
            seen[sid] = sorted(d["url"] for d in docs)
            h["baseline_at"] = now
            continue
        print(f"    {len(docs)} docs, {len(fresh)} new")
        for d in fresh:
            item = {"id": doc_id(d["url"]), "source_id": sid, "entity": src["entity"],
                    "bodies": src.get("bodies", []), "url": d["url"],
                    "link_text": d["link_text"], "context": d["context"],
                    "found_on": d.get("found_on", fill(src["url"])), "found_at": now}
            if not dry:
                try:
                    data, ctype = fetcher.download(d["url"])
                    text, ocr = to_text(data, ctype, d["url"])
                    name = urlparse(d["url"]).path.rsplit("/", 1)[-1] or "document"
                    item["kind"] = guess_kind(f"{d['link_text']} {name} {text[:400]}",
                                              src.get("kind"))
                    out = DOCS / str(TODAY.year) / sid / f"{item['id']}.txt"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(f"SOURCE: {d['url']}\nENTITY: {src['entity']}\n"
                                   f"LINK TEXT: {d['link_text']}\nCONTEXT: {d['context']}\n"
                                   f"FOUND: {now}\n\n{text}")
                    item.update(text_path=str(out.relative_to(ROOT)), chars=len(text),
                                ocr=ocr, bytes=len(data))
                except Exception as e:
                    item.update(kind=guess_kind(d["link_text"], src.get("kind")),
                                download_error=f"{type(e).__name__}: {e}"[:200])
            manifest.append(item)
            known.add(d["url"])
            new_total += 1
            time.sleep(0.3)
        h["last_new_doc"] = now if fresh else h.get("last_new_doc")
        seen[sid] = sorted(known)

    fetcher.close()
    if not dry:
        save_json(STATE / "seen.json", seen)
        save_json(STATE / "health.json", health)
        if manifest:
            save_json(manifest_path, manifest)
        save_json(STATE / "last_run.json", {"finished": now, "new_documents": new_total,
                                            "sources": len(sources),
                                            "failing": sorted(k for k, v in health.items()
                                                              if v.get("consecutive_failures"))})
        sync_issues(health, sources)
    print(f"done: {new_total} new documents")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="run one source id")
    ap.add_argument("--dry", action="store_true", help="don't download or save")
    args = ap.parse_args()
    sys.exit(run(args.only, args.dry))
