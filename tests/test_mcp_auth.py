import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import AnyUrl
from starlette.requests import Request

from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from axitools.mcp.auth import DiscordOAuthProvider
from axitools.mcp.store import McpAuthStore
from axitools.remote_config import RemoteConfig, hash_identity

pytestmark = pytest.mark.asyncio

USER = "123456789012345678"
PUBLIC = "https://mcp.axi.link"
CLIENT_REDIRECT = "https://client.example/cb"
DISCORD_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_ME_URL = "https://discord.com/api/users/@me"
DISCORD_ACCESS = "discord-access-SECRET-xyz"


def make_bot(denied=()):
    bot = MagicMock()
    bot.remote_config = RemoteConfig(None)
    bot.remote_config.set_denylist([hash_identity(k, v) for k, v in denied])
    return bot


@pytest.fixture
def store(tmp_path):
    return McpAuthStore(tmp_path)


def make_provider(store, bot=None):
    return DiscordOAuthProvider(
        bot or make_bot(), store, client_id="dcid", client_secret="dsecret", public_url=PUBLIC
    )


def make_client():
    return OAuthClientInformationFull(client_id="mcp-client", redirect_uris=[AnyUrl(CLIENT_REDIRECT)])


def make_params(state="client-state"):
    return AuthorizationParams(
        state=state,
        scopes=None,
        code_challenge="challenge",
        redirect_uri=AnyUrl(CLIENT_REDIRECT),
        redirect_uri_provided_explicitly=True,
    )


def make_request(query: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/oauth/discord/callback",
                    "query_string": query.encode(), "headers": []})


def mock_discord(m, user_id=USER):
    m.post(DISCORD_TOKEN_URL, payload={"access_token": DISCORD_ACCESS, "token_type": "Bearer"})
    m.get(DISCORD_ME_URL, payload={"id": user_id, "username": "alice"})


async def start(provider):
    client = make_client()
    await provider.register_client(client)
    url = await provider.authorize(client, make_params())
    state = parse_qs(urlparse(url).query)["state"][0]
    return client, state


async def get_code(provider, mock_aioresponse):
    client, state = await start(provider)
    mock_discord(mock_aioresponse)
    resp = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    return client, q["code"][0]


async def get_tokens(provider, mock_aioresponse):
    client, code = await get_code(provider, mock_aioresponse)
    auth_code = await provider.load_authorization_code(client, code)
    return client, await provider.exchange_authorization_code(client, auth_code)


async def test_register_and_get_client(store):
    provider = make_provider(store)
    client = make_client()
    await provider.register_client(client)
    loaded = await provider.get_client("mcp-client")
    assert loaded == client
    assert await provider.get_client("nope") is None


async def test_authorize_redirects_to_discord_identify_only(store):
    provider = make_provider(store)
    client = make_client()
    url = await provider.authorize(client, make_params())
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://discord.com/oauth2/authorize"
    q = parse_qs(parsed.query)
    assert q["scope"] == ["identify"]
    assert q["client_id"] == ["dcid"]
    assert q["response_type"] == ["code"]
    assert q["prompt"] == ["none"]
    assert q["redirect_uri"] == [f"{PUBLIC}/oauth/discord/callback"]
    assert len(q["state"][0]) >= 32
    assert q["state"][0] != "client-state"


async def test_callback_issues_code_bound_to_user(store, mock_aioresponse):
    provider = make_provider(store)
    client, state = await start(provider)
    mock_discord(mock_aioresponse)
    resp = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert resp.status_code == 302
    loc = urlparse(resp.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CLIENT_REDIRECT
    q = parse_qs(loc.query)
    assert q["state"] == ["client-state"]
    auth_code = await provider.load_authorization_code(client, q["code"][0])
    assert auth_code.subject == USER
    assert auth_code.scopes == ["axitools"]
    assert auth_code.client_id == "mcp-client"
    assert abs(auth_code.expires_at - (time.time() + 300)) < 5
    # Discord token request used basic auth and the callback redirect_uri.
    calls = {str(k[1]): v for k, v in mock_aioresponse.requests.items()}
    post = calls[DISCORD_TOKEN_URL][0].kwargs
    assert post["data"]["redirect_uri"] == f"{PUBLIC}/oauth/discord/callback"
    assert post["data"]["grant_type"] == "authorization_code"
    assert post["data"]["code"] == "dcode"
    assert post["auth"].login == "dcid"
    me = calls[DISCORD_ME_URL][0].kwargs
    assert me["headers"]["Authorization"] == f"Bearer {DISCORD_ACCESS}"


async def test_load_authorization_code_other_client_none(store, mock_aioresponse):
    provider = make_provider(store)
    _, code = await get_code(provider, mock_aioresponse)
    other = OAuthClientInformationFull(client_id="other", redirect_uris=[AnyUrl(CLIENT_REDIRECT)])
    assert await provider.load_authorization_code(other, code) is None


async def test_callback_unknown_state_400(store):
    provider = make_provider(store)
    resp = await provider.handle_discord_callback(make_request("code=c&state=s"))
    assert resp.status_code == 400
    assert resp.body.decode() == "Sign-in expired. Start again from your MCP client."


async def test_callback_missing_params_400(store):
    provider = make_provider(store)
    resp = await provider.handle_discord_callback(make_request(""))
    assert resp.status_code == 400


async def test_callback_state_single_use(store, mock_aioresponse):
    provider = make_provider(store)
    _, state = await start(provider)
    mock_discord(mock_aioresponse)
    first = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert first.status_code == 302
    second = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert second.status_code == 400


async def test_callback_blocked_user_gets_access_denied(store, mock_aioresponse):
    provider = make_provider(store, make_bot(denied=[("discord_user", USER)]))
    _, state = await start(provider)
    mock_discord(mock_aioresponse)
    resp = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    assert q["error"] == ["access_denied"]
    assert q["error_description"] == ["Unavailable."]
    assert "code" not in q


async def test_callback_discord_failure_502(store, mock_aioresponse):
    provider = make_provider(store)
    _, state = await start(provider)
    mock_aioresponse.post(DISCORD_TOKEN_URL, status=400, payload={"error": "invalid_grant"})
    resp = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert resp.status_code == 502
    assert resp.body.decode() == "Discord sign-in failed. Try again."


async def test_callback_discord_me_failure_502(store, mock_aioresponse):
    provider = make_provider(store)
    _, state = await start(provider)
    mock_aioresponse.post(DISCORD_TOKEN_URL, payload={"access_token": DISCORD_ACCESS})
    mock_aioresponse.get(DISCORD_ME_URL, status=401)
    resp = await provider.handle_discord_callback(make_request(f"code=dcode&state={state}"))
    assert resp.status_code == 502


async def test_discord_token_not_stored(store, mock_aioresponse):
    import sqlite3  # noqa: F401
    from axitools.storage import connect_encrypted

    provider = make_provider(store)
    await get_tokens(provider, mock_aioresponse)
    conn = connect_encrypted(store.path, store._key)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}"):
                assert DISCORD_ACCESS not in " ".join(str(v) for v in tuple(row))
    finally:
        conn.close()


