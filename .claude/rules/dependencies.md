---
paths:
  - "pyproject.toml"
  - "uv.lock"
  - "Dockerfile"
  - "docker-compose.yml"
  - ".python-version"
  - "pyrightconfig.json"
  - ".pre-commit-config.yaml"
  - ".github/**"
  - "tools/release/**"
  - "scripts/base_images.py"
  - "scripts/check-python-version.sh"
  - "scripts/check_hadolint_pin.py"
---

# Dependencies, the Python version and base images

## Adding or updating a versioned dependency

Python packages, GitHub Actions, pre-commit hooks, Docker images and the rest:

1. Find the GitHub repo (WebSearch if the URL is unknown).
2. Get the latest version: `gh release list --repo owner/repo --limit 5`, or the
   GitHub releases page as a fallback.
3. If the version can't be verified from GitHub, stop and ask the user to confirm.

Pin a new dependency to the latest version unless the user named one. An existing one
that is behind gets surfaced and asked about, never bumped on the side (it may also be
vulnerable). Change a Python dependency with `uv add <pkg>==<version>` (`--dev` for
tooling), which updates `pyproject.toml` and `uv.lock` together.

## What keeps each pin current once it's in

`.github/dependabot.yml` unless noted:

| Pin | Updated by |
| --- | --- |
| `pyproject.toml` dependencies + `uv.lock` | Dependabot uv, daily (yt-dlp skips the cooldown), transitive pins included; the `dev` group, which holds every Python tool the hooks run, bumps as `chore(deps)` |
| workflow `uses:` | Dependabot github-actions (codeql-action's steps in one group: they must share a version) |
| `.pre-commit-config.yaml` `rev:` | Dependabot pre-commit (it skips `repo: local` hooks, so a non-Python tool goes in its upstream hook repo; a Python one goes in the `dev` group and runs as a local `uv run` hook) |
| hadolint's `entry:` image tag | by hand, in that Dependabot PR: `check-hadolint-pin` fails it until the tag matches `rev:` |
| semantic-release + plugins | Dependabot npm on `tools/release/package.json` and its lockfile (not under `.github/`: Dependabot refuses npm changes there), which `release.yml` installs; majors by hand (`.claude/rules/ci.md`) |
| deno and uv `FROM`s | Dependabot docker (deno majors held) |
| DHI python bases: same-tag patches | `base-images.yml` rebuild (below) |
| DHI python bases, `.python-version`, compose, pyright, `requires-python`: version bumps | by hand, prompted by `base-images.yml`'s issue (below) |

## Bumping the Python version

`.python-version` is the source of truth; the `check-python-version` pre-commit hook
validates the rest against it.

1. Update `.python-version`.
2. Update the `Dockerfile` `ARG RUNTIME_IMAGE` (`dhi.io/python:{version}-alpine{alpine}`)
   and `ARG BUILD_IMAGE` defaults to match. An Alpine-only bump is just this step and
   the next.
3. Update `docker-compose.yml`'s `RUNTIME_IMAGE` and `BUILD_IMAGE` args
   (`python:{version}-alpine{alpine}`, on the Dockerfile's Alpine release: its SQLite
   must meet the store's 3.51.3 floor, which is why it is Alpine).
4. Update `pyrightconfig.json`'s `pythonVersion`.
5. Update `pyproject.toml`'s `requires-python` (`=={version}.*`), then run `uv lock`
   (the lock records it, and the `uv-lock` hook fails the commit until it does).
6. Test the Docker build before committing.

CI's uv installs the Python that `.python-version` names.

## Base image updates

How the daily refresh works is in DEVELOPMENT's *Base Image Updates*. The invariants
that are easy to break:

- **The image records what it was built from.** `docker-build.yml` stamps the bases'
  digests (`scripts/base_images.py label`, resolved *before* the build, so a base
  pushed mid-build costs an extra rebuild, never a missed one) and the revision it
  checked out. `base_images.py` owns that label's format for both writer and reader.
- **Release builds build their tag**, not the pushed commit: the refresh rebuilds when
  `:latest`'s revision isn't the latest release tag's commit. That same check heals a
  refresh that raced a release and pushed the older code. It is why the two workflows
  share no concurrency group: a queued run cancels the group's pending one, which
  could drop a release's build.
- **The rebuild checks out the release tag**, while the reusable workflow and its steps
  come from main, so the daily check runs main's workflow against the release's
  `scripts/base_images.py`. Change that script's commands only in a releasing commit
  (`fix`/`feat`): otherwise the check fails daily until the next release ships one
  that matches.
- **Every step that calls a registry runs `shell: bash`.** An unset `shell` is
  `bash -e` with no pipefail, so a failed lookup piped into the next command reads as
  empty output: no rebuild, or the newer-tags issue closed.
- **Dependabot only reads a `FROM` that names its image**, never one from an ARG, and
  matches a tag's suffix exactly (`-alpine3.N` never offers `-alpine3.N+1`). So deno's
  `FROM` is written out for Dependabot (majors held: a new deno major can break the
  yt-dlp-ejs solver, which the offline suite can't see), and the python bases stay
  behind ARGs (compose swaps them for local builds) with the newer-tags issue standing
  in for Dependabot.
