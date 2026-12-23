"""Tests for the interactive loopback login flow (``deputy_mcp.oauth.run_login_flow``).

The browser step is simulated: ``webbrowser.open`` is monkeypatched to a function
that reads the ``redirect_uri`` and ``state`` out of the authorize URL and fires the
real ``GET /callback`` against the one-shot loopback server that ``run_login_flow``
started — exactly what a browser would do after the user approves. The callback is
sent with ``urllib`` (NOT httpx) so it reaches the actual loopback server instead of
being captured by respx; only the token-endpoint exchange is respx-mocked.

Covered: the happy path returns the exchanged tokens; a mismatched ``state`` is
rejected (CSRF guard); a callback that never arrives times out cleanly; and a config
without client credentials cannot start a login. All values are FICTIONAL.
"""

from __future__ import annotations

import socket
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
import respx

from deputy_mcp import oauth
from deputy_mcp.client.errors import DeputyAuthError, DeputyConfigError, DeputyError
from deputy_mcp.config import DeputyConfig
from deputy_mcp.oauth import TOKEN_URL, run_login_flow
from deputy_mcp.token_store import FileTokenStore

_INSTALL_ORIGIN = "https://acme.eu.deputy.com"
_CLIENT_ID = "fake-oauth-client-id"
_CLIENT_SECRET = "fake-oauth-client-secret"  # fictional, not a real secret


