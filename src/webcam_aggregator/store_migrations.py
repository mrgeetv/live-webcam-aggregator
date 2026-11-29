"""The store's schema, as the steps that build it.

Step i, the tuple's i-th entry, takes `PRAGMA user_version` i to i + 1; `store` runs
every step after a DB's version in one transaction. Append only: a released step is
never edited, because a self-hoster's DB may sit at any earlier version.
"""

MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (  # 0 -> 1
        # One row per source: its last finished refresh's raw outcome and the
        # empty-guard's state. No foreign key from kept_cam: rows for a source the
        # code no longer has stay on disk untouched.
        """CREATE TABLE source (
            name TEXT PRIMARY KEY,
            last_refresh_at INTEGER NOT NULL,
            last_refresh_seconds REAL NOT NULL,
            discovered INTEGER NOT NULL,
            raw_kept INTEGER NOT NULL,
            crashed INTEGER NOT NULL,
            status TEXT NOT NULL,
            guard_last_count INTEGER,
            guard_shrink_streak INTEGER NOT NULL
        ) STRICT""",
        # Each source's kept set, replaced whole after each refresh. `pos`
        # keeps the set's order, which the merge's ties break on.
        """CREATE TABLE kept_cam (
            source TEXT NOT NULL,
            pos INTEGER NOT NULL,
            title TEXT NOT NULL,
            angle_key TEXT,
            category TEXT,
            source_page_url TEXT NOT NULL,
            target_url TEXT NOT NULL,
            predisc_key TEXT,
            name_rank INTEGER,
            PRIMARY KEY (source, pos)
        ) STRICT""",
    ),
    (  # 1 -> 2
        # The discovery cache: one row per page a scraper's index lists, and the
        # page record its last fetch left. fetched_at NULL means no record (never
        # fetched, or evicted): fetch it first. A record with no page_cam rows is a
        # page that held no cams.
        """CREATE TABLE page (
            source TEXT NOT NULL,
            page_url TEXT NOT NULL,
            fetched_at INTEGER,
            due_at INTEGER,
            failures INTEGER NOT NULL DEFAULT 0,
            record_version TEXT,
            PRIMARY KEY (source, page_url)
        ) STRICT""",
        # The cams a page record holds, titled; `pos` keeps the page's order.
        """CREATE TABLE page_cam (
            source TEXT NOT NULL,
            page_url TEXT NOT NULL,
            pos INTEGER NOT NULL,
            title TEXT NOT NULL,
            angle_key TEXT,
            category TEXT,
            target_url TEXT NOT NULL,
            predisc_key TEXT,
            PRIMARY KEY (source, page_url, pos),
            FOREIGN KEY (source, page_url) REFERENCES page (source, page_url)
                ON DELETE CASCADE
        ) STRICT""",
    ),
    (  # 2 -> 3
        # The name a source's own index gives a page, for an index read less often
        # than the pages it lists (windy's grid scan).
        "ALTER TABLE page ADD COLUMN listed_title TEXT",
        # When that index is due to be read again, and how many reads in a row came
        # back under half its size. Its own table, since a `source` row exists only
        # once a refresh has been accepted.
        """CREATE TABLE page_index (
            source TEXT PRIMARY KEY,
            due_at INTEGER NOT NULL,
            shrunk_reads INTEGER NOT NULL DEFAULT 0
        ) STRICT""",
    ),
    (  # 3 -> 4
        # Each copy's own id -> the id its cam was last served under, so a cam keeps
        # its id when the copy it came from leaves the merge; `last_seen` (unix
        # seconds) ages out the copies that stay gone.
        """CREATE TABLE cam_alias (
            copy_id TEXT PRIMARY KEY,
            cam_id TEXT NOT NULL,
            last_seen INTEGER NOT NULL
        ) STRICT, WITHOUT ROWID""",
    ),
)
