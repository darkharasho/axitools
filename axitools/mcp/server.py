"""The MCP endpoint's ASGI app and its uvicorn server inside the bot process.

The server binds to loopback only; the public URL is a tunnel in front of it.
It is enabled only when DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET and
AXITOOLS_MCP_URL are all set.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from axitools.api.bridge_worker import RateLimiter
from axitools.mcp.auth import CALLBACK_PATH, CONSENT_PATH, MCP_PATH, DiscordOAuthProvider
from axitools.mcp.store import McpAuthStore
from axitools.mcp.tools import register_tools

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8643
SCOPES = ["axitools"]
RATE_PER_MINUTE = 20
RATE_BURST = 10
RATE_LIMITED_PATHS = frozenset({
    "/register", "/authorize", "/token", "/revoke", CALLBACK_PATH, CONSENT_PATH,
})
START_TIMEOUT = 10.0
GRACEFUL_SHUTDOWN = 5  # seconds uvicorn waits for open requests (SSE streams) on stop
STOP_TIMEOUT = 8.0  # stop() gives up waiting after this, then forces exit
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
PURGE_INTERVAL = 3600
DISABLED_TEXT = "AxiTools MCP disabled: set DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET and AXITOOLS_MCP_URL"


@dataclass(frozen=True)
class McpConfig:
    client_id: str
    client_secret: str
    public_url: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


def _valid_public_url(url: str) -> bool:
    """https, or http on loopback only; a host and no query or fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if not host or parts.query or parts.fragment:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host in LOOPBACK_HOSTS


def mcp_config_from_env() -> McpConfig | None:
    """The MCP config, or None when it is not set or not valid.

    A set-but-invalid value logs one warning naming the variable. Values are
    never logged, so the client secret can't leak.
    """
    client_id = os.environ.get("DISCORD_CLIENT_ID", "").strip()
    client_secret = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
    public_url = os.environ.get("AXITOOLS_MCP_URL", "").strip().rstrip("/")
    if not (client_id and client_secret and public_url):
        return None
    if not _valid_public_url(public_url):
        log.warning(
            "AxiTools MCP disabled: AXITOOLS_MCP_URL must be an https URL "
            "(http only for 127.0.0.1 or localhost)"
        )
        return None
    raw_port = os.environ.get("AXITOOLS_MCP_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else DEFAULT_PORT
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        log.warning("AxiTools MCP disabled: AXITOOLS_MCP_PORT must be a port number")
        return None
    return McpConfig(
        client_id=client_id,
        client_secret=client_secret,
        public_url=public_url,
        host=DEFAULT_HOST,
        port=port,
    )


def _env_missing() -> bool:
    return not all(
        os.environ.get(name, "").strip()
        for name in ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "AXITOOLS_MCP_URL")
    )


class RateLimitMiddleware:
    """Per-IP token bucket for the OAuth endpoints. Other paths pass through."""

    def __init__(self, app, *, rate_per_minute: int = RATE_PER_MINUTE, burst: int = RATE_BURST) -> None:
        self.app = app
        self.limiter = RateLimiter(rate_per_minute=rate_per_minute, burst=burst)

    @staticmethod
    def _client_ip(scope) -> str:
        for key, value in scope.get("headers") or []:
            if key == b"cf-connecting-ip":
                return value.decode("latin-1").strip()
        client = scope.get("client")
        return client[0] if client else "-"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") not in RATE_LIMITED_PATHS:
            await self.app(scope, receive, send)
            return
        wait = self.limiter.check(self._client_ip(scope))
        if wait is None:
            await self.app(scope, receive, send)
            return
        body = json.dumps({"error": "rate_limited"}).encode()
        await send({
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", str(int(wait + 0.999)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def build_mcp_app(bot, config: McpConfig, store: McpAuthStore) -> "RateLimitMiddleware":
    """The streamable-HTTP Starlette app, wrapped in the rate limiter (an ASGI app)."""
    public_url = config.public_url.rstrip("/")
    provider = DiscordOAuthProvider(
        bot,
        store,
        client_id=config.client_id,
        client_secret=config.client_secret,
        public_url=public_url,
    )
    mcp = MCPServer(
        "AxiTools",
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url,
            resource_server_url=f"{public_url}{MCP_PATH}",
            # Every token we issue is for this resource (the provider reports
            # it), so the bearer check can require it.
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=list(SCOPES), default_scopes=list(SCOPES)
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=list(SCOPES),
        ),
    )
    mcp.custom_route(CONSENT_PATH, methods=["GET", "POST"])(provider.handle_consent)
    mcp.custom_route(CALLBACK_PATH, methods=["GET"])(provider.handle_discord_callback)
    register_tools(mcp, bot)
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(public_url).netloc, "127.0.0.1:*"],
            allowed_origins=[public_url, "http://127.0.0.1:*"],
        ),
        host=config.host,
    )
    return RateLimitMiddleware(app)


