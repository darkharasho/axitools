import base64
import hashlib
import json
import logging
import re
import secrets
import signal
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from axitools.mcp.server import McpConfig, build_mcp_app, mcp_config_from_env, start_mcp
from axitools.mcp.store import McpAuthStore
from axitools.remote_config import RemoteConfig
from axitools.storage import StorageManager

PUBLIC = "https://mcp.example"
USER = 4242
MANAGED = 123
OTHER = 456
CLIENT_REDIRECT = "https://client.example/cb"
DISCORD_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_ME_URL = "https://discord.com/api/users/@me"
ENV = {
    "DISCORD_CLIENT_ID": "dcid",
    "DISCORD_CLIENT_SECRET": "dsecret",
    "AXITOOLS_MCP_URL": PUBLIC + "/",
}
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def make_guild(guild_id, name, manager):
    guild = MagicMock()
    guild.id = guild_id
    guild.name = name
    guild.icon = None
    member = MagicMock()
    member.name = "alice"
    member.id = USER
    member.guild_permissions.manage_guild = manager
    guild.get_member.return_value = member
    return guild


class FakeBot:
    def __init__(self, root) -> None:
        self.storage = StorageManager(root)
        self.remote_config = RemoteConfig(None)
        self.guilds = [make_guild(MANAGED, "Vigil Keep", True), make_guild(OTHER, "Not Mine", False)]

    def get_guild(self, guild_id: int):
        return next((g for g in self.guilds if g.id == guild_id), None)


def make_config():
    return McpConfig(client_id="dcid", client_secret="dsecret", public_url=PUBLIC)


@pytest.fixture
def bot(tmp_path):
    return FakeBot(tmp_path)


@pytest.fixture
def app(bot, tmp_path):
    return build_mcp_app(bot, make_config(), McpAuthStore(tmp_path))


def http(app):
    return TestClient(app, base_url=PUBLIC, follow_redirects=False)


def set_env(monkeypatch, **overrides):
    for key, value in {**ENV, **overrides}.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


# Config ------------------------------------------------------------------
def test_config_from_env(monkeypatch):
    set_env(monkeypatch, AXITOOLS_MCP_PORT=None)
    config = mcp_config_from_env()
    assert config == McpConfig("dcid", "dsecret", PUBLIC, "127.0.0.1", 8643)
    monkeypatch.setenv("AXITOOLS_MCP_PORT", "9001")
    assert mcp_config_from_env().port == 9001


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", sorted(ENV))
async def test_disabled_without_env(monkeypatch, caplog, missing):
    set_env(monkeypatch, **{missing: None})
    caplog.set_level(logging.INFO, logger="axitools.mcp.server")
    assert mcp_config_from_env() is None
    assert await start_mcp(MagicMock()) is None
    messages = [r.getMessage() for r in caplog.records if r.name == "axitools.mcp.server"]
    assert messages == [
        "AxiTools MCP disabled: set DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET and AXITOOLS_MCP_URL"
    ]


# Discovery and auth ------------------------------------------------------
def test_discovery_metadata(app):
    client = http(app)
    meta = client.get("/.well-known/oauth-authorization-server")
    assert meta.status_code == 200
    body = meta.json()
    assert body["issuer"].rstrip("/") == PUBLIC
    assert body["registration_endpoint"] == f"{PUBLIC}/register"
    assert body["revocation_endpoint"] == f"{PUBLIC}/revoke"
    prm = client.get("/.well-known/oauth-protected-resource/mcp")
    assert prm.status_code == 200
    assert prm.json()["resource"].rstrip("/") == f"{PUBLIC}/mcp"


def test_mcp_requires_bearer(app):
    with http(app) as client:
        resp = client.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


# Full flow ---------------------------------------------------------------
def _sse_json(resp):
    if resp.headers["content-type"].startswith("application/json"):
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(resp.text)


