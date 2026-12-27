"""Signing in to the console, and keeping other people and other sites out of it.

SPEC.md: "Sign in with an access key. Every action is allowed or refused by the same policies as in
the API", and "Requests that change something are protected against cross-site request forgery.
Secret keys are never shown or put in a cookie."

conftest.py says what the pages have to contain.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest
from mypy_boto3_s3 import S3Client
from playwright.sync_api import expect

if TYPE_CHECKING:
    from conftest import Console, Installation, Server, User

PAGES = ["buckets", "users", "roles", "functions", "failed-events", "services"]

# Long, because the first test also builds the browser's image.
pytestmark = pytest.mark.timeout(400)


# Signing in and out


def test_admin_signs_in_and_finds_every_page(server: Server, console: Console) -> None:
    for name in ("Buckets", "Users", "Roles", "Functions", "Failed events", "Services"):
        console.link(name).click()
        expect(console.page.get_by_role("heading", level=1)).to_have_text(name)
        expect(console.page.get_by_role("alert")).to_have_count(0)
        path = name.lower().replace(" ", "-")
        assert console.page.url == f"{server.management_url}/console/{path}/"
    expect(console.link("Documentation")).to_have_attribute("href", "/docs/")


def test_user_signs_in(server: Server, user: User, open_console: Callable[..., Console]) -> None:
    open_console(server).sign_in(user)


@pytest.mark.parametrize("page", ["", *PAGES])
def test_every_page_needs_a_sign_in(
    server: Server, bucket: str, open_console: Callable[..., Console], page: str
) -> None:
    console = open_console(server)
    console.open(*([page] if page else []))
    console.expect_signed_out()
    assert bucket not in console.page.content()


@pytest.mark.parametrize("wrong", ["secret", "id", "both"])
def test_wrong_key_is_refused(
    server: Server, user: User, open_console: Callable[..., Console], wrong: str
) -> None:
    """The message doesn't say which part is wrong, or whether the key exists."""
    console = open_console(server)
    console.open()
    console.submit_key(
        user.access_key_id if wrong == "secret" else "AKIADOESNOTEXIST0000",
        user.secret_access_key if wrong == "id" else "wrong",
    )
    expect(console.page.get_by_role("alert")).to_have_text("Wrong access key ID or secret.")
    console.expect_signed_out()

    console.open("buckets")
    console.expect_signed_out()


def test_signing_out_ends_the_session(console: Console) -> None:
    """Not only in this browser: a copy of the cookie is of no use afterwards."""
    context = console.page.context
    copied = context.cookies()
    assert copied

    console.button("Sign out").click()
    console.expect_signed_out()

    context.add_cookies(json.loads(json.dumps(copied)))
    console.open("buckets")
    console.expect_signed_out()


def test_deleting_the_access_key_signs_its_user_out(
    server: Server, user: User, open_console: Callable[..., Console]
) -> None:
    console, other = open_console(server), open_console(server)
    second = server.iam().create_access_key(UserName=user.name)["AccessKey"]
    console.sign_in(user)
    other.sign_in(
        replace(
            user, access_key_id=second["AccessKeyId"], secret_access_key=second["SecretAccessKey"]
        )
    )

    server.iam().delete_access_key(UserName=user.name, AccessKeyId=user.access_key_id)

    console.open("buckets")
    console.expect_signed_out()
    # The user's other key still works.
    other.open("buckets")
    expect(other.button("Sign out")).to_be_visible()


def test_restarting_the_server_signs_everyone_out(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run() as server:
        console = open_console(server)
        console.sign_in()
        cookies = console.page.context.cookies()

    with installation.run() as server:
        console = open_console(server)
        # Cookies don't depend on the port, which is another one now.
        console.page.context.add_cookies(json.loads(json.dumps(cookies)))
        console.open("buckets")
        console.expect_signed_out()


# Secrets


def test_cookie_holds_no_secret_and_is_out_of_reach(
    server: Server, user: User, open_console: Callable[..., Console]
) -> None:
    console = open_console(server)
    console.sign_in(user)

    cookies = console.page.context.cookies()
    assert cookies
    for cookie in cookies:
        assert cookie["httpOnly"]
        assert cookie["sameSite"] == "Strict"
        assert user.secret_access_key not in cookie["value"]
        assert user.access_key_id not in cookie["value"]
    # Neither does the browser keep the secret anywhere else.
    kept = console.page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])")
    assert user.secret_access_key not in kept
    assert user.secret_access_key not in console.page.url


