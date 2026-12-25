"""Just enough XML for S3's requests, and the responses of S3 and IAM."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from xml.parsers import expat

from minicloud.gateway.errors import S3Error

S3_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"

# https://www.w3.org/TR/xml/#charsets
_IMPOSSIBLE = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

# Limits on what a request can make the parser hold in memory. This many elements are enough to
# delete 1,000 objects, each described by a handful of them.
_MAX_ELEMENTS = 10_000
# The most of one tag or piece of text to wait for. The document is parsed in steps of this size.
_MAX_PENDING = 64 * 1024

type Content = str | int | bool | list[tuple[str, Content]]


def render(name: str, content: Content, *, namespace: str | None = S3_NAMESPACE) -> bytes:
    """Render a document. A list of (name, content) pairs becomes child elements."""
    attributes = f' xmlns="{namespace}"' if namespace else ""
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


def can_hold(text: str) -> bool:
    """Whether XML can represent the text. There is no way to escape some control characters."""
    return not _IMPOSSIBLE.search(text)


@dataclass
class Element:
    name: str
    text: str = ""
    children: list[Element] = field(default_factory=list)

    def __iter__(self) -> Iterator[Element]:
        """The children of an element that should hold nothing else."""
        if self.text.strip():
            raise S3Error("MalformedXML")
        return iter(self.children)

    @property
    def value(self) -> str:
        """The text of an element that should hold nothing else."""
        if self.children:
            raise S3Error("MalformedXML")
        return self.text


def parse(document: bytes, root_name: str, max_elements: int = _MAX_ELEMENTS) -> Element:
    """Parse a request body, ignoring namespaces."""
    top = Element("")
    open_elements = [top]
    count = 0

    def start(name: str, _attributes: dict[str, str]) -> None:
        nonlocal count
        count += 1
        if count > max_elements:
            raise S3Error("MalformedXML")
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
        for position in range(0, len(document), _MAX_PENDING):
            piece = document[position : position + _MAX_PENDING]
            parser.Parse(piece, False)
            if position + len(piece) - parser.CurrentByteIndex > _MAX_PENDING:
                raise S3Error("MalformedXML")
        parser.Parse(b"", True)
    # The last two are for encodings that are unknown or not supported.
    except (expat.ExpatError, LookupError, ValueError):
        raise S3Error("MalformedXML") from None

    [root] = top.children
    if root.name != root_name:
        raise S3Error("MalformedXML")
    return root
