"""The two ways AWS writes times."""

from datetime import datetime
from email.utils import format_datetime


def iso8601(time: datetime) -> str:
    """For XML."""
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def http_date(time: datetime) -> str:
    """For headers."""
    return format_datetime(time, usegmt=True)
