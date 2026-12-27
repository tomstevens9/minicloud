"""The management port on its own, for what the browser in the acceptance tests can't do."""

import asyncio
import html
import json
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from idle_services import make_services
from starlette.types import Message

from minicloud.console import Console
from minicloud.doc_site import DocSite
from minicloud.events import Events
from minicloud.events.queue import NewEvent, Queue
from minicloud.functions import Functions
from minicloud.identity import AccessKey, Identity, Kind
from minicloud.management import Management
from minicloud.parameters import Parameters
from minicloud.storage import ObjectInfo, ObjectProperties, Storage

ADMIN = AccessKey("admin", "secret")
ORIGIN = {"host": "localhost:9001", "origin": "http://localhost:9001"}
TRUST = json.dumps(
    {
        "Statement": {
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    }
)


class Response:
    def __init__(self, sent: list[Message]) -> None:
        self.status: int = sent[0]["status"]
        self.headers: dict[str, str] = {
            name.decode(): value.decode() for name, value in sent[0]["headers"]
        }
        self.body = b"".join(message.get("body", b"") for message in sent[1:])
        self.text = self.body.decode(errors="replace")


class Site:
    """The management port, with an empty data directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.identity = Identity(ADMIN, directory / "identity")
        self.storage = Storage(directory / "storage")
        self.storage.create_bucket("bucket")
        self.functions = Functions(
            directory / "functions",
            self.identity,
            "home-1",
            directory / "api",
            directory / "databases",
        )
        self.events = Events(
            directory / "events", self.identity, self.storage, self.functions, "home-1"
        )
        self.parameters = Parameters(directory / "parameters", "home-1")
        self.services = make_services(directory, self.identity, self.parameters)
        console = Console(
            self.identity, self.storage, self.functions, self.events, self.services, "home-1"
        )
        self.app = Management([], console, DocSite(directory / "site"))

    def close(self) -> None:
        self.events.close()
        self.services.close()
        self.parameters.close()
        self.functions.close()
        self.storage.close()
        self.identity.close()

    def send(
        self,
        method: str,
        address: str,
        *pieces: bytes,
        headers: dict[str, str] | None = None,
        cookie: str = "",
    ) -> Response:
        """Send a request whose body arrives in pieces."""
        path, _, query = address.partition("?")
        size = str(sum(map(len, pieces)))
        fields = {"content-length": size, "cookie": cookie, **ORIGIN, **(headers or {})}
        scope = {
            "type": "http",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(name.encode(), value.encode()) for name, value in fields.items()],
        }
        waiting = [
            {"type": "http.request", "body": piece, "more_body": number < len(pieces)}
            for number, piece in enumerate(pieces or (b"",), 1)
        ]
        sent: list[Message] = []

        async def receive() -> Message:
            if not waiting:
                # Like a real connection, stay silent until the client goes away.
                await asyncio.Event().wait()
            return waiting.pop(0)

        async def send(message: Message) -> None:
            sent.append(message)

        asyncio.run(self.app(scope, receive, send))
        return Response(sent)

    def sign_in(self, key: AccessKey = ADMIN) -> str:
        """The cookie that the browser gets."""
        form = f"access-key-id={key.id}&secret-access-key={key.secret}".encode()
        response = self.send("POST", "/console/sign-in/", form)
        assert response.status == 303
        cookie, _, _ = response.headers["set-cookie"].partition(";")
        return cookie

    def create_user(self, *allowed: tuple[str, str]) -> AccessKey:
        """The key of a new user who may do these actions on these resources."""
        self.identity.create_user("user")
        statements = [
            {"Effect": "Allow", "Action": action, "Resource": resource}
            for action, resource in allowed
        ]
        if statements:
            document = json.dumps({"Statement": statements})
            self.identity.put_policy(Kind.USER, "user", "policy", document)
        return self.identity.create_access_key("user")[0]

    def upload(self, *pieces: bytes, address: str = "/console/buckets/bucket/") -> Response:
        return self.send(
            "POST",
            address,
            *pieces,
            headers={"content-type": "multipart/form-data; boundary=XX"},
            cookie=self.sign_in(),
        )

    def put(self, *keys: str) -> None:
        for key in keys:
            with self.storage.create_upload("bucket", key, ObjectProperties("a/b")) as upload:
                upload.commit()

    def objects(self) -> dict[str, tuple[str, bytes]]:
        """The type and body of each."""
        found = {}
        for entry in self.storage.list_objects("bucket", limit=1000).entries:
            assert isinstance(entry, ObjectInfo)
            info, file = self.storage.open_object("bucket", entry.key)
            found[entry.key] = (info.content_type, file.read(1 << 20))
            file.close()
        return found


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    site = Site(tmp_path)
    yield site
    site.close()


def form(body: bytes, name: bytes = b"file.txt", content_type: bytes = b"text/plain") -> bytes:
    return (
        b'--XX\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
        b"Content-Type: %s\r\n\r\n%s\r\n--XX--\r\n" % (name, content_type, body)
    )


# Sessions


def test_session_ends_after_12_hours(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr("minicloud.console.sessions.time.monotonic", lambda: now)
    cookie = site.sign_in()
    now += 12 * 60 * 60 - 1
    assert "Sign out" in site.send("GET", "/console/buckets/", cookie=cookie).text
    now += 1
    assert "Sign out" not in site.send("GET", "/console/buckets/", cookie=cookie).text


def test_credentials_of_a_function_cannot_sign_in(site: Site) -> None:
    site.identity.create_role("role", TRUST)
    session = site.identity.start_session("role")
    body = f"access-key-id={session.id}&secret-access-key={session.secret}".encode()
    assert site.send("POST", "/console/sign-in/", body).status == 403


@pytest.mark.parametrize("cookie", ["", "minicloud_session=", 'minicloud_session="\\351"', "=;;="])
def test_strange_cookie_is_signed_out(site: Site, cookie: str) -> None:
    response = site.send("GET", "/console/buckets/", cookie=cookie)
    assert "Secret access key" in response.text


@pytest.mark.parametrize(
    "body", [b"", b"access-key-id=admin", b"\xff\xfe", b"a=%ff", b"x" * 70_000]
)
def test_strange_sign_in_is_refused(site: Site, body: bytes) -> None:
    assert site.send("POST", "/console/sign-in/", body).status in (400, 403, 413)


# Other sites


@pytest.mark.parametrize(
    "origin", ["", "null", "http://localhost:9002", "http://localhost", "http://evil.example", "["]
)
def test_post_from_elsewhere_changes_nothing(site: Site, origin: str) -> None:
    site.put("key")
    response = site.send(
        "POST",
        "/console/buckets/bucket/delete/?quoted-key=key",
        headers={"origin": origin},
        cookie=site.sign_in(),
    )
    assert response.status == 403
    assert "key" in site.objects()


def test_getting_a_page_changes_nothing(site: Site) -> None:
    """Other sites can make the browser do that."""
    site.put("key")
    cookie = site.sign_in()
    site.send("GET", "/console/buckets/bucket/delete/?quoted-key=key", cookie=cookie)
    site.send("GET", "/console/sign-out/", cookie=cookie)
    assert "key" in site.objects()
    assert "Sign out" in site.send("GET", "/console/buckets/", cookie=cookie).text


@pytest.mark.parametrize("address", ["", "buckets/", "missing/", "style.css", "buckets/missing/"])
def test_every_answer_has_the_headers_that_protect_it(site: Site, address: str) -> None:
    for cookie in ("", site.sign_in()):
        response = site.send("GET", f"/console/{address}", cookie=cookie)
        assert response.headers["content-security-policy"].startswith("default-src 'none'")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"


def test_only_known_methods_are_answered(site: Site) -> None:
    assert site.send("DELETE", "/console/buckets/bucket/", cookie=site.sign_in()).status == 405


# Uploads


def test_upload_may_arrive_in_any_pieces(site: Site) -> None:
    """A line of the form can be split anywhere, and the body can look like the end of it."""
    body = b"\r\n--X\r\n--XY\r\n\r\n--"
    data = b'--XX\r\nContent-Disposition: form-data; name="other"\r\n\r\nvalue\r\n' + form(body)
    for position in range(1, len(data)):
        assert site.upload(data[:position], data[position:]).status == 303
        assert site.objects() == {"file.txt": ("text/plain", body)}
        site.storage.delete_objects("bucket", ["file.txt"])
    assert site.upload(*(data[at : at + 1] for at in range(len(data)))).status == 303
    assert site.objects() == {"file.txt": ("text/plain", body)}


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("caf\u00e9.txt", "caf\u00e9.txt"),
        ("a%22b%0D%0Ac", 'a"b\r\nc'),
        ("back\\slash", "back\\slash"),
        ("C:\\file", "C:\\file"),
        ("a; name=b", "a; name=b"),
        ("100%25", "100%25"),
    ],
)
def test_file_keeps_its_name(site: Site, name: str, key: str) -> None:
    assert site.upload(form(b"body", name.encode())).status == 303
    assert list(site.objects()) == [key]


@pytest.mark.parametrize("content_type", [b"", b"caf\xc3\xa9", b"a\tb", b"x" * 300])
def test_type_that_is_not_safe_in_a_header_is_not_kept(site: Site, content_type: bytes) -> None:
    assert site.upload(form(b"body", content_type=content_type)).status == 303
    assert site.objects() == {"file.txt": ("binary/octet-stream", b"body")}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"nonsense",
        form(b"body")[:-12],
        form(b"body").replace(b'name="file"', b'name="other"'),
        form(b"body", b"\xff"),
        form(b"body", b"../up"),
        form(b"body", b"x" * 1025),
    ],
    ids=["empty", "nonsense", "cut-short", "other-field", "not-utf-8", "bad-key", "long-key"],
)
def test_damaged_upload_stores_nothing(site: Site, data: bytes) -> None:
    response = site.upload(data)
    assert response.status == 400
    assert 'role="alert"' in response.text
    assert site.objects() == {}
    assert list((site.directory / "storage" / "objects").iterdir()) == []


def test_upload_that_is_too_large_is_refused(site: Site) -> None:
    response = site.send(
        "POST",
        "/console/buckets/bucket/",
        form(b"body"),
        headers={
            "content-type": "multipart/form-data; boundary=XX",
            "content-length": str(5 * 1024**3 + 1),
        },
        cookie=site.sign_in(),
    )
    assert response.status == 413
    assert site.objects() == {}


# Objects


@pytest.mark.parametrize("key", ["a\nb", "a\r\nb/c", " a ", "a//b", "folder/", "%2F", "\x01", "."])
def test_the_object_that_was_chosen_is_deleted(site: Site, key: str) -> None:
    """Browsers change line breaks in forms, so these need care."""
    site.put(key, "other")
    cookie = site.sign_in()
    # What a browser would do with the page of the folder that it is in.
    folder = key[: key.rfind("/") + 1]
    listing = site.send(
        "GET", f"/console/buckets/bucket/?prefix={quote(folder, safe='')}", cookie=cookie
    )
    chosen = re.findall(r'name="quoted-key" value="([^"]*)"', listing.text)
    assert chosen
    for value in map(html.unescape, chosen):
        assert re.fullmatch(r"[\w.~%-]+", value, re.ASCII)
    [quoted] = [value for value in chosen if value != "other"]
    address = f"/console/buckets/bucket/delete/?quoted-key={quoted.replace('%', '%25')}"
    question = site.send("GET", address, cookie=cookie)
    [action] = re.findall(r'<form method="post" action="([^"]*delete[^"]*)"', question.text)

    response = site.send("POST", html.unescape(action), cookie=cookie)

    assert response.status == 303
    assert list(site.objects()) == ["other"]


def test_only_someone_who_may_list_is_told_that_an_object_is_missing(site: Site) -> None:
    """As in S3."""
    cookie = site.sign_in(site.create_user(("s3:GetObject", "arn:aws:s3:::bucket/*")))
    address = "/console/buckets/bucket/download/?key=missing"
    assert site.send("GET", address, cookie=cookie).status == 403
    assert site.send("GET", address, cookie=site.sign_in()).status == 404


def test_failure_inside_the_server_is_not_described(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail() -> None:
        raise RuntimeError("private details")

    cookie = site.sign_in()
    monkeypatch.setattr(site.storage, "list_buckets", fail)
    with caplog.at_level("INFO", "minicloud.management"):
        response = site.send("GET", "/console/buckets/", cookie=cookie)
    assert response.status == 500
    assert "private details" not in response.text
    assert "private details" in json.loads(caplog.messages[-1])["exception"]


# Failed events


def test_long_list_of_failed_events_skips_those_of_others(site: Site) -> None:
    queue = Queue.in_directory(site.directory / "events")
    names = [(f"event-{number:03}", "mine" if number % 3 else "theirs") for number in range(390)]
    queue.add([NewEvent(name, 1, function, "{}") for name, function in names])
    for name, _ in names:
        queue.record_failure(name, "error", "log", None, "{}")
    queue.close()
    group = "arn:aws:logs:home-1:000000000000:log-group:/aws/lambda/mine"
    cookie = site.sign_in(site.create_user(("logs:FilterLogEvents", group)))

    found: list[list[str]] = []
    address = "/console/failed-events/"
    while address:
        text = site.send("GET", address, cookie=cookie).text
        assert "theirs" not in text
        found.append(re.findall(r'action="/console/failed-events/([^/]*)/retry/"', text))
        [*following] = re.findall(r'href="([^"]*after=[^"]*)"', text)
        address = html.unescape(following[0]) if following else ""

    assert [len(page) for page in found] == [100, 100, 60]
    assert [name for page in found for name in page] == [
        name for name, function in names if function == "mine"
    ]


# The doc site


def test_doc_site_serves_nothing_outside_it(site: Site) -> None:
    (site.directory / "site").mkdir()
    (site.directory / "site" / "index.html").write_text("the start")
    (site.directory / "secret").write_text("private")
    assert site.send("GET", "/docs/").text == "the start"
    for path in ("../secret", "%2e%2e/secret", "..%2fsecret", "/etc/passwd", "missing"):
        response = site.send("GET", f"/docs/{path}")
        assert response.status == 404
        assert "private" not in response.text
    assert site.send("POST", "/docs/").status == 405


@pytest.mark.parametrize("path", ["/console", "/docs"])
def test_address_without_the_last_slash_works(site: Site, path: str) -> None:
    response = site.send("GET", path)
    assert response.status == 307
    assert response.headers["location"] == f"{path}/"
