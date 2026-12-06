# Strata

Strata is a local workspace for historical X search. You describe a query, the app splits the date range into daily, weekly, or monthly windows, and a signed-in browser reads each Latest timeline. The tweets stay in a SQLite file on this machine. From there you can search inside the capture, group a thread, score the rows, and pivot the handles into public archives.

X sign-in opens the real X login window on a computer with a display. Strata does not embed a login form, rotate proxies, or disguise the browser. A capture only sees what that signed-in account can already open.

## Run it

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
python -m uvicorn app.main:app --host 127.0.0.1 --port 8741
```

Open http://127.0.0.1:8741

Node is used only to read the Cursor viewer identity when this app is hosted there. On your own machine, with Node installed, the page shows a simulated local viewer. Without Node, and without a hosted app id, you are the single local operator.

## First session

1. Choose **Load Graywick sample** if you want to learn the workspace before signing in. Graywick is a fictional 2019 flood. Those posts were not captured from X.
2. Choose **Sign in to X** on a computer with a screen. A Chromium window opens. Sign in, and wait until X shows Home. Cookies are saved to `x_session.json` for the local operator, and to `data/sessions/` for anyone else. The file is not committed.
3. Fill the query. The box on the left is the exact string sent to X. Dates are UTC, matching `since:` and `until:`.
4. **Run this search.** Each window scrolls slowly (about 2–3 seconds), backs off if X rate-limits, and stops when the timeline goes quiet. Pause waits between scrolls. Stop keeps what was already saved.

`until:` is exclusive, so the end date you pick is included by using the next day.

## Narrowing the capture

Search within results uses SQLite FTS5 across tweet text, handle, bio, and location. Turn on regex for a case-insensitive expression (short patterns only). The date slider cuts in UTC. Tweet clocks are shown in US Central time. Click a handle, a location, or **Thread** to focus the table.

**Score shown tweets** sends up to 30 visible tweets to Ollama at `http://127.0.0.1:11434` (override the host with `OLLAMA_HOST`, loopback only). The default model name is `llama3.2`. If Ollama is not running and the fallback is checked, scores are word overlap and the reason says Ollama was not used.

Export the current cut as CSV, JSONL, or a deduplicated `handles.txt`.

## Archives

The archive tab sweeps up to 12 handles through the Wayback CDX API and, separately, Common Crawl’s public index. Common Crawl results are index hits only. An optional keyword scan fetches at most five archived HTML pages. External search buttons open Google, Bing, or Yandex with `site:twitter.com` and the handles. Those links are built locally.

## Where data lives

| File | What it is |
| --- | --- |
| `search_app.db` | Jobs, tweets, scores, archive hits |
| `x_session.json` | Local operator’s X cookies |

Set `STRATA_DB` or `STRATA_DATA_DIR` to move them. The database is created on first launch.

Jobs are kept apart per viewer. On a hosted copy, preview traffic and production traffic do not share a corpus.

## Limits

- 12 years, and at most 400 date windows, per search
- One capture at a time, one browser at a time
- 350 tweets and 35 scrolls per window
- 12 handles, 20 CDX rows, and 5 HTML pages per archive sweep
- 30 tweets per scoring pass

## Tests

```bash
.venv/bin/python -m pytest
```

## Layout

```text
app/main.py                HTTP API
app/db.py                  SQLite and FTS5
app/query_builder.py       Form JSON to X queries and date windows
app/ingest_playwright.py   SearchTimeline capture and sign-in
app/pivot_wayback.py       Wayback CDX and Common Crawl index
app/llm_triage.py          Ollama scoring and the word-overlap fallback
app/demo_data.py           Fictional Graywick corpus
static/index.html          Search builder, corpus, and archive pivot
static/app.js              Preview, polling, and filters
```
