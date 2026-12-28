"""Reasons the services component refuses a request. The messages are meant for the client."""


class ServicesError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidSetting(ServicesError):
    """A name or setting that can't be used."""


class InvalidDefinition(ServicesError):
    """A task definition that makes no sense, doesn't exist, or can't be used any more."""


class ClusterNotFound(ServicesError):
    pass


class ClusterNotEmpty(ServicesError):
    """A cluster still has services."""


class ServiceNotFound(ServicesError):
    pass


class ServiceNotActive(ServicesError):
    """A service that is being deleted, or has been."""


class TaskNotFound(ServicesError):
    pass


class ServicesUnavailable(ServicesError):
    """This machine can't run containers. The message is for the person who looks after it."""
