---
paths:
  - ".github/**"
  - "release.config.cjs"
  - "tools/release/**"
---

# CI, releases and GitHub's security features

How `main`, `next` and the release workflow fit together is in
`docs/agents/releases.md`.

## The release job

`release.yml` runs semantic-release itself: `actions/setup-node` on Node 26 (its
floor), `npm ci` of `tools/release`, then `tools/release/run.mjs`, which runs it with
`release.config.cjs` and writes the `new_release_*` outputs the image job reads. No
semantic-release action: those run on GitHub's action-runtime Node, below that floor.

semantic-release depends on its npm publish plugin, which bundles the whole npm CLI
(and its tar, glob and minimatch, which Dependabot alerts on) though the config never
loads it. `tools/release/package.json` therefore installs `npm-plugin-stub` in its
place: a direct `file:` dependency plus a `$` override, the only shape `npm ci`
accepts. The stub throws on import, so configuring the npm plugin fails loudly until
the stub is removed.

CI never runs a release, so a release-tooling major is tried offline before it merges:
a dry run of the commit-analyzer and release-notes-generator on a scratch bare clone
(`repositoryUrl: file://…`, `dryRun: true`, `ci: false`, a tag or two deleted so there
is something to release), in a `node:26` container (it needs git), once on the old
`tools/release` and once on the new. The two release notes must match: preset 10
silently ignored the old `hidden` key and showed every hidden section.

GitHub's security features, all free on a public repo, run beside the pre-commit hooks:

- **CodeQL** (`codeql.yml`): Python and the workflow files themselves (the `actions`
  language), on pushes and PRs to `main` and `next` and weekly. It is a workflow file
  rather than GitHub's default setup so its actions are pinned and bumped like the
  rest. Alerts land in the Security tab, where Copilot Autofix proposes fixes for the
  languages it covers.
- **Dependency review** (`dependency-review.yml`): fails the check on a PR that adds a
  dependency with a known vulnerability (a red check, not a merge block: `main`
  requires no status checks).
- **Repo settings, not files:** Dependabot alerts and security updates
  (`dependabot.yml` only drives the scheduled version bumps), secret scanning with push
  protection, and private vulnerability reporting, which `SECURITY.md` points reporters
  to. They live only in the repo's settings, so `gh api` is how to check or restore
  them.
- **Image provenance:** `docker-build.yml` signs SLSA build provenance for every image
  it pushes (`actions/attest`). That needs `id-token` and `attestations` write, which
  every workflow calling `docker-build.yml` must grant its calling job: a reusable
  workflow can't hold more than its caller gives it, and the call fails at startup if
  it asks for more.
