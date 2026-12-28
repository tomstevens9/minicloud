"""Properties of reading and writing XML."""

from fuzzing import given
from hypothesis import example
from hypothesis import strategies as st

from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import Content, Element, can_hold, parse, render

type Tree = tuple[str, str, list[Tree]]

names = st.sampled_from(["Key", "Object", "Delete", "a"])
xml_text = st.text(st.characters(exclude_categories=["Cs"])).filter(can_hold)
contents: st.SearchStrategy[Content] = st.recursive(
    xml_text | st.integers() | st.booleans(),
    lambda children: st.lists(st.tuples(names, children), min_size=1, max_size=5),
)


@st.composite
def written(draw: st.DrawFn, depth: int = 2) -> tuple[str, str, list[Tree]]:
    """What can be inside an element: how it is written, and the text and elements in it."""
    pieces = [
        ("text", "text"),
        (" \r\n\u00e9", " \n\u00e9"),
        ("&amp;&#13;&#x41;", "&\rA"),
        ("<![CDATA[<b>&amp;]]>", "<b>&amp;"),
        ("<!-- <a> -->", ""),
        ("<?pi <a>?>", ""),
    ]
    document, text, children = "", "", []
    for _ in range(draw(st.integers(0, 4))):
        if depth and draw(st.booleans()):
            name = draw(names)
            start = draw(
                st.sampled_from(["{0}", "{0} b='c'", "{0} xmlns='x'", "n:{0} xmlns:n='x'"])
            )
            start = start.format(name)
            inside, inner_text, inner_children = draw(written(depth - 1))
            document += f"<{start}>{inside}</{start.partition(' ')[0]}>"
            children.append((name, inner_text, inner_children))
        else:
            piece, meaning = draw(st.sampled_from(pieces))
            document += piece
            text += meaning
    return document, text, children


def tree(element: Element) -> Tree:
    return element.name, element.text, [tree(child) for child in element.children]


def is_refused(document: bytes) -> bool:
    try:
        parse(document, "Root")
    except S3Error as error:
        assert error.code == "MalformedXML"
        return True
    return False


@given(contents)
def test_any_content_survives_a_round_trip(content: Content) -> None:
    def expected(name: str, content: Content) -> Tree:
        if isinstance(content, list):
            return name, "", [expected(*child) for child in content]
        text = str(content).lower() if isinstance(content, bool) else str(content)
        return name, text, []

    assert tree(parse(render("Root", content), "Root")) == expected("Root", content)


@given(st.text())
@example("\x00")
@example("\ufffe")
@example("\x85\u2028")
def test_can_hold_says_what_a_parser_accepts(text: str) -> None:
    document = render("Root", text)
    if can_hold(text):
        assert parse(document, "Root").value == text
    else:
        assert is_refused(document)


@given(written(), st.sampled_from(["utf-8", "utf-8-sig", "utf-16"]), st.data())
def test_every_way_to_write_a_document_is_understood(
    content: tuple[str, str, list[Tree]], encoding: str, data: st.DataObject
) -> None:
    inside, text, children = content
    document = f"<Root>{inside}</Root>"
    assert tree(parse(document.encode(encoding), "Root")) == ("Root", text, children)
    # Without its end, it is refused wherever it was cut.
    assert is_refused(document[: data.draw(st.integers(0, len(document) - 1))].encode(encoding))
    assert is_refused((document + document).encode(encoding))
    assert is_refused(f"<Root>{inside}</Other>".encode(encoding))
    assert is_refused(f"<Other>{document}</Other>".encode(encoding))
    assert is_refused(f"<!DOCTYPE Root>{document}".encode(encoding))


@given(st.binary())
def test_any_bytes_are_refused_or_read(document: bytes) -> None:
    for whole in (document, b"<Root>%s</Root>" % document):
        assert is_refused(whole) or parse(whole, "Root").name == "Root"


@given(st.integers(-40, 40), written())
def test_long_documents_do_not_depend_on_where_they_are_split(
    offset: int, content: tuple[str, str, list[Tree]]
) -> None:
    """The parser gets steps of 64 KB, and refuses a tag or comment that is longer than one."""
    inside, text, children = content
    half = "x" * (32 * 1024)
    rest = "x" * (32 * 1024 - len("<Root>") + offset)
    for before, expected in [
        (f"{half}{rest}", f"{half}{rest}"),
        (f"{half}{half}{half}{rest}", f"{half}{half}{half}{rest}"),
        (f"{half}<!--{rest[7:]}-->", half),
    ]:
        document = f"<Root>{before}{inside}</Root>".encode()
        assert tree(parse(document, "Root")) == ("Root", expected + text, children)