def test_requests_are_logged_without_secrets(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run() as server:
        console = open_console(server)
        console.sign_in()
        cookies = [cookie.get("value", "") for cookie in console.page.context.cookies()]
        console.open("buckets")
        console.open()
        console.button("Sign out").click()
        console.open()
        console.submit_key(server.access_key_id, "mistyped-secret")
        expect(console.page.get_by_role("alert")).to_be_visible()

    lines = installation.log_path.read_text().splitlines()
    paths = [json.loads(line)["path"] for line in lines if line.startswith("{") and "path" in line]
    assert paths.count("/console/buckets/") >= 1
    for private in (server.secret_access_key, "mistyped-secret", *cookies):
        assert private
        assert not [line for line in lines if private in line]


# Other sites


class Site:
    """Another site, on another port of this machine, that shows one page.

    To a browser, cookies don't depend on the port. So it sends the console's cookie with requests
    that come from here, even with SameSite=Strict, and the console has to notice by itself.
    """

    def __init__(self, server: ThreadingHTTPServer) -> None:
        self.html = ""
        self.url = f"http://127.0.0.1:{server.server_port}/"


@pytest.fixture
def other_site() -> Iterator[Site]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(site.html.encode())

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site = Site(server)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        yield site
        server.shutdown()
        thread.join()


def delete_object(console: Console) -> None:
    console.delete("precious.txt")


def upload_object(console: Console) -> None:
    console.upload("precious.txt", b"replaced")


def sign_out(console: Console) -> None:
    console.button("Sign out").click()


@pytest.mark.parametrize("action", [delete_object, upload_object, sign_out])
def test_request_forged_by_another_site_is_refused(
    server: Server,
    s3: S3Client,
    bucket: str,
    open_console: Callable[..., Console],
    other_site: Site,
    action: Callable[[Console], None],
) -> None:
    """The other site copies a real request, which its owner made in a session of their own."""
    s3.put_object(Bucket=bucket, Key="precious.txt", Body=b"original")
    attacker, victim = open_console(server), open_console(server)
    attacker.sign_in()
    attacker.open("buckets", bucket)
    sent: list[dict[str, Any]] = []
    asking = action is delete_object
    if asking:
        # What matters is the request that comes after the question.
        attacker.row("precious.txt").get_by_role("button", name="Delete").click()
        expect(attacker.link("Cancel")).to_be_visible()

    def capture(route: Any) -> None:
        request = route.request
        if request.method == "GET":
            route.continue_()
            return
        sent.append(
            {
                "url": request.url,
                "method": request.method,
                "type": request.headers.get("content-type", ""),
                "body": list(request.post_data_buffer or b""),
            }
        )
        route.abort()

    attacker.page.route("**/*", capture)
    if asking:
        attacker.button("Delete").click()
    else:
        action(attacker)
    attacker.page.wait_for_timeout(500)
    [forged] = sent
    assert forged["method"] == "POST"

    victim.sign_in()
    other_site.html = f"""
        <script>
        const forged = {json.dumps(forged)};
        fetch(forged.url, {{
            method: "POST",
            mode: "no-cors",
            credentials: "include",
            headers: {{"Content-Type": forged.type}},
            body: new Uint8Array(forged.body),
        }}).finally(() => {{ document.title = "sent"; }});
        </script>
    """
    with victim.page.expect_response(forged["url"]) as caught:
        victim.page.goto(other_site.url)

    # The browser does send the cookie with this, although Playwright doesn't list it.
    assert caught.value.status == 403
    assert s3.get_object(Bucket=bucket, Key="precious.txt")["Body"].read() == b"original"
    victim.open("buckets")
    expect(victim.button("Sign out")).to_be_visible()


def test_other_sites_cannot_show_the_console_in_a_frame(
    console: Console, other_site: Site, server: Server
) -> None:
    """They could put their own page around it, so that people press its buttons unknowingly."""
    other_site.html = f'<iframe src="{server.management_url}/console/buckets/"></iframe>'
    console.page.goto(other_site.url)
    console.page.wait_for_load_state("networkidle")
    frame = console.page.frame_locator("iframe")
    expect(frame.get_by_role("button")).to_have_count(0)
    expect(frame.get_by_role("link", name="Buckets")).to_have_count(0)


# Pages that don't exist


def test_unknown_page_is_not_found(console: Console) -> None:
    assert console.open("nothing-here").status == 404
    expect(console.page.get_by_role("alert")).to_be_visible()


@pytest.mark.parametrize("kind", ["buckets", "users", "roles", "functions", "services"])
def test_page_about_something_that_does_not_exist(console: Console, kind: str) -> None:
    assert console.open(kind, "does-not-exist").status == 404
    expect(console.page.get_by_role("alert")).to_be_visible()


def test_no_page_shows_a_parameter(server: Server, console: Console) -> None:
    server.ssm().put_parameter(Name="/console/key", Value="hidden-5ecret", Type="SecureString")
    for page in PAGES:
        console.open(page)
        assert "5ecret" not in console.page.content()


def test_console_is_not_on_the_api_port(server: Server, console: Console) -> None:
    """There, /console is a bucket, so it needs a signature like any other."""
    response = console.page.goto(f"{server.endpoint_url}/console/")
    assert response
    assert response.status == 403
