"""The databases component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 10
    """
    CREATE TABLE instances (
        name TEXT PRIMARY KEY,
        resource_id TEXT NOT NULL UNIQUE,
        -- Where its files are
        directory TEXT NOT NULL UNIQUE,
        class TEXT NOT NULL,
        -- In GiB
        storage INTEGER NOT NULL,
        user TEXT NOT NULL,
        database TEXT,
        port INTEGER NOT NULL UNIQUE,
        version TEXT NOT NULL,
        -- In milliseconds
        created_at INTEGER NOT NULL,
        -- What it should be: running, stopped or deleted
        goal TEXT NOT NULL,
        -- Whether PostgreSQL has been set up, with the user and database
        ready INTEGER NOT NULL,
        -- What PostgreSQL should store for the password, until it does
        verifier TEXT
    ) STRICT;
    """,
]
