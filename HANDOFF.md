# Handoff for the local agent

Vor is a self-hosted historical X search desk. The name is Vör. Do not publish it to Cursor, Vercel, or any public host. There is no GUI login. The person who runs it configures outside systems in `systems.env` and injects credentials at deploy time.

GitHub account: `monty1743-boop`. The repository should be **private** and named `vor`.

## If the GitHub repo is not created yet

From this checkout, with `gh` logged in as `monty1743-boop`:

```bash
gh repo create monty1743-boop/vor --private --source=. --remote=github --push --description "Self-hosted historical X search."
```

Do not force-push. Do not add a public remote. The existing `origin` remote is the cloud-agent checkout, not the GitHub repo.

## Run

```bash
cp systems.env.example systems.env
docker compose up --build
```

Open http://127.0.0.1:8741. No token. The compose file publishes `127.0.0.1:8741` only. Leave that bind as it is.

## systems.env

Copy `systems.env.example`. Empty values are the starting point.

| Name | Inject later |
| --- | --- |
| `STRATA_X_SESSION` | Absolute path to a Playwright storage state (`cookies` includes `auth_token`) |
| `OLLAMA_HOST` | `http://host.docker.internal:11434` when Ollama is on the host |
| `OLLAMA_MODEL` | Model name |

Add new systems as new names in this file. Do not add a login form for them. Do not commit `systems.env`.

Inside Docker, an empty `STRATA_X_SESSION` means the file `/data/x_session.json` (the `./data` volume). Drop the storage state there, or set the env var to another mounted path, then restart.

## Where state lives

| Path | Contents |
| --- | --- |
| `data/search_app.db` | Jobs, tweets, scores, archive hits |
| `data/x_session.json` | X cookies, when you inject them |

Never commit `data/`, `systems.env`, or `x_session.json`.

## Security invariants

- No login screen and no access-token cookie. The desk is local.
- Keep the port on `127.0.0.1`.
- Keep archive fetches on `web.archive.org` and `index.commoncrawl.org` only. Do not follow redirects off those hosts.
- Keep Ollama on the allowlist in `app/settings.py`. A request cannot set the host. An empty `OLLAMA_HOST` means the model is not configured.
- The process that serves traffic is user `vor` (uid 10001), with a read-only root filesystem. The entrypoint is root only to `chown` `/data`, then it drops privileges.
- Inside the container, Chromium uses `--no-sandbox` because capabilities are dropped. Do not copy that flag into a host run.
- Do not log `systems.env` or the session file.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## What not to build next unless asked

A GUI login, a cloud database, and a public deploy are out of scope. This desk is one operator, one machine, one SQLite file. New outside systems are env vars.
