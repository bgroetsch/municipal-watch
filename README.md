# Municipal Activity Watch

Nightly check of agendas, minutes, resolutions/decisions and public notices for:
Cape May, West Cape May, Cape May Point, Lower Twp, Middle Twp, Wildwood Crest,
Wildwood, North Wildwood, and Cape May County (Commissioners, Planning Board,
Development Review Committee, Agricultural Development Board, Open Space Review Board).

## How it works
1. **Nightly job** (`.github/workflows/watch.yml`, 1:20 AM EST / 2:20 AM EDT) runs `watch.py`:
   checks every page in `sources.yaml`, finds new documents, extracts their text
   (with OCR for scanned PDFs), and commits:
   - `data/new/YYYY-MM-DD.json` – the night's new items
   - `docs/<year>/<source>/<id>.txt` – searchable text of every document (originals stay on the town sites)
   - `state/` – what's been seen, page health, last run
2. **Morning brief**: a private Claude scheduled task (6:05 AM ET) reads the new items
   and emails the brief. Its settings (recipient, watchlist) are kept out of this public repo.

## When something breaks
- A page that errors or shows zero document links two nights running → GitHub issue
  labeled `source-broken` (GitHub emails you); auto-closes when it recovers.
- The whole job crashing → GitHub's failure email + an issue.
- The morning brief also checks for open issues / a stale run and sends an
  `ACTION NEEDED` email even on days with no news.

## First run
The first time each page is checked, everything already posted is recorded as
"seen" and not reported. Real reporting starts the second night.

## Editing
- Add/fix a page: edit `sources.yaml` (keep `id`s stable).
- Test locally: `pip install -r requirements.txt && pytest -q`
- Run one source: Actions → Nightly municipal watch → Run workflow → `only: <id>`.
