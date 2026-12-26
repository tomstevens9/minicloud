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
    # Milestone 7. Runs of schedules are events too, with the number 0, because storage has none for
    # them. All times are in milliseconds.
    """
    ALTER TABLE events ADD COLUMN schedule TEXT;
    -- The role that has to allow a scheduled run. Only the payload of these events has keywords.
    ALTER TABLE events ADD COLUMN role TEXT;
    CREATE TABLE schedules (
        name TEXT PRIMARY KEY,
        -- Identifies the request that created it.
        token TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        modified_at INTEGER NOT NULL,
        -- Intervals are counted from here.
        started_at INTEGER NOT NULL,
        -- When the latest run was due, if there has been one at the current times.
        last_due INTEGER,
        -- NULL if it is disabled, or will never run again.
        next_due INTEGER,
        -- JSON, with the fields of ScheduleSettings.
        settings TEXT NOT NULL
    ) STRICT;
    CREATE INDEX schedules_by_time ON schedules (next_due);
    """,
]
