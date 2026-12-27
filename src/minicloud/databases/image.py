"""The image that instances run in: PostgreSQL, with pgvector.

Only minor updates come with a newer image. Files of another major version can't be used, so a
later one needs an image, and a name, of its own.
"""

from minicloud import container_image
from minicloud.container_image import Image
from minicloud.databases.errors import DatabasesUnavailable
from minicloud.podman import PodmanUnavailable, podman

# Trusted extensions can be installed by whoever owns a database, not only by a superuser. See
# https://www.postgresql.org/docs/18/extend-extensions.html
#
# apt downloads as the user _apt otherwise, whose group is too high a number for a machine that is a
# container itself. See deploy/add-user-ids.sh.
_INSTALL = """
export DEBIAN_FRONTEND=noninteractive
echo 'APT::Sandbox::User "root";' > /etc/apt/apt.conf.d/minicloud
apt-get update -qq
apt-get install -y -qq --no-install-recommends postgresql-18-pgvector
rm -rf /var/lib/apt/lists/*
echo 'trusted = true' >> /usr/share/postgresql/18/extension/vector.control
"""

IMAGE = Image(
    name="localhost/minicloud-postgres18:1",
    base="docker.io/library/postgres:18-trixie",
    label="minicloud.image=postgres18",
    install=["bash", "-euc", _INSTALL],
)


async def build_image(*, update: bool = False) -> bool:
    """Build the image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    try:
        return await container_image.build(IMAGE, update=update)
    except PodmanUnavailable as error:
        raise DatabasesUnavailable(str(error)) from error


async def postgres_version() -> str:
    """The version of PostgreSQL in the image, such as 18.7."""
    await container_image.require(IMAGE, "databases")
    # PostgreSQL's own image sets this, to a package's version, such as 18.7-1.pgdg13+5.
    template = "{{range .Config.Env}}{{println .}}{{end}}"
    listing = await podman("image", "inspect", f"--format={template}", IMAGE.name)
    for line in listing.splitlines():
        name, _, value = line.partition("=")
        if name == "PG_VERSION":
            return value.partition("-")[0]
    raise PodmanUnavailable("the image for databases doesn't say which PostgreSQL it has")
