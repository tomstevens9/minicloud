"""The services component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 13
    """
    CREATE TABLE clusters (
        name TEXT PRIMARY KEY,
        -- It stays visible after that, because the provider waits until it sees it.
        deleted INTEGER NOT NULL DEFAULT 0
    ) STRICT;

    CREATE TABLE definitions (
        family TEXT NOT NULL,
        revision INTEGER NOT NULL,
        -- JSON. See definitions.py.
        settings TEXT NOT NULL,
        registered_at INTEGER NOT NULL,
        deregistered_at INTEGER,
        PRIMARY KEY (family, revision)
    ) STRICT;

    CREATE TABLE services (
        cluster TEXT NOT NULL REFERENCES clusters (name),
        name TEXT NOT NULL,
        family TEXT NOT NULL,
        revision INTEGER NOT NULL,
        desired_count INTEGER NOT NULL,
        status TEXT NOT NULL,
        deployment TEXT NOT NULL,
        client_token TEXT,
        -- JSON, with the ID and digest for each container, once this deployment has found them.
        images TEXT,
        created_at INTEGER NOT NULL,
        deployed_at INTEGER NOT NULL,
        PRIMARY KEY (cluster, name),
        FOREIGN KEY (family, revision) REFERENCES definitions (family, revision)
    ) STRICT;
    """,
]
