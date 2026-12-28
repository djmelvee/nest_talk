"""Google sign-in for the Google Home service."""

import asyncio
from collections.abc import Callable, Mapping
from http.cookies import CookieError, SimpleCookie
import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from yarl import URL

from .const import (
    AUTH_COOKIE,
    CONF_AUTH_METHOD,
    CONF_COOKIE,
    CONF_ISSUE_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_SSO_DEVICE_ID,
)

# Client details of the Google Home app, as documented by the Apache-2.0
# project homebridge-nest-accfactory.
SSO_URL = "https://oauthaccountmanager.googleapis.com/v1/issuetoken"
SSO_CLIENT_ID = (
    "498579633514-hhlrn8mcjv1427j0s19dgfoe5cqaba4l.apps.googleusercontent.com"
)
SSO_USER_AGENT = "com.google.Chromecast/3.11 iSL/3.4 iPhone/17.5 hw/iPhone15_2 (gzip)"
SSO_SCOPES = (
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/nest-account"
)
COOKIE_USER_AGENT = "Nest/5.87.0 (iOScom.nestlabs.jasper.release) os=26.4"

TIMEOUT = ClientTimeout(total=15)
EXPIRY_MARGIN = 300


class AuthError(Exception):
    """Google rejected the credentials."""


class ConnectError(Exception):
    """Google could not be reached or gave an unexpected answer."""


def is_valid_issue_token(url: str) -> bool:
    """Only ever send the Google cookies to Google's own sign-in host."""
    try:
        parsed = URL(url)
        return (
            parsed.scheme == "https"
            and parsed.host == "accounts.google.com"
            and parsed.port == 443
            and parsed.user is None
        )
    except ValueError:
        return False


def merge_cookies(cookie: str, updates: Mapping[str, str]) -> str:
    """Put rotated values in a Cookie header, only for names already in it."""
    parts = []
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            parts.append(f"{name}={updates.get(name, value)}")
    return "; ".join(parts)


class GoogleAuth:
    """Exchanges the stored sign-in for short-lived access tokens."""

    def __init__(
        self,
        session: ClientSession,
        data: Mapping[str, Any],
        on_cookie_change: Callable[[str], None] | None = None,
    ) -> None:
        """Initialize from config entry data."""
        self._session = session
        self._data = dict(data)
        self._on_cookie_change = on_cookie_change
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        """Forget the access token, so the next call fetches a new one."""
        self._token = None

    async def async_get_token(self) -> str:
        """Return a valid access token."""
        async with self._lock:
            if self._token is None or time.monotonic() >= self._expires_at:
                if self._data[CONF_AUTH_METHOD] == AUTH_COOKIE:
                    token, lifetime = await self._from_cookie()
                else:
                    token, lifetime = await self._from_refresh_token()
                self._token = token
                self._expires_at = time.monotonic() + max(lifetime - EXPIRY_MARGIN, 60)
            return self._token

    async def _from_cookie(self) -> tuple[str, float]:
        url = self._data[CONF_ISSUE_TOKEN]
        if not is_valid_issue_token(url):
            raise AuthError("invalid issue token URL")
        result, cookies = await self._request(
            "GET",
            URL(url, encoded=True),
            headers={
                "Cookie": self._data[CONF_COOKIE],
                "Referer": "https://accounts.google.com/",
                "User-Agent": COOKIE_USER_AGENT,
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
                "X-Requested-With": "XmlHttpRequest",
            },
        )
        # Google rotates some cookies on every request. The old ones stop
        # working after a while, so the new values have to be stored.
        merged = merge_cookies(self._data[CONF_COOKIE], cookies)
        if merged != self._data[CONF_COOKIE]:
            self._data[CONF_COOKIE] = merged
            if self._on_cookie_change:
                self._on_cookie_change(merged)
        return self._parse(result)

    async def _from_refresh_token(self) -> tuple[str, float]:
        result, _ = await self._request(
            "POST",
            URL(SSO_URL),
            headers={
                "Authorization": f"Bearer {self._data[CONF_REFRESH_TOKEN]}",
                "x-oauth-client-id": SSO_CLIENT_ID,
                "User-Agent": SSO_USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
            data={
                "app_id": "com.google.Chromecast",
                "client_id": SSO_CLIENT_ID,
                "device_id": self._data[CONF_SSO_DEVICE_ID],
                "hl": "en-US",
                "lib_ver": "3.4",
                "passcode_present": "YES",
                "response_type": "token",
                "scope": SSO_SCOPES,
            },
        )
        return self._parse(result)

    async def _request(
        self, method: str, url: URL, **kwargs: Any
    ) -> tuple[dict[str, Any], dict[str, str]]:
        # Errors never include the response or URL: both can hold credentials.
        try:
            async with self._session.request(
                method, url, allow_redirects=False, timeout=TIMEOUT, **kwargs
            ) as response:
                if response.status in (400, 401, 403) or 300 <= response.status < 400:
                    raise AuthError(f"sign-in rejected (HTTP {response.status})")
                if response.status != 200:
                    raise ConnectError(f"sign-in failed (HTTP {response.status})")
                cookies = {}
                for header in response.headers.getall("Set-Cookie", []):
                    try:
                        parsed = SimpleCookie(header)
                    except CookieError:
                        continue
                    cookies.update({k: m.value for k, m in parsed.items() if m.value})
                result = await response.json(content_type=None)
        except (ClientError, TimeoutError) as err:
            raise ConnectError(f"sign-in failed ({type(err).__name__})") from None
        except ValueError:
            raise ConnectError("sign-in gave an unreadable answer") from None
        if not isinstance(result, dict):
            raise ConnectError("sign-in gave an unexpected answer")
        return result, cookies

    @staticmethod
    def _parse(result: dict[str, Any]) -> tuple[str, float]:
        if result.get("error"):
            raise AuthError("sign-in rejected")
        for key in ("token", "accessToken", "access_token"):
            if isinstance(token := result.get(key), str) and token.strip():
                break
        else:
            raise AuthError("sign-in returned no access token")
        try:
            lifetime = float(result.get("expiresIn") or result.get("expires_in") or 0)
        except TypeError, ValueError:
            lifetime = 0
        return token.strip(), lifetime or 3600
