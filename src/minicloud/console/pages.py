"""Turns templates into responses."""

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse, RedirectResponse, Response

ROOT = "/console/"

_SEE_OTHER = 303
_DIRECTORY = Path(__file__).parent
_STYLE = (_DIRECTORY / "style.css").read_text()

# There are no scripts at all, so one that gets into a page by mistake can't run. No other site may
# show these pages in a frame.
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'",
    # Browsers leave out the Origin of forms if this is stricter.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def address(*names: str, query: Mapping[str, str] | None = None) -> str:
    """The address of a page of the console. Empty parameters are left out."""
    path = ROOT + "".join(f"{quote(name, safe='')}/" for name in names)
    parameters = [
        f"{name}={quote(value, safe='')}" for name, value in (query or {}).items() if value
    ]
    return f"{path}?{'&'.join(parameters)}" if parameters else path


def page(template: str, status: int = 200, **values: object) -> Response:
    return protect(HTMLResponse(_TEMPLATES.get_template(template).render(values), status))


def redirect(url: str) -> Response:
    return protect(RedirectResponse(url, _SEE_OTHER))


def style() -> Response:
    return protect(Response(_STYLE, media_type="text/css"))


def protect(response: Response) -> Response:
    response.headers.update(_HEADERS)
    return response


def _show_time(moment: datetime) -> str:
    return f"{moment:%Y-%m-%d %H:%M:%S} UTC"


def _show_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    amount = float(size)
    for unit in ("KiB", "MiB", "GiB"):
        amount /= 1024
        if amount < 1024:
            return f"{amount:.1f} {unit}"
    return f"{amount / 1024:.1f} TiB"


def _show_json(document: str) -> str:
    return json.dumps(json.loads(document), indent=2, ensure_ascii=False)


def _load_templates() -> Environment:
    templates = Environment(
        loader=FileSystemLoader(_DIRECTORY / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    templates.globals["address"] = address
    templates.filters |= {"time": _show_time, "size": _show_size, "json": _show_json}
    return templates


_TEMPLATES = _load_templates()
