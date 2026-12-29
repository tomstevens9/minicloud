"""The doc site, which `make docs` builds from the Markdown files.

SPEC.md: "The doc site builds from a clean checkout with every page included, and the build fails on
a broken internal link", and "It works without internet access". Building needs `uv` and `make`, and
the internet the first time.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urldefrag

import pytest
from playwright.sync_api import Browser

if TYPE_CHECKING:
    from conftest import Console, Installation

ROOT = Path(__file__).parents[2]

pytestmark = pytest.mark.timeout(400)


class Checkout:
    """A copy of what git would have, including changes that have not been committed yet."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        git = shutil.which("git")
        assert git
        command = [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        names = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True).stdout
        for name in filter(None, names.split("\0")):
            if (ROOT / name).is_file():
                (directory / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, directory / name)

    def build(self) -> subprocess.CompletedProcess[str]:
        make = shutil.which("make")
        assert make
        # The copy must not use or change this repository's own environment.
        environment = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
        environment["UV_PROJECT_ENVIRONMENT"] = str(self.directory / ".venv")
        return subprocess.run(
            [make, "docs"],
            check=False,
            cwd=self.directory,
            env=environment,
            capture_output=True,
            text=True,
        )

    def documents(self) -> list[Path]:
        """The Markdown files that SPEC.md says are in the site."""
        names = ["README.md", "SPEC.md", "PROGRESS.md", "CLAUDE.md"]
        return [
            *(self.directory / name for name in names),
            *(self.directory / "docs").rglob("*.md"),
        ]


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Checkout:
    """One that has been built. Tests that change a file put it back."""
    checkout = Checkout(tmp_path_factory.mktemp("checkout"))
    result = checkout.build()
    assert result.returncode == 0, result.stdout + result.stderr
    assert (checkout.directory / "site" / "index.html").is_file()
    return checkout


@pytest.fixture
def change(checkout: Checkout) -> Iterator[Callable[[str, str], None]]:
    """Adds text to the end of a file, until the test ends."""
    originals: dict[Path, str] = {}

    def change(name: str, text: str) -> None:
        path = checkout.directory / name
        originals.setdefault(path, path.read_text())
        path.write_text(f"{path.read_text()}\n\n{text}\n")

    yield change
    for path, original in originals.items():
        path.write_text(original)


def title(document: Path) -> str:
    found = re.search(r"^# (.*)$", document.read_text(), re.M)
    assert found, f"{document} has no title"
    return found[1]


def test_every_document_is_reached_from_the_console_without_internet(
    checkout: Checkout,
    installation: Installation,
    browser: Browser,
    open_console: Callable[..., Console],
) -> None:
    """Follows every link in the site, starting at the console's."""
    requested: list[str] = []
    missing: list[str] = []
    with installation.run(docs_dir=checkout.directory / "site") as server:
        console = open_console(server)
        page = console.page

        def only_the_server(route: Any) -> None:
            url = route.request.url
            requested.append(url)
            if url.startswith(server.management_url):
                route.continue_()
            else:
                route.abort()

        page.context.route("**/*", only_the_server)
        page.on(
            "response",
            lambda response: missing.append(response.url) if response.status >= 400 else None,
        )
        console.sign_in()
        console.link("Documentation").click()
        page.wait_for_url(f"{server.management_url}/docs/**")

        titles = set()
        waiting, seen = [urldefrag(page.url)[0]], set()
        while waiting:
            url = waiting.pop()
            if url in seen:
                continue
            seen.add(url)
            page.goto(url)
            titles.update(page.get_by_role("heading", level=1).all_inner_texts())
            links = page.locator("a[href]").evaluate_all("links => links.map(link => link.href)")
            for link in links:
                address, fragment = urldefrag(link)
                if address.startswith(f"{server.management_url}/docs/"):
                    waiting.append(address)
                if address == url and fragment:
                    # Attribute selectors work for any name.
                    assert page.locator(f'[id="{fragment}"]').count(), link

        expected = {title(document) for document in checkout.documents()}
        assert {name for name in expected if not any(name in shown for shown in titles)} == set()

    assert missing == []
    assert [url for url in requested if not url.startswith(server.management_url)] == []


def test_doc_site_needs_no_sign_in(
    checkout: Checkout, installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(docs_dir=checkout.directory / "site") as server:
        page = open_console(server).page
        response = page.goto(f"{server.management_url}/docs/")
        assert response
        assert response.status == 200
        assert page.get_by_role("heading", level=1).first.is_visible()


def test_server_without_a_doc_site_says_so(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run() as server:
        page = open_console(server).page
        response = page.goto(f"{server.management_url}/docs/")
        assert response
        assert response.status == 404
        assert "make docs" in page.content()


@pytest.mark.parametrize(
    ("document", "link"),
    [
        ("README.md", "[broken](docs/missing.md)"),
        ("README.md", "[broken](docs/operations.md#missing-section)"),
        ("docs/operations.md", "[broken](../missing.md)"),
        ("docs/operations.md", "[broken](#missing-section)"),
    ],
    ids=["file", "section-of-another", "file-from-docs", "own-section"],
)
def test_broken_link_fails_the_build(
    checkout: Checkout, change: Callable[[str, str], None], document: str, link: str
) -> None:
    change(document, link)
    result = checkout.build()
    assert result.returncode != 0
    assert "missing" in result.stdout + result.stderr


def test_new_document_cannot_be_forgotten(checkout: Checkout) -> None:
    """It is in the site, or else the build fails."""
    new = checkout.directory / "docs" / "new.md"
    new.write_text("# A new document\n")
    try:
        result = checkout.build()
        pages = (checkout.directory / "site").rglob("*.html")
        included = any("A new document" in page.read_text() for page in pages)
        assert result.returncode != 0 or included
    finally:
        new.unlink()
