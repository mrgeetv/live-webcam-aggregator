---
paths:
  - "src/webcam_aggregator/store.py"
  - "src/webcam_aggregator/store_migrations.py"
  - "src/webcam_aggregator/sources/page_cache.py"
  - "tests/store_test.py"
  - "tests/sqlite_owner_test.py"
---

# The store

`store.py` is a SQLite file at the hard-coded `/data/webcam-aggregator.db` holding only
re-derivable data, so losing it costs a cold start, never correctness. The one thing a
cold start can't rebuild is which id a merged cam was served under, so those may change
once.

## Connections and transactions

- `store` owns every connection, pragma and transaction; it is the only module that
  imports `sqlite3` (`tests/sqlite_owner_test.py` fails if another does). Other modules
  write SQL through its helpers.
- `Store.write(label, fn)` runs `fn` in one `BEGIN IMMEDIATE` transaction on the single
  write connection, behind a lock held for the whole transaction. On a SQLite error it
  rolls back, logs a WARNING and returns False, so the caller carries on in memory (a
  value SQLite can't encode, such as a lone surrogate, counts as a SQLite error).
- A failed write marks the store `failing` (/health's `store`, which turns `healthy`
  false) until a write under the same key commits (a source's page writes and refresh
  save share its name), so one source's good saves can't hide another's failures.
  Every later write is still attempted, so it heals with no restart.
- `Store.read` opens a fresh `query_only` connection per call.
- `autocommit=True` everywhere. `False` makes `BEGIN IMMEDIATE` impossible, no-ops
  `foreign_keys=ON` and pins read snapshots.
- Fetch, then write: a transaction never spans a network fetch.

## What writes when

- Page records commit as each page is taken, index rows when the index is read and
  evictions after liveness, through a source's own `PageCache` handle (its rows only);
  none of it reaches the playlist until that source's refresh is accepted.
- Those writes are `quiet=True` and keyed by the source, as the refresh save is: a
  failing store logs the first page write's error and then one count per refresh, not a
  WARNING per page, and the source's next good refresh save clears its `failing`.
- Playback never reads the store: `/stream` reads `LiveCatalogue` and `ResolveCache`
  only. The merge runs before the save, so a save that fails or raises can't hold it
  back.

## Schema

The schema is `store_migrations.MIGRATIONS`, append-only steps (step i is its i-th
entry) against `PRAGMA user_version`, all run in one transaction at startup. A released
step is frozen: a self-hoster's DB may sit at any earlier version, so a change is a new
step. `store_test` builds every earlier version from the steps and upgrades it, so a
new step is covered without a test.

## Opening: storeless and corrupt

`open_store` never fails startup. A store it can't use logs a WARNING saying why and
the app runs **storeless**: a throwaway temp-file DB, same code and pragmas, discarded
at exit. `app.stop_on_sigterm` deletes it, since a killed process runs no finalisers,
and each new storeless store sweeps up the directories of dead ones, told apart by an
`flock` the kernel drops with its process, touching only real directories it owns,
since the temp dir may be shared. Not `:memory:`, which WAL can't share across
connections. Storeless turns `healthy` false. The reasons:

- SQLite below 3.51.3 (its WAL-reset corruption bug);
- a directory or file the process can't write (the WARNING prints `chown` with the
  process's real uid:gid, says to mount a directory when nothing is mounted at /data,
  or names a read-only mount, where chown can't help);
- a `user_version` above `len(MIGRATIONS)`, a rolled-back image, whose file is left
  byte-identical so re-upgrading picks it back up;
- `journal_mode=WAL` not answering `wal` (SQLite keeps the old mode rather than
  raising);
- any other open error.

A **corrupt** DB is replaced, not run storeless: one that fails to open
(`SQLITE_CORRUPT`/`SQLITE_NOTADB`) or whose `quick_check` returns anything but a lone
`ok` (it reports damage as rows rather than raising) has its db, `-wal` and `-shm`
renamed with a `.corrupt-<time>` suffix, and a fresh store starts. The version and
damage checks run on a **read-only** connection before the write one opens: a writer's
close deletes the `-wal` and `-shm`, which are the evidence.
