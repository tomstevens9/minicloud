"""Starts the server: python -m minicloud --data-dir DIR --port PORT"""

import os
import sys

import uvicorn

from minicloud.gateway import Gateway
from minicloud.identity import AccessKey, Identity
from minicloud.logs import configure_logging
from minicloud.settings import SettingsError, load_settings
from minicloud.storage import DataDirectoryInUse, NewerDataDirectory, Storage


def main() -> None:
    try:
        settings = load_settings(sys.argv[1:], os.environ)
    except SettingsError as error:
        sys.exit(f"minicloud: {error}")

    configure_logging()
    # Everything the server creates is readable only by its own user.
    os.umask(0o077)
    try:
        storage = Storage(settings.data_dir / "storage")
    except DataDirectoryInUse:
        sys.exit(f"minicloud: another server is already using {settings.data_dir}")
    except NewerDataDirectory:
        sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")

    admin = AccessKey(settings.admin_access_key_id, settings.admin_secret_access_key)
    uvicorn.run(
        Gateway(Identity(admin), storage, settings.region),
        host=settings.host,
        port=settings.port,
        lifespan="off",
        ws="none",
        log_config=None,
        log_level="warning",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        # Shorter than most supervisors wait before killing a process.
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
