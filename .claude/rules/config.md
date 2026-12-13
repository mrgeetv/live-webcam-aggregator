---
paths:
  - "src/webcam_aggregator/config.py"
  - ".env.example"
  - "docker-compose.yml"
  - "tests/config_test.py"
---

# Config and env vars

## Add a config or env var

1. Parse it in `config.py` via the `_*_env` helpers, and validate it: a bad or
   unparseable value logs a `WARNING` at startup and falls back to the default (e.g.
   `_int_env` warns on a bad int, `_bool_env` on a non-`true`/`false`;
   `_warn_on_suspect_config` flags dubious-but-valid values).
2. Add it to `docker-compose.yml`'s `environment:` list as `${VAR:-}`.
3. Document it in README, DEVELOPMENT and `.env.example`.

## Why step 2 matters

Every env var the docs promise must be in `docker-compose.yml`'s `environment:` list,
or setting it in `.env` does nothing and silently falls back to the built-in default:
`SEARCH_QUERY` and `EXCLUDE_CATEGORIES` were missing for months. Compose forwards
`${VAR:-}` as an empty string when a var is absent, so `config._int_env`, `_bool_env`
and `fetch.resolve_scrape_workers` all treat **blank as unset**, not as an invalid
value to warn about.

The one deliberate exception is `DATA_DIR`: compose reads it for the `/data` bind mount
and the app never sees it (the DB path is hard-coded), so it stays out of
`environment:`.
