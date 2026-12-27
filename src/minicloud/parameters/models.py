"""What the parameters component returns."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Parameter:
    name: str
    value: str = field(repr=False)
    """Only for those who may see it, if this is a secret."""
    secret: bool
    description: str
    """Empty if there is none."""
    version: int
    """Starts from 1, and grows by 1 with every change."""
    modified_at: datetime


@dataclass(frozen=True)
class Page:
    entries: Sequence[Parameter]
    truncated: bool
