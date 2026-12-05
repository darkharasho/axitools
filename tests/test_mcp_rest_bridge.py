import pytest

from axitools.api import server
from axitools.mcp.rest_bridge import call_route
from axitools.storage import StorageManager

pytestmark = pytest.mark.asyncio


class FakeGuild:
    def __init__(self, guild_id: int, name: str) -> None:
        self.id = guild_id
        self.name = name


class FakeBot:
    def __init__(self, root) -> None:
        self.storage = StorageManager(root)
        self.guilds = [FakeGuild(123, "Vigil Keep")]

    def get_guild(self, guild_id: int):
        return next((g for g in self.guilds if g.id == guild_id), None)


@pytest.fixture
def bot(tmp_path):
    return FakeBot(tmp_path)


async def test_builds_roundtrip(bot):
    status, created = await call_route(
        bot,
        server._handle_builds_create,
        guild_id=123,
        body={"name": "Power Reaper", "profession": "Necromancer", "chat_code": "[&abc]"},
    )
    assert status == 201
    build_id = created["build_id"]

    status, items = await call_route(bot, server._handle_builds_list, guild_id=123)
    assert status == 200
    assert len(items) == 1

    status, updated = await call_route(
        bot,
        server._handle_builds_update,
        guild_id=123,
        path={"build_id": build_id},
        body={"name": "Renamed"},
    )
    assert status == 200
    assert updated["name"] == "Renamed"

    status, body = await call_route(
        bot, server._handle_builds_delete, guild_id=123, path={"build_id": build_id}
    )
    assert (status, body) == (204, None)


async def test_missing_body_is_400(bot):
    result = await call_route(bot, server._handle_builds_create, guild_id=123, body=None)
    assert result == (400, {"error": "invalid JSON body"})


async def test_query_passthrough(bot, monkeypatch):
    seen = {}

    class Store:
        def query_discord_events_filtered(self, **kwargs):
            seen.update(kwargs)
            return []

    monkeypatch.setattr(bot.storage, "get_audit_store", lambda gid: Store())
    status, body = await call_route(
        bot,
        server._handle_audit_discord,
        guild_id=123,
        query={"limit": 5, "actor": None},
    )
    assert status == 200
    assert body == []
    assert seen["limit"] == 5  # handler parsed the stringified "5"
    assert seen["actor"] is None


async def test_non_json_error_body_does_not_raise(bot):
    from aiohttp import web

    async def handler(request):
        return web.Response(status=500, text="boom")

    assert await call_route(bot, handler, guild_id=123) == (500, {"error": "boom"})
