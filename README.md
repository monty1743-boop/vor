# Vor

Vor is a self-hosted desk for historical X search. The name is Vör, the Norse figure from whom nothing can be concealed. You describe a query, the app splits the dates into daily, weekly, or monthly windows, and a signed-in browser reads each Latest timeline into SQLite on this machine. From that capture you can search, cut dates, open a thread, score rows, export, and pivot the handles into public archives.

There is no login screen. The desk is for the machine it runs on. Connections to X, Ollama, and later systems are entries in `systems.env`, filled in when you deploy.

## Run with Docker

```bash
cp systems.env.example systems.env
docker compose up --build
```

Open http://127.0.0.1:8741. The published port is localhost only. The container runs as an unprivileged user with a read-only filesystem. `systems.env` is not committed.

Leave `STRATA_X_SESSION` and `OLLAMA_HOST` empty until you have those credentials. The Graywick sample works with both empty. A real capture starts working after you point `STRATA_X_SESSION` at a Playwright storage state and restart.

Captured tweets and that session file stay in `./data`.

## What goes in systems.env

| Name | When you have it |
| --- | --- |
| `STRATA_X_SESSION` | Path to a Playwright storage state for X |
| `OLLAMA_HOST` | Ollama on this host, usually `http://host.docker.internal:11434` from Docker |
| `OLLAMA_MODEL` | Model name, default `llama3.2` |

Add the next system as another name in that file. Do not put secrets in the repository.

## Using the desk

1. **Load Graywick sample** to learn the workspace. Graywick is a fictional 2019 flood. Those posts were not captured from X.
2. Fill the query. The box on the left is the exact string sent to X. Dates are UTC, matching `since:` and `until:`. The end date you pick is included.
3. **Run this search** after an X session file is in place. Each window scrolls slowly (about 2–3 seconds) and backs off if X rate-limits.

Search-within uses SQLite FTS5 across tweet text, handle, bio, and location. Tweet times are shown in US Central time. The date cut uses UTC.

**Score shown tweets** uses Ollama only when `OLLAMA_HOST` is set. Otherwise the score is word overlap and the reason says so.

The Archives tab sweeps up to 12 handles through the Wayback Machine and Common Crawl’s public index, and builds Google, Bing, and Yandex links. Crawl payloads are not downloaded.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## Limits

- 12 years, and at most 400 date windows, per search
- One capture at a time, one browser at a time
- 350 tweets and 35 scrolls per window
- 12 handles, 20 CDX rows, and 5 HTML pages per archive sweep
- 30 tweets per scoring pass
- Archive requests stay on `web.archive.org` and `index.commoncrawl.org`
