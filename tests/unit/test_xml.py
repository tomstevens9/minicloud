import pytest

from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import parse, render


def test_text_survives_a_round_trip() -> None:
    text = "<a> & \"b\" 'c'\r\n]]> \u00e9"

    root = parse(render("Root", [("Key", text), ("Flag", True), ("Count", 3)]), "Root")

    assert [(child.name, child.text) for child in root] == [
        ("Key", text),
        ("Flag", "true"),
        ("Count", "3"),
    ]


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"<Root>", id="unclosed"),
        pytest.param(b"<Other/>", id="wrong-root"),
        pytest.param(b'<!DOCTYPE r [<!ENTITY a "b">]><Root>&a;</Root>', id="entities"),
    ],
)
def test_unacceptable_documents_are_refused(document: bytes) -> None:
    with pytest.raises(S3Error) as caught:
        parse(document, "Root")

    assert caught.value.code == "MalformedXML"
