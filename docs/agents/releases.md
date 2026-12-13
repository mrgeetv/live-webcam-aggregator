# Branches, merges and releases

Read this before merging a PR, or before any work on a breaking change.

## A breaking change goes through `next`

A breaking change held for the next major branches from **`next`** instead of `main`,
and its PR targets `next`. CI runs there too, and every merge publishes a prerelease
(`vX.0.0-beta.N`, image tags `:vX.0.0-beta.N` and `:beta` only, never `:latest` or
`:vN`; `release.config.cjs` and `release.yml`).

- The `!` goes on the first breaking PR into `next`, so its betas count towards the new
  major.
- Keep `next` current by merging `main` into it with a **merge commit**, never a squash
  or rebase: `next` must carry `main`'s own commits, or every later sync conflicts on
  them.
- To sync `main` into `next`, first wait for `main`'s release run to tag its latest
  commit (an untagged fix or feat reaching `next` publishes a stray beta). Then open the
  PR from a branch holding `main` plus one empty commit: `main`'s head is a
  `[skip ci]` release commit, so a PR straight from `main` runs no checks and `next`'s
  required check never reports.

## Shipping the major

The major ships when `next` is **squash-merged** to `main` (which requires linear
history) under a `feat(<scope>)!:` title, with a body naming the breaking changes: that
one commit is what semantic-release and the changelog read, and the betas' GitHub notes
keep the per-PR detail.

Then **delete `next`**, and branch it afresh from `main` when the following major's
work starts. Merging `main` back into the old `next` would break the next release: the
squash leaves `next`'s own commits outside the release's history, so semantic-release
counts their `!` again and publishes a bogus `v(N+1).0.0-beta.1`.

## Merging a PR

Squash with the title given explicitly:

```bash
gh pr merge <N> --squash --subject "<PR title> (#<N>)"
```

plus a `BREAKING CHANGE:` footer in `--body` for a major. The repo's squash title
setting takes a PR's lone commit title over the PR title, so a `!` added only to the PR
title is dropped and the release mis-versions.
