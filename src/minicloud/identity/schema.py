"""The identity component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 3
    """
    -- Users and roles. Names that differ only in case are the same name, but only for ASCII,
    -- which is all that names may contain.
    CREATE TABLE entities (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('user', 'role')),
        name TEXT NOT NULL COLLATE NOCASE,
        trust_policy TEXT,
        created_at INTEGER NOT NULL,
        UNIQUE (kind, name)
    ) STRICT;

    -- Without ON DELETE CASCADE, a user or role that still has any of these can't be deleted.
    CREATE TABLE access_keys (
        id TEXT PRIMARY KEY,
        secret TEXT NOT NULL,
        user TEXT NOT NULL REFERENCES entities (id),
        created_at INTEGER NOT NULL
    ) STRICT;
    CREATE INDEX access_keys_of_user ON access_keys (user, id);

    CREATE TABLE policies (
        entity TEXT NOT NULL REFERENCES entities (id),
        name TEXT NOT NULL,
        document TEXT NOT NULL,
        PRIMARY KEY (entity, name)
    ) STRICT;
    """,
]