async def test_code_single_use(store, mock_aioresponse):
    provider = make_provider(store)
    client, code = await get_code(provider, mock_aioresponse)
    auth_code = await provider.load_authorization_code(client, code)
    tokens = await provider.exchange_authorization_code(client, auth_code)
    assert tokens.access_token and tokens.refresh_token
    assert tokens.token_type == "Bearer"
    assert tokens.expires_in == 3600
    assert tokens.scope == "axitools"
    assert await provider.load_authorization_code(client, code) is None
    # A concurrent exchange that loaded the code before deletion must fail.
    with pytest.raises(TokenError) as exc:
        await provider.exchange_authorization_code(client, auth_code)
    assert exc.value.error == "invalid_grant"


async def test_access_token_ttl_one_hour(store, mock_aioresponse):
    provider = make_provider(store)
    _, tokens = await get_tokens(provider, mock_aioresponse)
    at = await provider.load_access_token(tokens.access_token)
    assert at.subject == USER
    assert at.client_id == "mcp-client"
    assert at.scopes == ["axitools"]
    assert isinstance(at.expires_at, int)
    assert abs(at.expires_at - (time.time() + 3600)) <= 5
    assert await provider.load_access_token(tokens.refresh_token) is None
    assert await provider.load_access_token("bogus") is None


async def test_refresh_token_ttl_thirty_days(store, mock_aioresponse):
    provider = make_provider(store)
    client, tokens = await get_tokens(provider, mock_aioresponse)
    rt = await provider.load_refresh_token(client, tokens.refresh_token)
    assert rt.subject == USER
    assert abs(rt.expires_at - (time.time() + 30 * 86400)) <= 5
    assert await provider.load_refresh_token(client, tokens.access_token) is None
    other = OAuthClientInformationFull(client_id="other", redirect_uris=[AnyUrl(CLIENT_REDIRECT)])
    assert await provider.load_refresh_token(other, tokens.refresh_token) is None


async def test_refresh_rotates_and_old_token_dies(store, mock_aioresponse):
    provider = make_provider(store)
    client, tokens = await get_tokens(provider, mock_aioresponse)
    rt = await provider.load_refresh_token(client, tokens.refresh_token)
    new = await provider.exchange_refresh_token(client, rt, rt.scopes)
    assert new.refresh_token != tokens.refresh_token
    assert new.access_token != tokens.access_token
    assert new.scope == "axitools"
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None
    assert (await provider.load_refresh_token(client, new.refresh_token)).subject == USER
    assert (await provider.load_access_token(new.access_token)).subject == USER


async def test_refresh_single_use(store, mock_aioresponse):
    provider = make_provider(store)
    client, tokens = await get_tokens(provider, mock_aioresponse)
    rt = await provider.load_refresh_token(client, tokens.refresh_token)
    await provider.exchange_refresh_token(client, rt, rt.scopes)
    with pytest.raises(TokenError) as exc:
        await provider.exchange_refresh_token(client, rt, rt.scopes)
    assert exc.value.error == "invalid_grant"


async def test_refresh_refused_when_blocked(store, mock_aioresponse):
    bot = make_bot()
    provider = make_provider(store, bot)
    client, tokens = await get_tokens(provider, mock_aioresponse)
    bot.remote_config.set_denylist([hash_identity("discord_user", USER)])
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None


async def test_revoke_token(store, mock_aioresponse):
    provider = make_provider(store)
    client, tokens = await get_tokens(provider, mock_aioresponse)
    at = await provider.load_access_token(tokens.access_token)
    await provider.revoke_token(at)
    assert await provider.load_access_token(tokens.access_token) is None
    rt = await provider.load_refresh_token(client, tokens.refresh_token)
    await provider.revoke_token(rt)
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None
    await provider.revoke_token(rt)  # already revoked: no error
