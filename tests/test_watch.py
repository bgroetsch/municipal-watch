"""Offline tests: link extraction, follow pages, baseline/diff, health & alerts."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watch  # noqa: E402

LOWER = """<html><body><h2>PLANNING MEETINGS 2026</h2><ul>
<li>November 2026 <a href="uploaded_files/PB%20November%2026.docx">Revised Agenda</a> |
 Minutes | <a href="/uploaded_files/PB Nov 26 NoD.docx">Decisions</a></li>
<li>October 2026 <a href="/uploadfiles/PB Minutes Oct 26.pdf">Minutes</a></li>
<li><a href="https://facebook.com/x.pdf">offsite</a> <a href="/contact.php">Contact</a></li>
</ul></body></html>"""

COUNTY = """<html><body>
<h2>Board of County Commissioners</h2><table><tr><td>Nov 24, 2026
 <a href="/AgendaCenter/ViewFile/Agenda/_11242026-2001">Agenda</a></td></tr></table>
<h2>Youth Services Commission</h2><table><tr><td>Nov 6
 <a href="/AgendaCenter/ViewFile/Agenda/_11062026-1990">Agenda</a></td></tr></table>
<h2>Open Space Review Board</h2><table><tr><td>Nov 9
 <a href="/AgendaCenter/ViewFile/Minutes/_11092026-1985">Minutes</a></td></tr></table>
