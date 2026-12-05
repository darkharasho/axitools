"""OAuth authorization server for the MCP endpoint, proxying sign-in to Discord.

The MCP client does OAuth with us. Clients register themselves, so the user
first approves the client on our consent page (CSRF cookie). The approval sets
a flow cookie bound to the state, then we send the user to Discord (scope
``identify`` only). The callback is refused without that flow cookie, so a
Discord URL alone can't mint a code for another client. We learn the user's
id, then issue our own code and tokens.
The Discord access token is used for one ``/users/@me`` call and dropped: it
is never logged or stored.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import time
from urllib.parse import urlencode, urlparse

import aiohttp
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from axitools.mcp.access import UNAVAILABLE, user_blocked
from axitools.mcp.store import McpAuthStore

log = logging.getLogger(__name__)

DISCORD_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
DISCORD_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_ME_URL = "https://discord.com/api/users/@me"
CALLBACK_PATH = "/oauth/discord/callback"
MCP_PATH = "/mcp"
CONSENT_PATH = "/oauth/consent"
COOKIE_PATH = "/oauth"
COOKIE_MAX_AGE = 600
CSRF_COOKIE = "axt_mcp_csrf"
FLOW_COOKIE = "axt_mcp_flow"

DEFAULT_SCOPES = ["axitools"]
PENDING_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
DISCORD_TIMEOUT = 10

EXPIRED_TEXT = "Sign-in expired. Start again from your MCP client."
DISCORD_FAILED_TEXT = "Discord sign-in failed. Try again."

CONSENT_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "frame-ancestors 'none'; default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self' https://discord.com"
    ),
    "Cache-Control": "no-store",
}

CONSENT_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Allow access to AxiTools</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 32rem; margin: 4rem auto; padding: 0 1rem; line-height: 1.5; }}
button {{ font: inherit; padding: .6rem 1.2rem; cursor: pointer; }}
a {{ margin-left: 1rem; }}
</style>
</head>
<body>
<h1>Allow access to AxiTools?</h1>
<p><strong>{client}</strong> wants to manage AxiTools for you in the servers where you have Manage Server.
After you sign in with Discord you'll be sent to <strong>{host}</strong>.</p>
<form method="post" action="{action}">
<input type="hidden" name="state" value="{state}">
<input type="hidden" name="csrf" value="{csrf}">
<button type="submit">Allow and continue with Discord</button>
<a href="{cancel}">Cancel</a>
</form>
</body>
</html>
"""


class _DiscordError(Exception):
    pass


class DiscordOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(
        self,
        bot,
        store: McpAuthStore,
        *,
        client_id: str,
        client_secret: str,
        public_url: str,
    ) -> None:
        self.bot = bot
        self.store = store
        self._client_id = client_id
        self._client_secret = client_secret
        self.public_url = public_url.rstrip("/")
        self.callback_url = f"{self.public_url}{CALLBACK_PATH}"
        # The one RFC 8707 resource we issue tokens for. Every token is for
        # this resource, so it is not stored per token.
        self.resource_url = f"{self.public_url}{MCP_PATH}"

    # Clients -------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = await asyncio.to_thread(self.store.get_client, client_id)
        return OAuthClientInformationFull.model_validate_json(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await asyncio.to_thread(self.store.save_client, client_info.client_id, client_info.model_dump_json())

    # Authorization -------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        # Clients register themselves, so the user must approve this client
        # on our consent page before we forward them to Discord.
        if params.resource is not None and params.resource.rstrip("/") != self.resource_url:
            raise AuthorizeError(error="invalid_target", error_description="Unknown resource.")
        state = secrets.token_urlsafe(32)
        pending = json.dumps({"client_id": client.client_id, "params": params.model_dump_json()})
        await asyncio.to_thread(self.store.put_pending, state, pending, time.time() + PENDING_TTL)
        return f"{self.public_url}{CONSENT_PATH}?{urlencode({'state': state})}"

    def _discord_authorize_url(self, state: str) -> str:
        query = urlencode({
            "client_id": self._client_id,
            "redirect_uri": self.callback_url,
            "response_type": "code",
            "scope": "identify",
            "state": state,
            "prompt": "none",
        })
        return f"{DISCORD_AUTHORIZE_URL}?{query}"

    @staticmethod
    def _expired() -> Response:
        return PlainTextResponse(EXPIRED_TEXT, status_code=400)

    @staticmethod
    def _set_cookie(response: Response, key: str, value: str) -> None:
        response.set_cookie(
            key, value, max_age=COOKIE_MAX_AGE, path=COOKIE_PATH,
            secure=True, httponly=True, samesite="lax",
        )

    @staticmethod
    def _clear_cookie(response: Response, key: str) -> None:
        response.delete_cookie(key, path=COOKIE_PATH, secure=True, httponly=True, samesite="lax")

    async def _load_pending(self, state: str | None, *, consume: bool):
        if not state:
            return None
        getter = self.store.pop_pending if consume else self.store.get_pending
        raw = await asyncio.to_thread(getter, state)
        if raw is None:
            return None
        pending = json.loads(raw)
        return pending["client_id"], AuthorizationParams.model_validate_json(pending["params"])

    async def handle_consent(self, request: Request) -> Response:
        if request.method == "POST":
            return await self._consent_post(request)
        return await self._consent_get(request)

    async def _consent_get(self, request: Request) -> Response:
        state = request.query_params.get("state")
        loaded = await self._load_pending(state, consume=False)
        if loaded is None:
            return self._expired()
        client_id, params = loaded
        client = await self.get_client(client_id)
        if client is None:
            return self._expired()
        client_label = client.client_name or client.client_id
        redirect_host = urlparse(str(params.redirect_uri)).hostname or str(params.redirect_uri)
        cancel_url = construct_redirect_uri(
            str(params.redirect_uri), error="access_denied", state=params.state
        )
        csrf = secrets.token_urlsafe(32)
        body = CONSENT_HTML.format(
            client=html.escape(client_label),
            host=html.escape(redirect_host),
            action=html.escape(CONSENT_PATH),
            state=html.escape(state),
            csrf=html.escape(csrf),
            cancel=html.escape(cancel_url),
        )
        response = HTMLResponse(body, headers=CONSENT_HEADERS)
        self._set_cookie(response, CSRF_COOKIE, csrf)
        return response

    async def _consent_post(self, request: Request) -> Response:
        form = await request.form()
        state = form.get("state")
        form_csrf = form.get("csrf")
        cookie_csrf = request.cookies.get(CSRF_COOKIE)
        if not (
            isinstance(state, str) and isinstance(form_csrf, str) and cookie_csrf
            and secrets.compare_digest(cookie_csrf.encode(), form_csrf.encode())
        ):
            return self._expired()
        if await self._load_pending(state, consume=False) is None:
            return self._expired()
        response = RedirectResponse(self._discord_authorize_url(state), status_code=302)
        self._set_cookie(response, FLOW_COOKIE, state)
        self._clear_cookie(response, CSRF_COOKIE)
        return response

    async def _discord_user_id(self, code: str) -> int:
        """Swap Discord's code for the user's id. The Discord token stays local."""
        timeout = aiohttp.ClientTimeout(total=DISCORD_TIMEOUT)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    DISCORD_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.callback_url,
                    },
                    auth=aiohttp.BasicAuth(self._client_id, self._client_secret),
                ) as resp:
                    resp.raise_for_status()
                    discord_token = (await resp.json())["access_token"]
                async with session.get(
                    DISCORD_ME_URL, headers={"Authorization": f"Bearer {discord_token}"}
                ) as resp:
                    resp.raise_for_status()
                    user_id = str((await resp.json())["id"])
                del discord_token  # used once, never kept
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
            # Log the exception type only: messages could echo request data.
            log.warning("Discord sign-in failed: %s", type(exc).__name__)
            raise _DiscordError() from None
        if not (user_id.isascii() and user_id.isdigit()):
            log.warning("Discord sign-in failed: malformed user id")
            raise _DiscordError()
        return int(user_id)

    async def handle_discord_callback(self, request: Request) -> Response:
        response = await self._callback(request)
        self._clear_cookie(response, FLOW_COOKIE)
        return response

    async def _callback(self, request: Request) -> Response:
        state = request.query_params.get("state")
        flow = request.cookies.get(FLOW_COOKIE)
        # The flow cookie proves this browser went through our consent page
        # for this exact state. Without it, refuse and leave the pending
        # record alone.
        if not (state and flow and secrets.compare_digest(flow.encode(), state.encode())):
            return self._expired()

        if request.query_params.get("error"):
            loaded = await self._load_pending(state, consume=True)
            if loaded is None:
                return self._expired()
            _, params = loaded
            return RedirectResponse(
                construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state),
                status_code=302,
            )

        code = request.query_params.get("code")
        if not code:
            return self._expired()
        loaded = await self._load_pending(state, consume=True)
        if loaded is None:
            return self._expired()
        client_id, params = loaded
        redirect_uri = str(params.redirect_uri)

        try:
            user_id = await self._discord_user_id(code)
        except _DiscordError:
            return PlainTextResponse(DISCORD_FAILED_TEXT, status_code=502)

        if user_blocked(self.bot, user_id):
            return RedirectResponse(
                construct_redirect_uri(
                    redirect_uri,
                    error="access_denied",
                    error_description=UNAVAILABLE,
                    state=params.state,
                ),
                status_code=302,
            )

        mcp_code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=mcp_code,
            scopes=params.scopes or list(DEFAULT_SCOPES),
            expires_at=time.time() + CODE_TTL,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=str(user_id),
        )
        await asyncio.to_thread(
            self.store.put_code, mcp_code, auth_code.model_dump_json(), auth_code.expires_at
        )
        return RedirectResponse(
            construct_redirect_uri(redirect_uri, code=mcp_code, state=params.state),
            status_code=302,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        raw = await asyncio.to_thread(self.store.get_code, authorization_code)
        if raw is None:
            return None
        code = AuthorizationCode.model_validate_json(raw)
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Only the caller that actually removes the code may use it.
        if not await asyncio.to_thread(self.store.delete_code, authorization_code.code):
            raise TokenError(error="invalid_grant", error_description="Authorization code already used.")
        if authorization_code.subject is None or user_blocked(self.bot, int(authorization_code.subject)):
            raise TokenError(error="invalid_grant")
        return await self._issue_tokens(
            int(authorization_code.subject), client.client_id, authorization_code.scopes
        )

    # Tokens --------------------------------------------------------------
    async def _issue_tokens(self, user_id: int, client_id: str, scopes: list[str]) -> OAuthToken:
        now = time.time()
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        scopes_json = json.dumps(list(scopes))
        await asyncio.to_thread(
            self.store.put_token, access, "access", user_id, client_id, scopes_json, now + ACCESS_TTL
        )
        await asyncio.to_thread(
            self.store.put_token, refresh, "refresh", user_id, client_id, scopes_json, now + REFRESH_TTL
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = await asyncio.to_thread(self.store.get_token, refresh_token, "refresh")
        if row is None or row.client_id != client.client_id:
            return None
        if user_blocked(self.bot, row.user_id):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row.client_id,
            scopes=row.scopes,
            expires_at=int(row.expires_at),
            subject=str(row.user_id),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotation: the old refresh token dies first, and only the caller that
        # actually removed it gets a new pair. The new pair keeps the stored scopes.
        if not await asyncio.to_thread(self.store.delete_token, refresh_token.token):
            raise TokenError(error="invalid_grant", error_description="Refresh token already used.")
        if refresh_token.subject is None:
            raise TokenError(error="invalid_grant")
        return await self._issue_tokens(int(refresh_token.subject), client.client_id, refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await asyncio.to_thread(self.store.get_token, token, "access")
        if row is None:
            return None
        return AccessToken(
            token=token,
            client_id=row.client_id,
            scopes=row.scopes,
            expires_at=int(row.expires_at),
            resource=self.resource_url,
            subject=str(row.user_id),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await asyncio.to_thread(self.store.delete_token, token.token)