class _QuietServer(uvicorn.Server):
    """uvicorn without signal handlers: the bot owns SIGINT/SIGTERM."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


@dataclass
class McpHandle:
    server: _QuietServer
    task: asyncio.Task
    purge_task: asyncio.Task

    async def stop(self) -> None:
        """Stop the server. Bounded in time and never raises."""
        self.server.should_exit = True
        self.purge_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self.purge_task
        if not self.task.done():
            await asyncio.wait({self.task}, timeout=STOP_TIMEOUT)
        if not self.task.done():
            log.warning("AxiTools MCP did not stop in %ss; forcing exit", STOP_TIMEOUT)
            self.server.force_exit = True
            await asyncio.wait({self.task}, timeout=1)
        if not self.task.done():
            self.task.cancel()
            await asyncio.wait({self.task}, timeout=1)
        if not self.task.done():
            log.warning("AxiTools MCP server task is still running; leaving it")
            return
        if self.task.cancelled():
            return
        exc = self.task.exception()
        if exc is not None:
            log.warning("AxiTools MCP server ended with an error: %s", type(exc).__name__)


async def _purge_loop(store: McpAuthStore) -> None:
    while True:
        try:
            await asyncio.to_thread(store.purge_expired)
        except Exception:
            log.exception("MCP auth purge failed")
        await asyncio.sleep(PURGE_INTERVAL)


async def _serve(server: _QuietServer, sock: socket.socket) -> None:
    # uvicorn calls sys.exit() when startup fails; keep that inside this task
    # so it can never take the bot down.
    try:
        await server.serve(sockets=[sock])
    except SystemExit:
        log.error("AxiTools MCP server stopped during startup")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Contain it here: the bot must keep running without the MCP.
        log.error("AxiTools MCP server stopped: %s", type(exc).__name__)
    finally:
        sock.close()


def _bind(host: str, port: int) -> socket.socket:
    """Bind here so a busy port raises OSError to the caller."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


async def start_mcp(bot) -> McpHandle | None:
    config = mcp_config_from_env()
    if config is None:
        if _env_missing():
            log.info(DISABLED_TEXT)
        return None
    store = await asyncio.to_thread(McpAuthStore, bot.storage.root)
    app = build_mcp_app(bot, config, store)
    sock = _bind(config.host, config.port)
    port = sock.getsockname()[1]
    server = _QuietServer(uvicorn.Config(
        app, host=config.host, port=port, log_level="warning", lifespan="on",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN,
    ))
    task = asyncio.create_task(_serve(server, sock))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + START_TIMEOUT
    while not server.started and not task.done() and loop.time() < deadline:
        await asyncio.sleep(0.05)
    if not server.started:
        server.should_exit = True
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise OSError("AxiTools MCP server did not start")
    purge_task = asyncio.create_task(_purge_loop(store))
    log.info(
        "AxiTools MCP listening on http://%s:%d (public %s%s)",
        config.host, port, config.public_url, MCP_PATH,
    )
    return McpHandle(server=server, task=task, purge_task=purge_task)
