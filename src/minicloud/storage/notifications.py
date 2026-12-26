"""Which functions a bucket's new objects trigger.

https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-filtering.html
"""

import itertools
from collections.abc import Sequence
from urllib.parse import unquote_plus

from minicloud.storage.errors import InvalidNotifications
from minicloud.storage.models import Notification

# https://docs.aws.amazon.com/general/latest/gr/s3.html
_MAX_NOTIFICATIONS = 100
_MAX_FILTER = 1024
_MAX_ID = 255


def check_notifications(notifications: Sequence[Notification]) -> None:
    if len(notifications) > _MAX_NOTIFICATIONS:
        raise InvalidNotifications(f"A bucket may have {_MAX_NOTIFICATIONS} notifications.")
    if len({notification.id for notification in notifications}) != len(notifications):
        raise InvalidNotifications("Each notification must have a different ID.")
    for notification in notifications:
        if len(notification.id) > _MAX_ID:
            raise InvalidNotifications(f"An ID may have {_MAX_ID} characters.")
        for value in (notification.prefix, notification.suffix):
            if value is not None and len(value) > _MAX_FILTER:
                raise InvalidNotifications(f"A filter may have {_MAX_FILTER} characters.")
    decoded = [_decode(notification) for notification in notifications]
    for (prefix, suffix), (other_prefix, other_suffix) in itertools.combinations(decoded, 2):
        # Some key has both prefixes only if one starts with the other, and the same for suffixes.
        if (prefix.startswith(other_prefix) or other_prefix.startswith(prefix)) and (
            suffix.endswith(other_suffix) or other_suffix.endswith(suffix)
        ):
            raise InvalidNotifications("Two notifications have filters that overlap.")


def find_match(notifications: Sequence[Notification], key: str) -> Notification | None:
    """The one that a key triggers. There can't be two, because their filters don't overlap."""
    for notification in notifications:
        prefix, suffix = _decode(notification)
        if key.startswith(prefix) and key.endswith(suffix):
            return notification
    return None


def _decode(notification: Notification) -> tuple[str, str]:
    """The prefix and suffix as they appear in keys. A missing one is the same as an empty one."""
    try:
        return (
            unquote_plus(notification.prefix or "", errors="strict"),
            unquote_plus(notification.suffix or "", errors="strict"),
        )
    except UnicodeDecodeError:
        raise InvalidNotifications("A filter must be URL-encoded UTF-8.") from None
