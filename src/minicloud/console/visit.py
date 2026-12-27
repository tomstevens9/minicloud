"""One request from someone who is signed in, as the pages see it."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from starlette.requests import Request

from minicloud.console.errors import NotAllowed
from minicloud.events import Events
from minicloud.functions import Functions
from minicloud.identity import AccessKey, Identity
from minicloud.services import Services
from minicloud.storage import Storage

# How many entries a list has on one page.
PAGE_SIZE = 100


@dataclass(frozen=True)
class Visit:
    identity: Identity
    storage: Storage
    functions: Functions
    events: Events
    services: Services
    region: str
    request: Request
    request_id: str
    key: AccessKey
    names: Sequence[str]
    """The parts of the path that say what the page is about, such as a bucket."""
    query: Mapping[str, str]

    def allows(self, action: str, resource: str) -> bool:
        """Whether the person may perform an action on an ARN. It may block on the disk."""
        return self.identity.is_allowed(self.key, action, resource)

    def require(self, action: str, resource: str) -> None:
        if not self.allows(action, resource):
            raise NotAllowed(action)
