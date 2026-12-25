"""Components use each other only through their public interfaces.

A component is a package in minicloud, and its interface is what its __init__.py exports. mypy
checks that a name is exported, so only the module that it comes from needs checking here.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "src" / "minicloud"
COMPONENTS = {path.parent.name for path in ROOT.glob("*/__init__.py")}


def imported_modules(source: str) -> list[str]:
    modules = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, "this test doesn't understand relative imports"
            modules.append(node.module or "")
            # `from minicloud.storage import store` imports a module too.
            modules += [
                f"{node.module}.{alias.name}"
                for alias in node.names
                if (ROOT.parent / f"{node.module}.{alias.name}".replace(".", "/"))
                .with_suffix(".py")
                .exists()
            ]
    return modules


def internals_used(source: str, component: str | None) -> list[str]:
    """The internal modules of other components that a file imports."""
    found = []
    for module in imported_modules(source):
        parts = module.split(".")
        if parts[0] == "minicloud" and len(parts) > 2 and parts[1] in COMPONENTS - {component}:
            found.append(module)
    return found


@pytest.mark.parametrize(
    "path", sorted(ROOT.rglob("*.py")), ids=lambda path: str(path.relative_to(ROOT))
)
def test_no_component_imports_the_internals_of_another(path: Path) -> None:
    folder = path.relative_to(ROOT).parts[0]
    component = folder if folder in COMPONENTS else None

    assert internals_used(path.read_text(), component) == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from minicloud.storage import Storage", []),
        ("from minicloud.gateway.xml import parse", []),
        ("from minicloud.settings import Settings", []),
        ("from minicloud.storage.store import Storage", ["minicloud.storage.store"]),
        ("import minicloud.storage.store", ["minicloud.storage.store"]),
        ("from minicloud.storage import store", ["minicloud.storage.store"]),
        ("def f():\n    import minicloud.storage.files", ["minicloud.storage.files"]),
    ],
)
def test_the_check_itself(source: str, expected: list[str]) -> None:
    assert internals_used(source, "gateway") == expected
