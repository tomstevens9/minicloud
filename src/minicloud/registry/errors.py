"""Reasons the registry component refuses a request. The messages are meant for the client."""


class RegistryError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidName(RegistryError):
    """No repository can have this name."""


class RepositoryExists(RegistryError):
    pass


class RepositoryNotFound(RegistryError):
    pass


class RepositoryNotEmpty(RegistryError):
    pass


class ImageNotFound(RegistryError):
    """There is no image with a tag or digest."""


class LayerNotFound(RegistryError):
    """There is no layer or image configuration with a digest."""


class UploadNotFound(RegistryError):
    """An upload was finished, cancelled, or forgotten because nothing happened for long."""


class UploadInUse(RegistryError):
    """Another request is still sending a part of the same upload."""


class WrongPosition(RegistryError):
    """A part doesn't start where the last one ended."""

    def __init__(self, size: int) -> None:
        self.size = size
        """How much has arrived so far."""
        super().__init__(f"The next part must start at {size}.")


class InvalidDigest(RegistryError):
    """A digest is malformed, or isn't that of the content."""


class InvalidManifest(RegistryError):
    pass


class MissingContent(RegistryError):
    """A manifest lists something that the repository doesn't have."""


class NoSpaceForImages(RegistryError):
    pass
