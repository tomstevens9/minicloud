"""The registry component's tables. See minicloud.database for how the steps are used."""

STEPS = [
    # Milestone 12
    """
    CREATE TABLE repositories (
        -- Never used again, so that an upload can't end up in a new repository with the same name
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL
    ) STRICT;

    -- Layers and the configurations of images
    CREATE TABLE layers (
        repository INTEGER NOT NULL REFERENCES repositories (id),
        digest TEXT NOT NULL,
        size INTEGER NOT NULL,
        file TEXT NOT NULL,
        PRIMARY KEY (repository, digest)
    ) STRICT;

    CREATE TABLE images (
        repository INTEGER NOT NULL REFERENCES repositories (id),
        digest TEXT NOT NULL,
        media_type TEXT NOT NULL,
        artifact_media_type TEXT,
        manifest BLOB NOT NULL,
        size INTEGER NOT NULL,
        pushed_at INTEGER NOT NULL,
        PRIMARY KEY (repository, digest)
    ) STRICT;

    -- What each image needs. The foreign keys make sure that nothing else removes it.
    CREATE TABLE image_layers (
        repository INTEGER NOT NULL,
        image TEXT NOT NULL,
        layer TEXT NOT NULL,
        PRIMARY KEY (repository, image, layer),
        FOREIGN KEY (repository, image) REFERENCES images (repository, digest) ON DELETE CASCADE,
        FOREIGN KEY (repository, layer) REFERENCES layers (repository, digest)
    ) STRICT;
    CREATE INDEX images_of_layer ON image_layers (repository, layer);

    -- The images that a list has, such as one for each processor
    CREATE TABLE listed_images (
        repository INTEGER NOT NULL,
        list TEXT NOT NULL,
        image TEXT NOT NULL,
        PRIMARY KEY (repository, list, image),
        FOREIGN KEY (repository, list) REFERENCES images (repository, digest) ON DELETE CASCADE,
        FOREIGN KEY (repository, image) REFERENCES images (repository, digest)
            DEFERRABLE INITIALLY DEFERRED
    ) STRICT;
    CREATE INDEX lists_of_image ON listed_images (repository, image);

    CREATE TABLE tags (
        repository INTEGER NOT NULL,
        tag TEXT NOT NULL,
        image TEXT NOT NULL,
        PRIMARY KEY (repository, tag),
        FOREIGN KEY (repository, image) REFERENCES images (repository, digest) ON DELETE CASCADE
    ) STRICT;
    CREATE INDEX tags_of_image ON tags (repository, image);
    """,
]