def _sign_in(client, mock_aioresponse) -> str:
    reg = client.post("/register", json={
        "redirect_uris": [CLIENT_REDIRECT],
        "client_name": "Test client",
        "token_endpoint_auth_method": "none",
    })
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth = client.get("/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLIENT_REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "client-state",
        "scope": "axitools",
    })
    assert auth.status_code == 302, auth.text
    consent_url = urlparse(auth.headers["location"])
    assert f"{consent_url.scheme}://{consent_url.netloc}{consent_url.path}" == f"{PUBLIC}/oauth/consent"
    state = parse_qs(consent_url.query)["state"][0]

    page = client.get(f"/oauth/consent?state={state}")
    assert page.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    to_discord = client.post("/oauth/consent", data={"state": state, "csrf": csrf})
    assert to_discord.status_code == 302
    assert to_discord.headers["location"].startswith("https://discord.com/oauth2/authorize?")

    mock_aioresponse.post(DISCORD_TOKEN_URL, payload={"access_token": "d-access", "token_type": "Bearer"})
    mock_aioresponse.get(DISCORD_ME_URL, payload={"id": str(USER), "username": "alice"})
    back = client.get(f"/oauth/discord/callback?code=dcode&state={state}")
    assert back.status_code == 302, back.text
    q = parse_qs(urlparse(back.headers["location"]).query)
    assert q["state"] == ["client-state"]

    token = client.post("/token", data={
        "grant_type": "authorization_code",
        "code": q["code"][0],
        "redirect_uri": CLIENT_REDIRECT,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    assert token.status_code == 200, token.text
    return token.json()["access_token"]


def test_full_flow_reaches_tools(app, mock_aioresponse):
    with http(app) as client:
        access = _sign_in(client, mock_aioresponse)
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {access}"}

        init = client.post("/mcp", headers=headers, json=INITIALIZE)
        assert init.status_code == 200, init.text
        assert _sse_json(init)["result"]["serverInfo"]["name"] == "AxiTools"
        session = init.headers.get("mcp-session-id")
        if session:
            headers["mcp-session-id"] = session
        version = _sse_json(init)["result"]["protocolVersion"]
        headers["mcp-protocol-version"] = version

        note = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code in (200, 202)

        call = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "list_servers", "arguments": {}},
        })
        assert call.status_code == 200, call.text
        result = _sse_json(call)["result"]
        assert not result.get("isError")
        assert result["structuredContent"]["result"] == [
            {"id": str(MANAGED), "name": "Vigil Keep", "icon": None}
        ]


def _mcp_status(client, access) -> int:
    return client.post(
        "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"}, json=INITIALIZE
    ).status_code


def test_token_revoked_by_revoke_user_gets_401(app, tmp_path, mock_aioresponse):
    with http(app) as client:
        access = _sign_in(client, mock_aioresponse)
        assert _mcp_status(client, access) == 200
        assert McpAuthStore(tmp_path).revoke_user(USER) >= 1
        assert _mcp_status(client, access) == 401


def test_token_revoked_via_revoke_endpoint_gets_401(app, tmp_path, mock_aioresponse):
    with http(app) as client:
        access = _sign_in(client, mock_aioresponse)
        assert _mcp_status(client, access) == 200
        client_id = McpAuthStore(tmp_path).get_token(access, "access").client_id
        resp = client.post("/revoke", data={"token": access, "client_id": client_id, "client_secret": ""})
        assert resp.status_code == 200
        assert _mcp_status(client, access) == 401


def test_foreign_resource_refused(app):
    """A client asking for a token for some other resource is refused at /authorize."""
    with http(app) as client:
        reg = client.post("/register", json={
            "redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "none",
        })
        resp = client.get("/authorize", params={
            "response_type": "code",
            "client_id": reg.json()["client_id"],
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
            "state": "s",
            "resource": "https://other.example/mcp",
        })
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    assert q["error"] == ["invalid_target"]


def test_unknown_host_refused(app, mock_aioresponse):
    # DNS rebinding protection: only the public host and loopback are allowed,
    # even with a valid token.
    with http(app) as client:
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {_sign_in(client, mock_aioresponse)}"}
        results = {}
        for base in ("https://evil.example", "http://127.0.0.1:8643", PUBLIC):
            client.base_url = base
            results[base] = client.post("/mcp", headers=headers, json=INITIALIZE).status_code
    assert results == {"https://evil.example": 421, "http://127.0.0.1:8643": 200, PUBLIC: 200}


