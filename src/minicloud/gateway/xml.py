"""Just enough XML for S3's requests and responses."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from xml.parsers import expat

from minicloud.gateway.errors import S3Error

_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"

type Content = str | int | bool | list[tuple[str, Content]]


def render(name: str, content: Content, *, namespace: bool = True) -> bytes:
    """Render a document. A list of (name, content) pairs becomes child elements."""
    attributes = f' xmlns="{_NAMESPACE}"' if namespace else ""
    body = f"<{name}{attributes}>{_render_content(content)}</{name}>"
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}'.encode()


def _render_content(content: Content) -> str:
    match content:
        case list():
            return "".join(f"<{name}>{_render_content(child)}</{name}>" for name, child in content)
        case bool():
            return "true" if content else "false"
        case int():
            return str(content)
        case str():
            # A parser would turn a bare carriage return into a newline.
            for character, entity in (
                ("&", "&amp;"),
                ("<", "&lt;"),
                (">", "&gt;"),
                ("\r", "&#13;"),
            ):
                content = content.replace(character, entity)
            return content


@dataclass
class Element:
    name: str
    text: str = ""
    children: list[Element] = field(default_factory=list)

    def __iter__(self) -> Iterator[Element]:
        return iter(self.children)


def parse(document: bytes, root_name: str) -> Element:
    """Parse a request body, ignoring namespaces."""
    top = Element("")
    open_elements = [top]

    def start(name: str, _attributes: dict[str, str]) -> None:
        element = Element(name.rpartition(" ")[2])
        open_elements[-1].children.append(element)
        open_elements.append(element)

    def end(_name: str) -> None:
        open_elements.pop()

    def text(data: str) -> None:
        open_elements[-1].text += data

    def refuse_doctype(*_: object) -> None:
        # Entity declarations can make a small document expand enormously. S3 never uses them.
        raise S3Error("MalformedXML")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = refuse_doctype
    try:
        parser.Parse(document, True)
    except expat.ExpatError:
        raise S3Error("MalformedXML") from None

    [root] = top.children
    if root.name != root_name:
        raise S3Error("MalformedXML")
    return root
