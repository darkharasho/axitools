import re
import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import AnyUrl
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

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
EXPIRED = "Sign-in expired. Start again from your MCP client."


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


def make_app(provider):
    return Starlette(routes=[
        Route("/oauth/consent", provider.handle_consent, methods=["GET", "POST"]),
        Route("/oauth/discord/callback", provider.handle_discord_callback, methods=["GET"]),
    ])


def make_http(provider):
    return TestClient(make_app(provider), base_url="https://testserver", follow_redirects=False)


def mock_discord(m, user_id=USER):
    m.post(DISCORD_TOKEN_URL, payload={"access_token": DISCORD_ACCESS, "token_type": "Bearer"})
    m.get(DISCORD_ME_URL, payload={"id": user_id, "username": "alice"})


def csrf_from(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


async def start(provider, client=None):
    client = client or make_client()
    await provider.register_client(client)
    url = await provider.authorize(client, make_params())
    state = parse_qs(urlparse(url).query)["state"][0]
    return client, state


def consent(http, state):
    """GET then POST the consent page; returns the POST response."""
    page = http.get(f"/oauth/consent?state={state}")
    assert page.status_code == 200
    return http.post("/oauth/consent", data={"state": state, "csrf": csrf_from(page.text)})


async def get_code(provider, mock_aioresponse):
    client, state = await start(provider)
    http = make_http(provider)
    assert consent(http, state).status_code == 302
    mock_discord(mock_aioresponse)
    resp = http.get(f"/oauth/discord/callback?code=dcode&state={state}")
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    return client, q["code"][0]


async def get_tokens(provider, mock_aioresponse):
    client, code = await get_code(provider, mock_aioresponse)
    auth_code = await provider.load_authorization_code(client, code)
    return client, await provider.exchange_authorization_code(client, auth_code)


async def callback_after_consent(provider, query_fmt="code=dcode&state={state}"):
    client, state = await start(provider)
    http = make_http(provider)
    assert consent(http, state).status_code == 302
    return http, state, http.get("/oauth/discord/callback?" + query_fmt.format(state=state))


async def test_register_and_get_client(store):
    provider = make_provider(store)
    client = make_client()
    await provider.register_client(client)
    loaded = await provider.get_client("mcp-client")
    assert loaded == client
    assert await provider.get_client("nope") is None


async def test_authorize_returns_consent_url(store):
    provider = make_provider(store)
    url = await provider.authorize(make_client(), make_params())
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{PUBLIC}/oauth/consent"
    state = parse_qs(parsed.query)["state"][0]
    assert len(state) >= 32 and state != "client-state"
    assert store.get_pending(state) is not None


async def test_consent_get_escapes_and_sets_csrf_cookie(store):
    provider = make_provider(store)
    client = OAuthClientInformationFull(
        client_id="mcp-client", client_name="<script>alert(1)</script>",
        redirect_uris=[AnyUrl(CLIENT_REDIRECT)],
    )
    _, state = await start(provider, client)
    resp = make_http(provider).get(f"/oauth/consent?state={state}")
    assert resp.status_code == 200
    assert "<script>" not in resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
    assert "client.example" in resp.text
    assert "Allow and continue with Discord" in resp.text
    assert f'name="state" value="{state}"' in resp.text
    assert resp.headers["x-frame-options"] == "DENY"
    csp = resp.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "form-action 'self' https://discord.com" in csp
    assert resp.headers["cache-control"] == "no-store"
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith(f"axt_mcp_csrf={csrf_from(resp.text)};")
    low = cookie.lower()
    assert "httponly" in low and "secure" in low and "samesite=lax" in low
    assert "path=/oauth" in low and "max-age=600" in low
    # GET does not consume the pending record.
    assert store.get_pending(state) is not None


async def test_consent_get_falls_back_to_client_id(store):
    provider = make_provider(store)
    _, state = await start(provider)
    assert "mcp-client" in make_http(provider).get(f"/oauth/consent?state={state}").text


async def test_consent_get_unknown_state_400(store):
    resp = make_http(make_provider(store)).get("/oauth/consent?state=nope")
    assert resp.status_code == 400
    assert resp.text == EXPIRED


async def test_consent_post_without_cookie_400(store):
    provider = make_provider(store)
    _, state = await start(provider)
    page = make_http(provider).get(f"/oauth/consent?state={state}")
    fresh = make_http(provider)  # no csrf cookie
    resp = fresh.post("/oauth/consent", data={"state": state, "csrf": csrf_from(page.text)})
    assert resp.status_code == 400
    assert resp.text == EXPIRED


async def test_consent_post_mismatched_csrf_400(store):
    provider = make_provider(store)
    _, state = await start(provider)
    http = make_http(provider)
    http.get(f"/oauth/consent?state={state}")
    resp = http.post("/oauth/consent", data={"state": state, "csrf": "wrong"})
    assert resp.status_code == 400
    assert "axt_mcp_flow" not in http.cookies


async def test_consent_post_redirects_to_discord(store):
    provider = make_provider(store)
    _, state = await start(provider)
    http = make_http(provider)
    resp = consent(http, state)
    assert resp.status_code == 302
    parsed = urlparse(resp.headers["location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://discord.com/oauth2/authorize"
    q = parse_qs(parsed.query)
    assert q["scope"] == ["identify"]
    assert q["client_id"] == ["dcid"]
    assert q["response_type"] == ["code"]
    assert q["prompt"] == ["none"]
    assert q["redirect_uri"] == [f"{PUBLIC}/oauth/discord/callback"]
    assert q["state"] == [state]
    cookies = resp.headers.get_list("set-cookie")
    flow = next(c for c in cookies if c.startswith("axt_mcp_flow="))
    assert flow.startswith(f"axt_mcp_flow={state};")
    assert "httponly" in flow.lower() and "secure" in flow.lower() and "path=/oauth" in flow.lower()
    assert any(c.startswith("axt_mcp_csrf=") and "max-age=0" in c.lower() for c in cookies)


async def test_callback_without_flow_cookie_is_refused(store, mock_aioresponse):
    """The confused-deputy attack: a victim lands on our callback straight
    from a Discord URL the attacker sent, without passing our consent page."""
    provider = make_provider(store)
    _, state = await start(provider)
    mock_discord(mock_aioresponse)
    resp = make_http(provider).get(f"/oauth/discord/callback?code=dcode&state={state}")
    assert resp.status_code == 400
    assert resp.text == EXPIRED
    assert "location" not in resp.headers
    assert not mock_aioresponse.requests  # Discord never called, no code issued
    assert store.get_pending(state) is not None  # not consumed


async def test_callback_flow_cookie_for_other_state_refused(store, mock_aioresponse):
    provider = make_provider(store)
    _, state_a = await start(provider)
    _, state_b = await start(provider)
    http = make_http(provider)
    assert consent(http, state_a).status_code == 302
    mock_discord(mock_aioresponse)
    resp = http.get(f"/oauth/discord/callback?code=dcode&state={state_b}")
    assert resp.status_code == 400
    assert store.get_pending(state_b) is not None


async def test_full_flow_with_cookies(store, mock_aioresponse):
    provider = make_provider(store)
    client, state = await start(provider)
    http = make_http(provider)
    assert consent(http, state).status_code == 302
    mock_discord(mock_aioresponse)
    resp = http.get(f"/oauth/discord/callback?code=dcode&state={state}")
    assert resp.status_code == 302
    assert any(c.startswith("axt_mcp_flow=") and "max-age=0" in c.lower()
               for c in resp.headers.get_list("set-cookie"))
    loc = urlparse(resp.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CLIENT_REDIRECT
    q = parse_qs(loc.query)
    assert q["state"] == ["client-state"]
    auth_code = await provider.load_authorization_code(client, q["code"][0])
    assert auth_code.subject == USER
    assert auth_code.scopes == ["axitools"]
    assert auth_code.client_id == "mcp-client"
    assert abs(auth_code.expires_at - (time.time() + 300)) < 5
    tokens = await provider.exchange_authorization_code(client, auth_code)
    assert (await provider.load_access_token(tokens.access_token)).subject == USER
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
    http = make_http(provider)
    http.cookies.set("axt_mcp_flow", "s", domain="testserver.local", path="/oauth")
    resp = http.get("/oauth/discord/callback?code=c&state=s")
    assert resp.status_code == 400
    assert resp.text == EXPIRED


async def test_callback_missing_params_400(store):
    resp = make_http(make_provider(store)).get("/oauth/discord/callback")
    assert resp.status_code == 400


async def test_callback_state_single_use(store, mock_aioresponse):
    provider = make_provider(store)
    client, state = await start(provider)
    http = make_http(provider)
    assert consent(http, state).status_code == 302
    mock_discord(mock_aioresponse)
    assert http.get(f"/oauth/discord/callback?code=dcode&state={state}").status_code == 302
    http.cookies.set("axt_mcp_flow", state, domain="testserver.local", path="/oauth")
    assert http.get(f"/oauth/discord/callback?code=dcode&state={state}").status_code == 400


async def test_discord_cancel_redirects_access_denied(store):
    provider = make_provider(store)
    _, state, resp = await callback_after_consent(
        provider, "error=access_denied&error_description=nope&state={state}"
    )
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    assert q["error"] == ["access_denied"]
    assert q["state"] == ["client-state"]
    assert "code" not in q
    assert store.get_pending(state) is None


async def test_callback_blocked_user_gets_access_denied(store, mock_aioresponse):
    provider = make_provider(store, make_bot(denied=[("discord_user", USER)]))
    mock_discord(mock_aioresponse)
    _, _, resp = await callback_after_consent(provider)
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    assert q["error"] == ["access_denied"]
    assert q["error_description"] == ["Unavailable."]
    assert "code" not in q


async def test_callback_discord_failure_502(store, mock_aioresponse):
    provider = make_provider(store)
    mock_aioresponse.post(DISCORD_TOKEN_URL, status=400, payload={"error": "invalid_grant"})
    _, _, resp = await callback_after_consent(provider)
    assert resp.status_code == 502
    assert resp.text == "Discord sign-in failed. Try again."


async def test_callback_discord_me_failure_502(store, mock_aioresponse):
    provider = make_provider(store)
    mock_aioresponse.post(DISCORD_TOKEN_URL, payload={"access_token": DISCORD_ACCESS})
    mock_aioresponse.get(DISCORD_ME_URL, status=401)
    _, _, resp = await callback_after_consent(provider)
    assert resp.status_code == 502


async def test_exchange_refused_when_blocked_after_callback(store, mock_aioresponse):
    bot = make_bot()
    provider = make_provider(store, bot)
    client, code = await get_code(provider, mock_aioresponse)
    auth_code = await provider.load_authorization_code(client, code)
    bot.remote_config.set_denylist([hash_identity("discord_user", USER)])
    with pytest.raises(TokenError) as exc:
        await provider.exchange_authorization_code(client, auth_code)
    assert exc.value.error == "invalid_grant"


async def test_discord_token_not_stored(store, mock_aioresponse):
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


async def test_tokens_are_for_the_mcp_resource(store, mock_aioresponse):
    provider = make_provider(store)
    _, tokens = await get_tokens(provider, mock_aioresponse)
    loaded = await provider.load_access_token(tokens.access_token)
    assert loaded.resource == f"{PUBLIC}/mcp"


async def test_authorize_resource_must_be_ours(store):
    from mcp.server.auth.provider import AuthorizeError

    provider = make_provider(store)
    for ok in (None, f"{PUBLIC}/mcp", f"{PUBLIC}/mcp/"):
        params = make_params()
        params.resource = ok
        assert (await provider.authorize(make_client(), params)).startswith(f"{PUBLIC}/oauth/consent?")
    params = make_params()
    params.resource = "https://other.example/mcp"
    with pytest.raises(AuthorizeError) as exc:
        await provider.authorize(make_client(), params)
    assert exc.value.error == "invalid_target"
