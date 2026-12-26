"""Keywords that a schedule's input can have, and what they stand for in each run.

https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html

They are inside JSON strings, and none of the values has a character that would need escaping.
"""

import secrets
from datetime import datetime


def fill_in_run(payload: str, arn: str, due: datetime) -> str:
    """Replace the keywords that are the same for every attempt."""
    return payload.replace("<aws.scheduler.schedule-arn>", arn).replace(
        "<aws.scheduler.scheduled-time>", due.strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def fill_in_attempt(payload: str, attempt: int) -> str:
    """Replace the keywords that differ between attempts."""
    return payload.replace("<aws.scheduler.execution-id>", secrets.token_hex(8)).replace(
        "<aws.scheduler.attempt-number>", str(attempt)
    )
