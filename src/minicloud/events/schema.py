"""The events component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 6. All times are in milliseconds.
    """
    CREATE TABLE events (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        -- Storage's number for it, which says whether a copy of storage is older than the event.
        number INTEGER NOT NULL,
        function TEXT NOT NULL,
        -- JSON
        payload TEXT NOT NULL,
        queued_at INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        -- No attempt is made before this. 0 until the first has failed or been postponed.
        due_at INTEGER NOT NULL DEFAULT 0,
        -- About the last attempt that failed.
        error TEXT,
        log TEXT,
        -- Set when there will be no more attempts.
        failed_at INTEGER
    ) STRICT;
    -- The position is part of every index.
    CREATE INDEX events_by_time ON events (failed_at, due_at);
    """,
]
