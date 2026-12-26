"""The storage component's tables. See minicloud.database for how the steps are used."""

STEPS = [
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
    # Milestone 3 added the identity component, which has a database of its own. Nothing changes
    # here, but servers from milestone 2 look only at this version. They must refuse the data,
    # because they would ignore its users.
    "",
    # Milestone 4 can back up a running server, which waits to remove files until the backup is
    # done. A server from milestone 3 would not wait, so it must refuse the data.
    "",
    # Milestone 5 added the functions component. A server from milestone 4 would leave functions out
    # of its backups without saying so, so it must refuse the data.
    "",
    # Milestone 6: new objects can trigger functions.
    """
    -- The filters are URL-encoded, as they were given. NULL means that there was none.
    CREATE TABLE notifications (
        bucket TEXT NOT NULL REFERENCES buckets (name) ON DELETE CASCADE,
        position INTEGER NOT NULL,
        id TEXT NOT NULL,
        function TEXT NOT NULL,
        prefix TEXT,
        suffix TEXT,
        PRIMARY KEY (bucket, position),
        UNIQUE (bucket, id)
    ) STRICT;

    -- What has happened, until the events component has a copy. The numbers are never used again,
    -- so that a later event for a key always has a greater one.
    CREATE TABLE events (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        function TEXT NOT NULL,
        notification TEXT NOT NULL,
        bucket TEXT NOT NULL,
        key BLOB NOT NULL,
        size INTEGER NOT NULL,
        etag TEXT NOT NULL,
        upload TEXT,
        principal TEXT NOT NULL,
        address TEXT NOT NULL,
        request TEXT NOT NULL,
        -- In milliseconds
        happened_at INTEGER NOT NULL
    ) STRICT;
    """,
]
