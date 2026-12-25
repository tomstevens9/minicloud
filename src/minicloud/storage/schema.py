"""The database's tables, and how to bring those of older versions up to date.

The version is kept in SQLite's `user_version`. Never change a step that has been released: add
another one. New databases go through every step too, so upgrading is tested all the time.
"""

import sqlite3
from pathlib import Path

# Each step brings a database to the next version, starting from 0.
_STEPS = [
    # Milestone 1 recorded no version, so its tables may exist already.
    """
    CREATE TABLE IF NOT EXISTS buckets (
        name TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL
    ) STRICT;

    -- Keys are stored as UTF-8 bytes, because S3 sorts them that way.
    CREATE TABLE IF NOT EXISTS objects (
        bucket TEXT NOT NULL REFERENCES buckets (name),
        key BLOB NOT NULL,
        file TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        md5 TEXT NOT NULL,
        crc32 TEXT,
        content_type TEXT NOT NULL,
        content_encoding TEXT,
        metadata TEXT NOT NULL,
        modified_at INTEGER NOT NULL,
        PRIMARY KEY (bucket, key)
    ) STRICT;
    """,
    # Milestone 2: an object made by a multipart upload has several files.
    """
    ALTER TABLE objects RENAME TO old_objects;

    CREATE TABLE objects (
        bucket TEXT NOT NULL REFERENCES buckets (name),
        key BLOB NOT NULL,
        size INTEGER NOT NULL,
        etag TEXT NOT NULL,
        crc32 TEXT,
        content_type TEXT NOT NULL,
        content_encoding TEXT,
        metadata TEXT NOT NULL,
        modified_at INTEGER NOT NULL,
        PRIMARY KEY (bucket, key)
    ) STRICT;

    -- An object's contents are these files, one after another.
    CREATE TABLE object_files (
        bucket TEXT NOT NULL,
        key BLOB NOT NULL,
        position INTEGER NOT NULL,
        file TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        PRIMARY KEY (bucket, key, position),
        FOREIGN KEY (bucket, key) REFERENCES objects (bucket, key) ON DELETE CASCADE
    ) STRICT;

    INSERT INTO objects
    SELECT bucket, key, size, md5, crc32, content_type, content_encoding, metadata, modified_at
    FROM old_objects;
    INSERT INTO object_files SELECT bucket, key, 0, file, size FROM old_objects;
    DROP TABLE old_objects;

    -- Multipart uploads that have not been completed or aborted. Later ones have greater IDs.
    CREATE TABLE uploads (
        id TEXT PRIMARY KEY,
        bucket TEXT NOT NULL REFERENCES buckets (name),
        key BLOB NOT NULL,
        content_type TEXT NOT NULL,
        content_encoding TEXT,
        metadata TEXT NOT NULL,
        keep_crc32 INTEGER NOT NULL,
        started_at INTEGER NOT NULL
    ) STRICT;
    CREATE INDEX uploads_in_order ON uploads (bucket, key, id);

    CREATE TABLE parts (
        upload TEXT NOT NULL REFERENCES uploads (id) ON DELETE CASCADE,
        number INTEGER NOT NULL,
        file TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        md5 TEXT NOT NULL,
        crc32 TEXT NOT NULL,
        modified_at INTEGER NOT NULL,
        PRIMARY KEY (upload, number)
    ) STRICT;
    """,
]


class NewerDataDirectory(Exception):
    """The data was written by a newer version of minicloud, which this one can't understand."""


def open_database(path: Path) -> sqlite3.Connection:
    """Open a database and upgrade it. Each step happens completely or not at all."""
    database = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        # Before anything else, because nothing may be changed in a newer database.
        [version] = database.execute("PRAGMA user_version").fetchone()
        if version > len(_STEPS):
            raise NewerDataDirectory
        database.execute("PRAGMA journal_mode = WAL")
        # Flush every transaction to disk before reporting success.
        database.execute("PRAGMA synchronous = FULL")
        database.execute("PRAGMA foreign_keys = ON")
        for number, step in enumerate(_STEPS[version:], version + 1):
            # Closing the connection after an error undoes the transaction.
            database.executescript(
                f"BEGIN IMMEDIATE; {step} PRAGMA user_version = {number:d}; COMMIT;"
            )
    except BaseException:
        database.close()
        raise
    return database
