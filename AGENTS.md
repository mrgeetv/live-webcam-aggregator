# Live Webcam Aggregator

CLAUDE.md is a symlink to this file: edit AGENTS.md.

This file holds what every task needs. The rest sits beside the code it governs, in
**`.claude/rules/*.md`**: each names the files it covers in its `paths:` frontmatter,
and Claude Code loads it when a matching file is read or edited (any other agent: read
the matching rules before changing those files). `.claude/rules/sites/` holds one file
per site: how it's enumerated, what it serves, and what has bitten.

Work that opens no code file never triggers those loads, so these tasks start by
reading their docs:

| Task | Read first |
| --- | --- |
| Diagnosing a source or stream from logs, `/health` or the store | `.claude/rules/diagnostics.md`, `DEVELOPMENT.md` (*Debugging*), the site's `.claude/rules/sites/<site>.md` |
| Merging a PR, starting a breaking change, syncing `main` into `next` | `docs/agents/releases.md` |
| A failing CI run or release | `.claude/rules/ci.md`, `docs/agents/releases.md` |
| Calling the YouTube Data API by hand (a query, a measurement) | `.claude/rules/youtube.md`: what each call costs in quota |
| Setup, running the tests | `DEVELOPMENT.md` |

**Leave the repo better than you found it.** Fix what you touch rather than building on
known-bad code, and name any wart you leave for a separate change so it gets decided.

## How the app works

Two phases, decoupled by the live catalogue (`app.LiveCatalogue`):

1. **Per-source refreshes** (`catalogue.Scheduler`, `.claude/rules/catalogue.md`). Each
   source refreshes on its own interval: it discovers `Candidate`s, liveness probes
   them at build time, a per-source empty-guard keeps the last good set when a source
   collapses, and `dedupe()` merges every source's kept set into `CatalogueEntry`s with
   stable ids. Each refresh is saved to the SQLite store (`.claude/rules/store.md`), so
   a restart serves at once.
2. **On-demand serve** (`serving.py` + the `app.py` handler,
   `.claude/rules/serving.md`). The playlist holds stable `/stream/<id>` URLs. On play,
   `ResolveCache` resolves the upstream via `Registry` → `Extractor` with a fresh token
   and proxies the HLS manifest; segments go straight to the CDN except for listed
   hosts.

`build_app()` in `app.py` is the wiring seam, with its parts in the helpers beside it
(`_build_resolvers`, `_build_sources`).

| To add | Start at | Rule |
| --- | --- | --- |
| a source | the `Source` protocol, `sources/base.py` | `sources.md`, then a new `sites/<site>.md` |
| an extractor | the `Extractor` protocol, `extractors/base.py` | `extractors.md` |
| a category mapping | `categories._MAP` | `categories.md` |
| a config or env var | `config.py` | `config.md` |
| a schema change | `store_migrations.MIGRATIONS` | `store.md` |

## Invariants every change keeps

- **Every outbound fetch goes through a `Fetcher`**: the SSRF guard, DNS pinning, the
  byte cap and pacing live there (`.claude/rules/fetch.md`). Serve-time fetchers stay
  unpaced.
- **Which site a URL is on is decided by `hosts.on_host`**, never a substring match.
- **Logs carry hostnames in aggregates and full URLs only through
  `serving.loggable()`.** A googleapiclient error is logged as
  `type(exc).__name__` plus `logging_redaction.scrub(str(exc))`, since its text
  carries `YOUTUBE_API_KEY` (`.claude/rules/diagnostics.md`).
- **Liveness is a build-time probe and the serve-time resolve is separate and fresh**
  (tokens expire). They stay two steps.
- **A regex over a fetched body stays linear**: one quadratic match stalls the whole
  process (`.claude/rules/regex.md`).

## Docs move with the code

A change that alters how the app works updates its docs in the same change: the rule
file that covers it (or this file, for the overview above), `README.md` for users,
`DEVELOPMENT.md` for contributors, and `.env.example` for config. A change whose docs
lag isn't finished. Each fact lives in one place: before adding one, find where it
already sits and sharpen that.

## Tests

- Files are `*_test.py` (the `name-tests-test` hook rejects `test_*.py`).
- The suite is **fully offline**: sources, resolvers and the HTTP handler run against
  injected fakes and real sockets on port 0.
- `tests/repo_hygiene_test.py` guards what ships in a public repo: shipped source and
  tests carry no dates, no named operator infrastructure (VPNs, uptime tooling, the
  edge proxy), and nothing shaped like a real Google API key. A comment states the
  hazard, never the incident.
- The gate is `pre-commit` (pytest plus a coverage floor, gated by `files:`) and the
  same checks in CI. The Python hooks (ruff, pytest, basedpyright, vulture) run through
  `uv run --locked`, so no venv activation is needed to commit.

## Git

- **Every change gets its own branch from a freshly pulled `main`.** A `PreToolUse`
  hook (`.claude/hooks/block-commit-to-main.sh`) blocks `git commit` on `main`,
  `master` or `next`, in a worktree too. A breaking change held for the next major
  branches from `next` instead (`docs/agents/releases.md`).
- **Commits are `type(scope): description`.** The scopes (`conventional-pre-commit`
  enforces the list): `docker` (Dockerfile, compose), `api` (YouTube API), `playlist`
  (M3U8 generation), `scraper` (sources, extraction, yt-dlp), `config` (env vars),
  `deps`, `ci`, `docs`.
- **Types and releases:** `feat` bumps the minor; `fix`, `perf`, `revert` and
  `refactor` bump the patch. `docs`, `style`, `test`, `build` and `ci` release nothing.
  `chore` releases nothing but is listed in the changelog under *Maintenance*: it is
  how Dependabot's `chore(deps)` action bumps get recorded, since they ship in an image
  without cutting a release.
- **Pre-commit findings go to the user**, whatever their kind (permissions, line
  length, formatting): present them and let the user choose fix, ignore or configure.
  `.pre-commit-config.yaml` lists the hooks; ruff's and vulture's settings, with the
  reason for every ignored rule, are in `pyproject.toml`. `ruff check` only reports:
  `uv run ruff check --fix` applies its safe fixes.

`.claude/settings.json` adds three editing reminders: on `pyproject.toml` (the
dependency rule in `.claude/rules/dependencies.md`), on any package module (its
`*_test.py`), and on a scraper (the `record_version` bump).

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues, driven with the `gh` CLI. See
`docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles map to same-named labels (`needs-triage`,
`needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See
`docs/agents/triage-labels.md`.

### Domain docs

Single-context: one root `GLOSSARY.md` plus `docs/adr/`, both created lazily. See
`docs/agents/domain.md`.