def _free_port() -> int:
    """Reserve and release an ephemeral local port to minimize bind clashes."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("localhost", 0))
        return int(sock.getsockname()[1])


def _oauth_config(port: int, store_path: Path) -> DeputyConfig:
    return DeputyConfig.from_env(
        {
            "DEPUTY_OAUTH_CLIENT_ID": _CLIENT_ID,
            "DEPUTY_OAUTH_CLIENT_SECRET": _CLIENT_SECRET,
            "DEPUTY_OAUTH_REDIRECT_PORT": str(port),
            "DEPUTY_TOKEN_STORE": str(store_path),
            "DEPUTY_TIMEOUT": "5",
        }
    )


def _callback_firer(
    state_override: str | None = None, host: str = "127.0.0.1"
) -> Callable[[str], bool]:
    """Build a fake ``webbrowser.open`` that drives the loopback callback.

    Parses the ``redirect_uri`` + ``state`` from the authorize URL and issues the
    ``GET /callback?code=..&state=..`` a browser would. ``state_override`` forces a
    wrong state for the CSRF-rejection test. The default ``host`` skips the two seconds
    Windows spends trying IPv6 first for ``localhost``.
    """

    def _open(authorize_url: str) -> bool:
        query = parse_qs(urlparse(authorize_url).query)
        redirect_uri = query["redirect_uri"][0]
        state = state_override if state_override is not None else query["state"][0]
        callback = f"{redirect_uri}?{urlencode({'code': 'fake-auth-code', 'state': state})}"
        callback = callback.replace("localhost", host, 1)
        # A proxy exception for "localhost" does not cover 127.0.0.1, so use no proxy.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(callback, timeout=5) as response:  # loopback callback
            response.read()
        return True

    return _open


async def test_run_login_flow_success_returns_exchanged_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "token.json"
    config = _oauth_config(_free_port(), store_path)
    # The one test that calls the redirect URI exactly as registered.
    monkeypatch.setattr("webbrowser.open", _callback_firer(host="localhost"))

    token_body = {
        "access_token": "flow-access",
        "refresh_token": "flow-refresh",
        "token_type": "Bearer",
        "expires_in": 3600,
        "endpoint": _INSTALL_ORIGIN,
    }
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=token_body))
        tokens = await run_login_flow(config)

    # run_login_flow exchanges the code and returns the tokens; persistence to the
    # store is the CLI `login` command's step (TokenStore round-trip is in test_oauth.py).
    assert token_route.call_count == 1
    assert tokens.access_token == "flow-access"
    assert tokens.refresh_token == "flow-refresh"
    assert tokens.base_url == _INSTALL_ORIGIN
    # The exchanged tokens are persistable: saving and reloading round-trips them.
    FileTokenStore(store_path).save(tokens)
    reloaded = FileTokenStore(store_path).load()
    assert reloaded is not None
    assert reloaded.access_token == "flow-access"


async def test_run_login_flow_rejects_state_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _oauth_config(_free_port(), tmp_path / "token.json")
    monkeypatch.setattr("webbrowser.open", _callback_firer(state_override="attacker-state"))

    # No token route is registered: the flow must reject the callback before exchanging.
    with pytest.raises(DeputyAuthError) as excinfo:
        await run_login_flow(config)
    assert "state" in str(excinfo.value).lower()


async def test_run_login_flow_times_out_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _oauth_config(_free_port(), tmp_path / "token.json")
    # A browser that never returns a callback: shorten the wait so the test is fast.
    monkeypatch.setattr(oauth, "_CALLBACK_TIMEOUT_S", 0.3)
    monkeypatch.setattr("webbrowser.open", lambda _url: True)

    with pytest.raises(DeputyAuthError) as excinfo:
        await run_login_flow(config)
    assert "timed out" in str(excinfo.value).lower()


async def test_run_login_flow_requires_client_credentials(tmp_path: Path) -> None:
    # run_login_flow needs client id + secret to start a fresh sign-in. A config that has
    # a valid auth path but no OAuth creds (here iCal mode) is rejected with a clear error.
    config = DeputyConfig.from_env(
        {
            "DEPUTY_CALENDAR_URL": "https://demo.eu.deputy.com/calendar?ap=fake",
            "DEPUTY_TOKEN_STORE": str(tmp_path / "token.json"),
        }
    )
    with pytest.raises(DeputyConfigError):
        await run_login_flow(config)


async def test_run_login_flow_survives_an_idle_browser_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Browsers open speculative connections that never send a request; one of those must
    # not block the callback that follows it.
    port = _free_port()
    config = _oauth_config(port, tmp_path / "token.json")
    fire = _callback_firer()
    idle: list[socket.socket] = []

    def _open(authorize_url: str) -> bool:
        idle.append(socket.create_connection(("127.0.0.1", port), timeout=5))
        return fire(authorize_url)

    monkeypatch.setattr("webbrowser.open", _open)
    body = {
        "access_token": "a",
        "refresh_token": "r",
        "expires_in": 60,
        "endpoint": _INSTALL_ORIGIN,
    }
    try:
        with respx.mock(assert_all_called=False) as router:
            router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))
            tokens = await run_login_flow(config)
    finally:
        for sock in idle:
            sock.close()
    assert tokens.access_token == "a"


async def test_run_login_flow_shows_the_link_when_no_browser_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _oauth_config(_free_port(), tmp_path / "token.json")
    monkeypatch.setattr(oauth, "_CALLBACK_TIMEOUT_S", 0.1)
    monkeypatch.setattr("webbrowser.open", lambda _url: False)
    with pytest.raises(DeputyAuthError, match="Timed out"):
        await run_login_flow(config)
    assert oauth.AUTHORIZE_URL in capsys.readouterr().out


async def test_a_second_login_on_a_busy_port_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows lets two sockets share a port when both ask for address reuse, so the
    # callback (and the authorization code) could land in the wrong process.
    monkeypatch.setattr(oauth, "_CALLBACK_TIMEOUT_S", 0.1)
    monkeypatch.setattr("webbrowser.open", lambda _url: True)
    port = _free_port()
    first = oauth._CallbackServer(("localhost", port), oauth._CallbackHandler)
    try:
        with pytest.raises(DeputyError, match="Could not start the loopback login server"):
            await run_login_flow(_oauth_config(port, tmp_path / "token.json"))
    finally:
        first.server_close()
