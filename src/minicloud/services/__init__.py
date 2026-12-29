"""Services: containers that keep running, and what they are made from.

Knows nothing about HTTP.
"""

from minicloud.services.containers import Outside
from minicloud.services.errors import (
    ClusterNotEmpty,
    ClusterNotFound,
    InvalidDefinition,
    InvalidSetting,
    ServiceNotActive,
    ServiceNotFound,
    ServicesError,
    ServicesUnavailable,
    TaskNotFound,
)
from minicloud.services.image import build_image
from minicloud.services.importing import import_volume
from minicloud.services.models import (
    Cluster,
    ContainerSettings,
    Definition,
    DefinitionSettings,
    Mount,
    Page,
    Service,
    Status,
    Task,
    TaskStatus,
    Volume,
)
from minicloud.services.schema import STEPS
from minicloud.services.service import Services
from minicloud.services.snapshot import remove_volume, snapshot

__all__ = [
    "STEPS",
    "Cluster",
    "ClusterNotEmpty",
    "ClusterNotFound",
    "ContainerSettings",
    "Definition",
    "DefinitionSettings",
    "InvalidDefinition",
    "InvalidSetting",
    "Mount",
    "Outside",
    "Page",
    "Service",
    "ServiceNotActive",
    "ServiceNotFound",
    "Services",
    "ServicesError",
    "ServicesUnavailable",
    "Status",
    "Task",
    "TaskNotFound",
    "TaskStatus",
    "Volume",
    "build_image",
    "import_volume",
    "remove_volume",
    "snapshot",
]
