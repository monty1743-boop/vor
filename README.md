# Vor

Vor is a self-hosted desk for historical X search. The name is Vör, the Norse figure from whom nothing can be concealed. You describe a query, the app splits the dates into daily, weekly, or monthly windows, and the X API full-archive search reads each window into SQLite on this machine. From that capture you can search, cut dates, open a thread, score rows, export, and pivot the handles into public archives.

There is no login screen. The desk is for the machine it runs on. Connections to X, Ollama, and later systems are entries in `systems.env`, filled in when you deploy.

## Run with Docker

```bash
cp systems.env.example systems.env
docker compose up --build
```

Open http://127.0.0.1:8741. The published port is localhost only. The container runs as an unprivileged user with a read-only filesystem. `systems.env` is not committed.

Leave `X_BEARER` and `OLLAMA_HOST` empty until you have those credentials. The Graywick sample works with both empty. A real capture starts working after you set `X_BEARER` to an app-only bearer token that can call full-archive search, then restart.

Captured tweets stay in `./data`.

## What goes in systems.env

| Name | When you have it |
| --- | --- |
| `X_BEARER` | App-only bearer token for X API full-archive search |
| `OLLAMA_HOST` | Ollama on this host, usually `http://host.docker.internal:11434` from Docker |
| `OLLAMA_MODEL` | Model name, default `llama3.2` |

Add the next system as another name in that file. Do not put secrets in the repository.

## Using the desk

1. **Load Graywick sample** to learn the workspace. Graywick is a fictional 2019 flood. Those posts were not captured from X.
2. Fill the query. The box on the left is the exact string sent to X. Dates are UTC, matching `since:` and `until:`. The end date you pick is included.
3. **Run this search** after the bearer token is in place. Each window is one full-archive search, paged until the window is exhausted, and the desk backs off if X rate-limits.

Search-within uses SQLite FTS5 across tweet text, handle, bio, and location. Tweet times are shown in US Central time. The date cut uses UTC.

**Score shown tweets** uses Ollama only when `OLLAMA_HOST` is set. Otherwise the score is word overlap and the reason says so.

The Archives tab sweeps up to 12 handles through the Wayback Machine and Common Crawl. Common Crawl pages are read from the stored crawl file, up to 8 per handle. The tab also builds Google, Bing, and Yandex links.

The Records tab searches county and state pages for Peoria, Tazewell, Woodford, and McLean: property records, McLean criminal and civil cases, the Peoria warrant list, the Tazewell and Woodford jail rosters, and the Illinois prison search. **PDF** gathers that sweep with the posts and archive hits already on the capture.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## Limits

- 12 years, and at most 400 date windows, per search
- One capture at a time
- 350 tweets per window, 100 posts per X API request
- Full-archive search only (`https://api.x.com/2/tweets/search/all`). Requests are not followed off that host.
- 12 handles, 20 CDX rows, and 5 HTML pages per archive sweep
- 30 tweets per scoring pass
- Archive requests stay on `web.archive.org` and `index.commoncrawl.org`
- Record searches stay on the county and state hosts in `app/records.py`, 12 rows per office
- PDF export includes up to 200 posts from the current cut, plus the archive hits and record hits
