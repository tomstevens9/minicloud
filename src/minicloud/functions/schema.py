"""The functions component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 5
    """
    CREATE TABLE functions (
        name TEXT PRIMARY KEY,
        handler TEXT NOT NULL,
        role TEXT NOT NULL,
        timeout INTEGER NOT NULL,
        memory INTEGER NOT NULL,
        environment TEXT NOT NULL,
        code_file TEXT NOT NULL UNIQUE,
        code_size INTEGER NOT NULL,
        code_sha256 TEXT NOT NULL,
        -- In milliseconds
        modified_at INTEGER NOT NULL
    ) STRICT;
    """,
    # Milestone 8. Only the latest of each function are kept.
    """
    CREATE TABLE invocations (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        function TEXT NOT NULL REFERENCES functions ON DELETE CASCADE,
        request_id TEXT NOT NULL,
        failed INTEGER NOT NULL,
        log BLOB NOT NULL,
        -- In milliseconds
        ended_at INTEGER NOT NULL
    ) STRICT;
    CREATE INDEX invocations_by_function ON invocations (function);
    """,
]
