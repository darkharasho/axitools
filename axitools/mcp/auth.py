"""OAuth authorization server for the MCP endpoint, proxying sign-in to Discord.

The MCP client does OAuth with us; we send the user to Discord (scope
``identify`` only), learn their user id, then issue our own code and tokens.
The Discord access token is used for one ``/users/@me`` call and dropped: it
is never logged or stored.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from urllib.parse import urlencode

import aiohttp
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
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

DEFAULT_SCOPES = ["axitools"]
PENDING_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
DISCORD_TIMEOUT = 10

EXPIRED_TEXT = "Sign-in expired. Start again from your MCP client."
DISCORD_FAILED_TEXT = "Discord sign-in failed. Try again."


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

    # Clients -------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = await asyncio.to_thread(self.store.get_client, client_id)
        return OAuthClientInformationFull.model_validate_json(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await asyncio.to_thread(self.store.save_client, client_info.client_id, client_info.model_dump_json())

    # Authorization -------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        state = secrets.token_urlsafe(32)
        pending = json.dumps({"client_id": client.client_id, "params": params.model_dump_json()})
        await asyncio.to_thread(self.store.put_pending, state, pending, time.time() + PENDING_TTL)
        query = urlencode({
            "client_id": self._client_id,
            "redirect_uri": self.callback_url,
            "response_type": "code",
            "scope": "identify",
            "state": state,
            "prompt": "none",
        })
        return f"{DISCORD_AUTHORIZE_URL}?{query}"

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
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        if not code or not state:
            return PlainTextResponse(EXPIRED_TEXT, status_code=400)
        raw = await asyncio.to_thread(self.store.pop_pending, state)
        if raw is None:
            return PlainTextResponse(EXPIRED_TEXT, status_code=400)
        pending = json.loads(raw)
        client_id = pending["client_id"]
        params = AuthorizationParams.model_validate_json(pending["params"])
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
        if authorization_code.subject is None:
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
            subject=str(row.user_id),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await asyncio.to_thread(self.store.delete_token, token.token)