</body></html>"""

CALENDAR = """<html><body><a href="/events/9001">12-08-2026 Planning Board</a>
<a href="/events/9002">12-21-2026 HPC</a><a href="/news/1">News</a></body></html>"""
EVENT1 = """<html><body><h3>Agendas</h3><a href="/meetingfiles/50/agendas/abc.pdf">Agenda.pdf</a>
<h3>Attachments</h3><a href="/meetingfiles/50/attachments/plans">Site plans</a></body></html>"""
EVENT2 = """<html><body><a href="/meetingfiles/51/agendas/def.pdf">HPC Agenda</a></body></html>"""


class FakeFetcher:
    def __init__(self, pages, files=None):
        self.pages, self.files = pages, files or {}

    def html(self, url):
        if url not in self.pages:
            raise RuntimeError("HTTP 404")
        return self.pages[url]

    def download(self, url):
        return self.files.get(url, b"%PDF-fake"), "application/pdf"

    def close(self):
        pass


def test_extract_lower_links():
    src = {"doc_patterns": ["/uploadfiles/", "/uploaded_files/"]}
    docs, subs = watch.extract_links(LOWER, "https://townshipoflower.org/planning-zoning.php", src)
    urls = [d["url"] for d in docs]
    assert len(urls) == 3
    assert "https://townshipoflower.org/uploaded_files/PB%20Nov%2026%20NoD.docx" in urls
    assert all("facebook" not in u for u in urls)        # off-site ignored
    nod = next(d for d in docs if "NoD" in d["url"])
    assert "PLANNING MEETINGS" in nod["context"]


def test_county_context_filter():
    src = {"url": "https://www.capemaycountynj.gov/AgendaCenter",
           "doc_patterns": ["/AgendaCenter/ViewFile/"],
           "include_context": "Commissioners|Planning Board|Development Review|Agricultur|Open Space"}
    f = FakeFetcher({src["url"]: COUNTY})
    docs, raw = watch.crawl(f, src)
    assert raw == 3
    assert len(docs) == 2                                  # Youth Services dropped
    assert not any("_11062026" in d["url"] for d in docs)


def test_follow_event_pages():
    base = "https://www.capemaycity.com/meetings/183/"
    src = {"url": base, "follow": r"/events/\d+", "doc_patterns": ["/meetingfiles/"]}
    f = FakeFetcher({base: CALENDAR,
                     "https://www.capemaycity.com/events/9001": EVENT1,
                     "https://www.capemaycity.com/events/9002": EVENT2})
    docs, raw = watch.crawl(f, src)
    urls = sorted(d["url"] for d in docs)
    assert raw == 3
    assert "https://www.capemaycity.com/meetingfiles/50/attachments/plans" in urls
    assert all("/news/" not in u for u in urls)


def test_guess_kind():
    assert watch.guess_kind("ZBA January 26 NoD.docx", None) == "decision"
    assert watch.guess_kind("Nov 16 Resolutions.pdf", None) == "resolution"
    assert watch.guess_kind("PB Minutes July 26.pdf", None) == "minutes"
    assert watch.guess_kind("101926 Agenda Pkt.pdf", None) == "agenda"
    assert watch.guess_kind("file.html", "agenda") == "agenda"


def test_docx_text():
    import docx
    d = docx.Document()
    d.add_paragraph("Application PB-26-04 for 3840 Bayshore Road, Block 499 Lot 12")
    buf = io.BytesIO(); d.save(buf)
    text, ocr = watch.to_text(buf.getvalue(), "application/vnd.openxmlformats-officedocument", "x.docx")
    assert "3840 Bayshore Road" in text and not ocr


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    (tmp_path / "sources.yaml").write_text(
        "sources:\n"
        "  - id: lt-pz\n    entity: Lower Township\n    bodies: [Planning Board]\n"
        "    url: https://townshipoflower.org/planning-zoning.php\n"
        "    doc_patterns: ['/uploadfiles/', '/uploaded_files/']\n"
        "  - id: broken\n    entity: Testville\n    bodies: [Council]\n"
        "    url: https://example.org/gone\n")
    monkeypatch.setattr(watch, "ROOT", tmp_path)
    monkeypatch.setattr(watch, "STATE", tmp_path / "state")
    monkeypatch.setattr(watch, "DOCS", tmp_path / "docs")
    monkeypatch.setattr(watch, "NEW", tmp_path / "data" / "new")
    issues = []
    monkeypatch.setattr(watch, "sync_issues", lambda h, s: issues.append(
        {k: v["consecutive_failures"] for k, v in h.items()}))
    return tmp_path, issues


def run_with(monkeypatch, pages):
    monkeypatch.setattr(watch, "Fetcher", lambda: FakeFetcher(pages))
    watch.run()


def test_baseline_then_new(sandbox, monkeypatch):
    root, issues = sandbox
    url = "https://townshipoflower.org/planning-zoning.php"
    run_with(monkeypatch, {url: LOWER})                     # night 1: baseline
    assert not list((root / "data" / "new").glob("*.json"))
    seen = json.loads((root / "state" / "seen.json").read_text())
    assert len(seen["lt-pz"]) == 3

    newer = LOWER.replace("</ul>", '<li><a href="/uploadfiles/ZBA Dec 26 Agenda.pdf">Agenda</a></li></ul>')
    run_with(monkeypatch, {url: newer})                     # night 2: one new doc
    man = json.loads(next((root / "data" / "new").glob("*.json")).read_text())
    assert len(man) == 1 and man[0]["kind"] == "agenda"
    assert (root / man[0]["text_path"]).exists()


def test_health_counts_failures(sandbox, monkeypatch):
    root, issues = sandbox
    url = "https://townshipoflower.org/planning-zoning.php"
    run_with(monkeypatch, {url: LOWER})
    run_with(monkeypatch, {url: LOWER})
    health = json.loads((root / "state" / "health.json").read_text())
    assert health["broken"]["consecutive_failures"] == 2   # alert threshold reached
    assert health["lt-pz"]["consecutive_failures"] == 0
    assert issues[-1]["broken"] == 2
    last = json.loads((root / "state" / "last_run.json").read_text())
    assert last["failing"] == ["broken"]


def test_zero_links_is_failure(sandbox, monkeypatch):
    root, _ = sandbox
    url = "https://townshipoflower.org/planning-zoning.php"
    run_with(monkeypatch, {url: "<html><a href='/x.php'>redesigned</a></html>"})
    health = json.loads((root / "state" / "health.json").read_text())
    assert health["lt-pz"]["consecutive_failures"] == 1
    assert "no document links" in health["lt-pz"]["last_error"]


def test_json_feed_links():
    feed = {"data": [{"html": '<div class="m"><a href="https://www.capemaycity.com/events/42326/">12-08 Planning Board</a>'
                              '<a href="/meetingfiles/42326/agendas/de4e.pdf">Agenda</a>'
                              '<a href="/meetingfiles/42326/attachments/0b5d.pdf">Plans</a></div>'}]}
    html = watch.json_to_html(feed)
    src = {"doc_patterns": ["/meetingfiles/"]}
    docs, _ = watch.extract_links(html, "https://www.capemaycity.com/meetings/get_list?x=1", src)
    assert sorted(d["url"].rsplit("/", 2)[-2] for d in docs) == ["agendas", "attachments"]
    assert "Planning Board" in docs[0]["context"]


def test_date_window_filled():
    url = watch.fill("x?start_date={from_date}&end_date={to_date}")
    assert "{" not in url and "%2F" in url
