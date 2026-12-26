"""Login tests against a fake gateway on 127.0.0.1, so the cookie handling for IP addresses is real.
Run with `pip install aiohttp && python tests/test_client.py`."""

import asyncio
import hashlib
import importlib.util
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bgw_client", ROOT / "custom_components/att_bgw/client.py")
c = importlib.util.module_from_spec(_spec)
sys.modules["bgw_client"] = c
_spec.loader.exec_module(c)

CODE = "test-code"
LOCKED_PAGE = f"<title>Login</title>{c.LOCKED}"


class FakeGateway:
    def __init__(self) -> None:
        self.logged_in: set[str] = set()
        self.posts: list[dict] = []
        self.sessions = 0
        self.form = True
        self.keeps_login = True

    async def handle(self, request: web.Request) -> web.Response:
        sid = request.cookies.get("SessionID")
        page = request.match_info["page"]
        if sid is None:  # the first response sets the cookie and lacks the form
            self.sessions += 1
            response = web.Response(text=LOCKED_PAGE, content_type="text/html")
            response.set_cookie("SessionID", str(self.sessions))
            return response
        if request.method == "POST":
            assert page == "login", f"posted to {page}"
            form = dict(await request.post())
            self.posts.append(form)
            if form["hashpassword"] != hashlib.md5((CODE + "n1").encode()).hexdigest():
                return web.Response(text=LOCKED_PAGE, content_type="text/html")
            if self.keeps_login:
                self.logged_in.add(sid)
            return web.Response(text="welcome", content_type="text/html")
        if page == "login":
            text = f'{c.LOCKED}<input type="hidden" name="nonce" value="n1">' if self.form else LOCKED_PAGE
        else:
            text = "the table" if sid in self.logged_in else LOCKED_PAGE
        return web.Response(text=text, content_type="text/html")


def run(scenario, code: str = CODE) -> None:
    async def main() -> None:
        gateway = FakeGateway()
        app = web.Application()
        app.router.add_route("*", "/cgi-bin/{page}.ha", gateway.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        host = "127.0.0.1:%d" % runner.addresses[0][1]
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                await scenario(gateway, c.GatewayClient(session, host, code))
        finally:
            await runner.cleanup()

    asyncio.run(main())


async def raises(error, client) -> None:
    try:
        await client.fetch_nat_page()
    except error:
        return
    raise AssertionError(f"expected {error.__name__}")


def test_login_once_and_reuse():
    async def scenario(gateway, client):
        assert await client.fetch_nat_page() == "the table"
        assert await client.fetch_nat_page() == "the table"
        assert len(gateway.posts) == 1
        post = gateway.posts[0]
        assert post["password"] == "*" * len(CODE) and post["Continue"] == "Continue"
        assert CODE not in str(post)

    run(scenario)


def test_expired_session_logs_in_again():
    async def scenario(gateway, client):
        await client.fetch_nat_page()
        gateway.logged_in.clear()
        assert await client.fetch_nat_page() == "the table"
        assert len(gateway.posts) == 2

    run(scenario)


def test_rejected_code():
    async def scenario(gateway, client):
        await raises(c.AccessCodeRejected, client)
        assert len(gateway.posts) == 1  # no retry

    run(scenario, code="wrong")


def test_still_locked_after_accepted_login_is_not_a_rejection():
    async def scenario(gateway, client):
        gateway.keeps_login = False
        await raises(c.LoginError, client)
        assert len(gateway.posts) == 1
        gateway.keeps_login = True
        assert await client.fetch_nat_page() == "the table"

    run(scenario)


def test_no_login_form():
    async def scenario(gateway, client):
        gateway.form = False
        await raises(c.LoginError, client)
        assert not gateway.posts

    run(scenario)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    print("OK")
