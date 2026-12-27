"""The parameters component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 11
    """
    CREATE TABLE parameters (
        name TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        -- Whether the value is shown only to those who ask for it
        secret INTEGER NOT NULL,
        description TEXT NOT NULL,
        version INTEGER NOT NULL,
        -- In milliseconds
        modified_at INTEGER NOT NULL
    ) STRICT;
    """,
]
