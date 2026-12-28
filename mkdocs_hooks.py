"""Tells MkDocs where the pages are. It expects them all in one directory.

Every page keeps its place in the repository, so that a link between two of them works both there
and in the site.
"""

from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.files import File, Files

_ROOT = Path(__file__).parent
_PAGES = ["README.md", "SPEC.md", "PROGRESS.md", "CLAUDE.md", "CHANGELOG.md"]


def on_files(files: Files, *, config: MkDocsConfig) -> Files:
    for file in list(files):
        # The others are the theme's.
        if file.src_dir == config.docs_dir:
            files.remove(file)
    documents = (path for path in (_ROOT / "docs").rglob("*") if path.is_file())
    for path in [*(_ROOT / name for name in _PAGES), *documents]:
        name = path.relative_to(_ROOT).as_posix()
        files.append(File.generated(config, name, abs_src_path=str(path)))
    return files