# Rate limit --------------------------------------------------------------
def test_rate_limit(app):
    client = http(app)
    body = {"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "none"}
    ip_a = {"cf-connecting-ip": "203.0.113.1"}
    for _ in range(10):
        assert client.post("/register", json=body, headers=ip_a).status_code == 201
    limited = client.post("/register", json=body, headers=ip_a)
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate_limited"}
    assert int(limited.headers["retry-after"]) >= 1
    other = client.post("/register", json=body, headers={"cf-connecting-ip": "203.0.113.2"})
    assert other.status_code == 201
    # Unlimited paths pass through for the limited IP.
    meta = client.get("/.well-known/oauth-authorization-server", headers=ip_a)
    assert meta.status_code == 200


def test_rate_limit_covers_consent(app):
    client = http(app)
    ip = {"cf-connecting-ip": "203.0.113.9"}
    codes = [client.get("/oauth/consent?state=x", headers=ip).status_code for _ in range(11)]
    assert codes[:10] == [400] * 10
    assert codes[10] == 429


# Lifecycle ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_signal_handlers_untouched(monkeypatch, tmp_path):
    set_env(monkeypatch, AXITOOLS_MCP_PORT="0")
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    handle = await start_mcp(FakeBot(tmp_path))
    assert handle is not None
    assert handle.server.started
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
    await handle.stop()
    assert handle.task.done()
    assert handle.purge_task.done()
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


@pytest.mark.asyncio
async def test_port_in_use_raises_oserror(monkeypatch, tmp_path):
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    try:
        set_env(monkeypatch, AXITOOLS_MCP_PORT=str(sock.getsockname()[1]))
        with pytest.raises(OSError):
            await start_mcp(FakeBot(tmp_path))
    finally:
        sock.close()


# Failure containment -----------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "mcp.axi.link", "http://mcp.axi.link", "ftp://mcp.axi.link", "https://", "https://mcp.axi.link/?x=1",
])
async def test_bad_url_disables(monkeypatch, caplog, tmp_path, url):
    set_env(monkeypatch, AXITOOLS_MCP_URL=url, AXITOOLS_MCP_PORT="0")
    caplog.set_level(logging.INFO, logger="axitools.mcp.server")
    assert mcp_config_from_env() is None
    assert await start_mcp(FakeBot(tmp_path)) is None
    warnings = [r for r in caplog.records if r.name == "axitools.mcp.server" and r.levelno == logging.WARNING]
    assert warnings and "AXITOOLS_MCP_URL" in warnings[0].getMessage()
    assert all("dsecret" not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8643", "http://localhost", "https://mcp.axi.link/"])
def test_loopback_http_and_https_allowed(monkeypatch, url):
    set_env(monkeypatch, AXITOOLS_MCP_URL=url)
    assert mcp_config_from_env().public_url == url.rstrip("/")


@pytest.mark.parametrize("port", ["abc", "-1", "70000", "8.5"])
def test_bad_port_disables(monkeypatch, caplog, port):
    set_env(monkeypatch, AXITOOLS_MCP_PORT=port)
    caplog.set_level(logging.WARNING, logger="axitools.mcp.server")
    assert mcp_config_from_env() is None
    assert any("AXITOOLS_MCP_PORT" in r.getMessage() for r in caplog.records)


def _handle_with(task, monkeypatch, stop_timeout=0.2):
    import asyncio

    from axitools.mcp import server as srv

    monkeypatch.setattr(srv, "STOP_TIMEOUT", stop_timeout)
    purge = asyncio.get_running_loop().create_future()
    purge_task = asyncio.ensure_future(purge)
    return srv.McpHandle(server=MagicMock(should_exit=False, force_exit=False), task=task, purge_task=purge_task)


@pytest.mark.asyncio
async def test_stop_bounded_when_serve_never_finishes(monkeypatch):
    import asyncio

    async def stuck():
        # Ignores the first cancel once, like a shutdown that is slow to unwind.
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0)

    task = asyncio.create_task(stuck())
    handle = _handle_with(task, monkeypatch)
    await asyncio.wait_for(handle.stop(), timeout=3)
    assert handle.server.should_exit and handle.server.force_exit
    assert task.done()


@pytest.mark.asyncio
async def test_stop_does_not_raise_when_serve_failed(monkeypatch, caplog):
    import asyncio

    async def boom():
        raise RuntimeError("serve exploded")

    task = asyncio.create_task(boom())
    await asyncio.sleep(0)
    handle = _handle_with(task, monkeypatch)
    caplog.set_level(logging.WARNING, logger="axitools.mcp.server")
    await handle.stop()  # must not raise
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_stop_with_open_stream_returns(monkeypatch, tmp_path):
    """A client holding the GET /mcp SSE stream open must not hang stop()."""
    import asyncio

    import aiohttp

    from axitools.mcp import server as srv

    monkeypatch.setattr(srv, "STOP_TIMEOUT", 2.0)
    monkeypatch.setattr(srv, "GRACEFUL_SHUTDOWN", 1)
    set_env(monkeypatch, AXITOOLS_MCP_PORT="0")
    handle = await start_mcp(FakeBot(tmp_path))
    port = handle.server.servers[0].sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    McpAuthStore(tmp_path).put_token("tok", "access", USER, "cid", json.dumps(["axitools"]), 9999999999)
    headers = {**MCP_HEADERS, "Authorization": "Bearer tok"}
    async with aiohttp.ClientSession() as client:
        async with client.post(f"{base}/mcp", headers=headers, json=INITIALIZE) as init:
            assert init.status == 200
            session_id = init.headers["mcp-session-id"]
            await init.read()
        stream_headers = {
            "Accept": "text/event-stream",
            "Authorization": "Bearer tok",
            "mcp-session-id": session_id,
            "mcp-protocol-version": "2025-06-18",
        }
        async with client.get(f"{base}/mcp", headers=stream_headers) as stream:
            assert stream.status == 200
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(handle.stop(), timeout=8)
            assert loop.time() - started < 6
    assert handle.task.done()


@pytest.mark.asyncio
async def test_bot_survives_mcp_failures(monkeypatch):
    from axitools import bot as bot_module

    class Boom:
        async def stop(self):
            raise RuntimeError("stop exploded")

    async def failing_start(_bot):
        raise ValueError("Issuer URL must be HTTPS")

    monkeypatch.setattr(bot_module, "start_mcp", failing_start)
    fake = MagicMock()
    fake._mcp = None
    await bot_module.AxiToolsBot._start_mcp(fake)
    assert fake._mcp is None

    fake._mcp = Boom()
    await bot_module.AxiToolsBot._stop_mcp(fake)
    assert fake._mcp is None
