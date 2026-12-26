"""Read the session table page, which sits behind the Device Access Code. No Home Assistant imports,
so it can be tested on its own (tests/test_client.py).

The login form is the only thing posted to the gateway. The protocol follows
pallemannen/hass-scrape-att-gateway (MIT).
"""

from __future__ import annotations

import hashlib
import re

import aiohttp

LOCKED = "Access Code Required"  # served with HTTP 200 by every page you are not logged in for
REQUEST_TIMEOUT = 60  # per request; the coordinator also limits the whole read


class AccessCodeRejected(Exception):
    """The gateway did not accept the Device Access Code."""


class LoginError(Exception):
    """Logging in didn't work, for a reason other than a rejected code."""


def _nonce(page: str) -> str:
    tag = re.search(r'<input[^>]*name="nonce"[^>]*>', page)
    value = tag and re.search(r'value="([^"]+)"', tag.group())
    return value.group(1) if value else ""


class GatewayClient:
    """One cookie session, logged in again only when the gateway has expired it.

    The session needs `CookieJar(unsafe=True)`: the default jar drops cookies from IP addresses.
    """

    def __init__(self, session: aiohttp.ClientSession, host: str, access_code: str) -> None:
        self._session = session
        self._base = f"http://{host}/cgi-bin/"
        self._code = access_code

    async def _request(self, page: str, form: dict[str, str] | None = None) -> str:
        async with self._session.request(
            "POST" if form else "GET", f"{self._base}{page}.ha", data=form,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as resp:
            resp.raise_for_status()
            return await resp.text(errors="replace")

    async def _login(self) -> None:
        # the first response may only set the cookie, without the form
        nonce = _nonce(await self._request("login")) or _nonce(await self._request("login"))
        if not nonce:
            raise LoginError("no nonce on the login page")
        page = await self._request("login", {
            "nonce": nonce,
            "password": "*" * len(self._code),
            "hashpassword": hashlib.md5((self._code + nonce).encode()).hexdigest(),
            "Continue": "Continue",
        })
        if LOCKED in page:
            raise AccessCodeRejected

    async def fetch_nat_page(self) -> str:
        page = await self._request("nattable")
        if LOCKED not in page:
            return page
        await self._login()
        page = await self._request("nattable")
        if LOCKED in page:
            # the code was accepted, so this is the gateway (rebooted, session dropped), not the code
            raise LoginError("still locked after an accepted login")
        return page
