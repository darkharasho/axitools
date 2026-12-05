"""Run the aiohttp REST handlers in-process, without an HTTP round trip.

The handlers only touch ``request.app["bot"]``, ``request.match_info``,
``request.query`` and ``await request.json()``, so a small duck-typed request is
enough to reuse their validation and logic from MCP tools.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from multidict import MultiDict


class InternalRequest:
    """Duck-types the parts of ``aiohttp.web.Request`` the REST handlers use."""

    def __init__(
        self,
        bot: Any,
        *,
        match_info: dict[str, str],
        query: MultiDict[str],
        body: dict | None,
    ) -> None:
        self.app = {"bot": bot}
        self.match_info = match_info
        self.query = query
        self._body = body
        self._extra: dict[str, Any] = {}

    async def json(self) -> Any:
        if self._body is None:
            raise json.JSONDecodeError("no body", "", 0)
        return self._body

    def get(self, key: str, default: Any = None) -> Any:
        return self._extra.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._extra[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._extra[key] = value


async def call_route(
    bot: Any,
    handler: Callable[[Any], Awaitable[Any]],
    *,
    guild_id: int,
    path: dict[str, str] | None = None,
    query: dict | None = None,
    body: dict | None = None,
) -> tuple[int, Any]:
    """Await ``handler`` and return ``(status, parsed_json_or_None)``."""
    match_info = {str(k): str(v) for k, v in (path or {}).items()}
    match_info["guild_id"] = str(guild_id)
    q: MultiDict[str] = MultiDict(
        (str(k), str(v)) for k, v in (query or {}).items() if v is not None
    )
    request = InternalRequest(bot, match_info=match_info, query=q, body=body)
    response = await handler(request)

    raw = getattr(response, "body", None)
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = ""
    if response.status == 204 or not text.strip():
        return response.status, None
    try:
        return response.status, json.loads(text)
    except json.JSONDecodeError:
        if response.status >= 400:
            return response.status, {"error": text}
        raise
