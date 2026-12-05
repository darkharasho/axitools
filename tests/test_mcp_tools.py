import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from mcp.server.mcpserver import MCPServer

from axitools.api import discord_actions
from axitools.api.discord_actions import ACTIONS, audit_reason, audit_source
from axitools.mcp import tools
from axitools.storage import StorageManager

pytestmark = pytest.mark.asyncio

USER = 4242
MANAGED = 123
OTHER = 456

READ = {
    "list_servers", "builds_list", "comp_config_get", "comp_presets_list",
    "comp_schedules_list", "config_get", "audit_discord", "audit_gw2", "rss_list",
    "streams_list", "alliance_get", "guild_roles_get", "members_linked",
    "key_holders", "discord_snapshot", "discord_messages", "discord_actions_list",
    "panels_list", "panels_get",
}
DESTRUCTIVE = {
    "builds_delete", "comp_presets_delete", "comp_schedules_delete", "rss_delete",
    "streams_delete", "guild_roles_delete", "discord_action_destructive",
    "panels_delete",
}
WRITE = {
    "builds_create", "builds_update", "comp_config_update", "comp_presets_upsert",
    "comp_schedules_upsert", "config_update", "rss_upsert", "streams_upsert",
    "alliance_set", "guild_roles_set", "guild_roles_allowlist_set", "discord_action",
    "panels_upsert", "panels_import", "panels_repost", "schedule_set",
    "schedule_run_add", "schedule_run_update", "schedule_run_remove",
}
CH = 777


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
    message = MagicMock()
    message.id = 888
    channel = MagicMock()
    channel.id = CH
    channel.send = AsyncMock(return_value=message)
    channel.permissions_for.return_value = discord.Permissions(
        send_messages=True, embed_links=True, attach_files=True)
    guild.get_channel_or_thread.side_effect = lambda cid: channel if cid == CH else None
    return guild


class FakeBot:
    def __init__(self, root) -> None:
        self.storage = StorageManager(root)
        self.guilds = [
            make_guild(MANAGED, "Vigil Keep", True),
            make_guild(OTHER, "Not Mine", False),
        ]

    def get_guild(self, guild_id: int):
        return next((g for g in self.guilds if g.id == guild_id), None)


@pytest.fixture
def mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "current_user_id", lambda: USER)
    server = MCPServer("AxiTools")
    tools.register_tools(server, FakeBot(tmp_path))
    return server


def payload(result):
    assert not result.is_error
    return result.structured_content["result"]


async def test_every_rest_route_has_a_tool(mcp):
    names = {t.name for t in await mcp.list_tools()}
    assert names == READ | DESTRUCTIVE | WRITE


async def test_annotations(mcp):
    for t in await mcp.list_tools():
        ann = t.annotations
        if t.name in READ:
            assert ann.read_only_hint is True, t.name
        elif t.name in DESTRUCTIVE:
            assert ann.destructive_hint is True, t.name
        else:
            assert not ann.read_only_hint and not ann.destructive_hint, t.name


async def test_list_servers_only_manageable(mcp):
    result = payload(await mcp.call_tool("list_servers", {}))
    assert result == [{"id": str(MANAGED), "name": "Vigil Keep", "icon": None}]


async def test_builds_create_then_list(mcp):
    created = payload(
        await mcp.call_tool(
            "builds_create",
            {
                "guild_id": str(MANAGED),
                "build": {"name": "Power Reaper", "profession": "Necromancer", "chat_code": "[&abc]"},
            },
        )
    )
    assert created["name"] == "Power Reaper"
    listed = payload(await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)}))
    assert [b["build_id"] for b in listed] == [created["build_id"]]
    deleted = payload(
        await mcp.call_tool(
            "builds_delete", {"guild_id": str(MANAGED), "build_id": created["build_id"]}
        )
    )
    assert deleted == {"ok": True}


async def test_validation_error_passes_through(mcp):
    res = payload(await mcp.call_tool("builds_create", {"guild_id": str(MANAGED), "build": {}}))
    assert res["status"] == 400 and "error" in res


@pytest.mark.parametrize("guild_id", [str(OTHER), "999", "abc"])
@pytest.mark.parametrize(
    "name,args",
    [("builds_list", {}), ("discord_action", {"action": "role_assign", "params": {}})],
)
async def test_refusals_are_unavailable(mcp, guild_id, name, args):
    result = await mcp.call_tool(name, {"guild_id": guild_id, **args})
    assert payload(result) == "Unavailable."


async def test_access_check_failure_is_unavailable(mcp, monkeypatch):
    monkeypatch.setattr(tools, "require_manager", AsyncMock(side_effect=RuntimeError("boom secret")))
    result = await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)})
    assert payload(result) == "Unavailable."


async def test_handler_crash_is_generic(mcp, monkeypatch, caplog):
    async def boom(request):
        raise RuntimeError("traceback secret")

    monkeypatch.setattr(tools.rest, "_handle_builds_list", boom)
    with caplog.at_level(logging.INFO):
        res = payload(await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)}))
    assert res == {"error": "Internal error", "status": 500}
    assert "traceback secret" not in caplog.text
    assert "RuntimeError" in caplog.text


async def test_http_exception_converted(mcp, monkeypatch):
    from aiohttp import web

    async def teapot(request):
        raise web.HTTPForbidden(reason="nope")

    monkeypatch.setattr(tools.rest, "_handle_builds_list", teapot)
    res = payload(await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)}))
    assert res["status"] == 403 and res["error"]


def _pick(destructive: bool) -> str:
    return next(n for n, s in ACTIONS.items() if bool(s["destructive"]) is destructive)


async def test_destructive_split(mcp, monkeypatch):
    plain, bad = _pick(False), _pick(True)
    mocks = {}
    for name in (plain, bad):
        mocks[name] = AsyncMock(return_value={})
        monkeypatch.setitem(ACTIONS[name], "executor", mocks[name])
    r1 = payload(await mcp.call_tool("discord_action", {"guild_id": str(MANAGED), "action": bad}))
    assert r1 == {"error": f"use discord_action_destructive for {bad}"}
    r2 = payload(
        await mcp.call_tool("discord_action_destructive", {"guild_id": str(MANAGED), "action": plain})
    )
    assert r2 == {"error": f"use discord_action for {plain}"}
    # the redirect happens before any access check, even for a non-managed server
    r3 = payload(await mcp.call_tool("discord_action", {"guild_id": "abc", "action": bad}))
    assert r3["error"].startswith("use discord_action_destructive")
    for m in mocks.values():
        m.assert_not_awaited()


async def test_audit_source_set_during_action(mcp, monkeypatch):
    plain = _pick(False)
    seen = []

    async def executor(bot, guild, params):
        seen.append(audit_reason(None, "x"))
        return {"done": True}

    monkeypatch.setitem(ACTIONS[plain], "executor", executor)
    monkeypatch.setattr(discord_actions, "validate_params", lambda a, s, p: {})
    res = payload(await mcp.call_tool("discord_action", {"guild_id": str(MANAGED), "action": plain}))
    assert res == {"ok": True, "result": {"done": True}}
    assert seen == [f"x (via AxiTools MCP for alice {USER})"]
    assert audit_source.get() is None


async def test_call_logged_without_content(mcp, caplog):
    secret = "needle-body-text"
    with caplog.at_level(logging.INFO, logger="axitools.mcp.tools"):
        await mcp.call_tool(
            "builds_create",
            {"guild_id": str(MANAGED), "build": {"name": secret, "profession": "Guardian", "chat_code": "[&x]"}},
        )
    lines = [r.getMessage() for r in caplog.records if r.name == "axitools.mcp.tools"]
    assert len(lines) == 1
    assert "builds_create" in lines[0] and str(USER) in lines[0] and str(MANAGED) in lines[0]
    assert secret not in caplog.text


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "axitools.mcp.tools"]


async def test_denied_call_logs_user_and_guild(mcp, caplog):
    with caplog.at_level(logging.INFO, logger="axitools.mcp.tools"):
        await mcp.call_tool("builds_list", {"guild_id": str(OTHER)})
    (line,) = _lines(caplog)
    assert f"tool=builds_list user={USER} guild={OTHER} status=denied" in line


async def test_user_lookup_failure_logs_dash(mcp, monkeypatch, caplog):
    def fail():
        raise PermissionError("no token")

    monkeypatch.setattr(tools, "current_user_id", fail)
    with caplog.at_level(logging.INFO, logger="axitools.mcp.tools"):
        res = payload(await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)}))
    assert res == "Unavailable."
    (line,) = _lines(caplog)
    assert "user=- " in line and "status=denied" in line


@pytest.mark.parametrize("name,guild", [("list_servers", "-"), ("discord_actions_list", "-")])
async def test_guildless_tools_log_one_line(mcp, caplog, name, guild):
    with caplog.at_level(logging.INFO, logger="axitools.mcp.tools"):
        await mcp.call_tool(name, {})
    (line,) = _lines(caplog)
    assert line == f"mcp tool={name} user={USER} guild={guild} status=ok"


async def test_redirect_logs_one_line(mcp, caplog):
    bad = _pick(True)
    with caplog.at_level(logging.INFO, logger="axitools.mcp.tools"):
        await mcp.call_tool("discord_action", {"guild_id": str(MANAGED), "action": bad})
    (line,) = _lines(caplog)
    assert line == f"mcp tool=discord_action user={USER} guild={MANAGED} status=redirect"


async def test_guild_id_is_sanitised_in_logs(mcp, caplog):
    with caplog.at_level(logging.INFO):
        await mcp.call_tool("builds_list", {"guild_id": "1\nmcp tool=forged user=1 guild=2 status=ok"})
        await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)})
    assert "forged" not in caplog.text
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mcp tool=")]
    assert all("\n" not in line for line in lines)
    assert f"guild=invalid" in lines[0]
    assert f"guild={MANAGED}" in lines[1]


async def test_rate_limited_per_user(mcp, caplog):
    with caplog.at_level(logging.INFO):
        results = [await mcp.call_tool("builds_list", {"guild_id": str(MANAGED)}) for _ in range(31)]
    assert payload(results[29]) == []
    assert payload(results[30]) == {"error": "rate_limited", "status": 429}
    assert "status=rate_limited" in caplog.text
    # List-typed tools degrade to the same error shape.
    limited = await mcp.call_tool("list_servers", {})
    assert payload(limited) == {"error": "rate_limited", "status": 429}


async def test_unknown_user_not_counted(tmp_path, monkeypatch):
    def nobody():
        raise PermissionError("not signed in")

    monkeypatch.setattr(tools, "current_user_id", nobody)
    server = MCPServer("AxiTools")
    tools.register_tools(server, FakeBot(tmp_path))
    for _ in range(40):
        assert payload(await server.call_tool("builds_list", {"guild_id": str(MANAGED)})) == "Unavailable."
    monkeypatch.setattr(tools, "current_user_id", lambda: USER)
    assert payload(await server.call_tool("builds_list", {"guild_id": str(MANAGED)})) == []


async def test_panels_upsert_records_actor(mcp):
    result = payload(await mcp.call_tool(
        "panels_upsert",
        {"guild_id": str(MANAGED), "name": "rules",
         "panel": {"channel_id": str(CH), "content": "hi"}}))
    assert result["updated_by"] == str(USER)


async def test_panels_actor_is_reset_after_call(mcp):
    from axitools.panels.service import actor_id

    await mcp.call_tool("panels_list", {"guild_id": str(MANAGED)})
    assert actor_id.get() == 0


async def test_panels_tool_denied_on_unmanaged_guild(mcp):
    result = await mcp.call_tool("panels_list", {"guild_id": str(OTHER)})
    assert payload(result) == "Unavailable."


async def test_panels_delete_keep_message_and_get(mcp):
    args = {"guild_id": str(MANAGED), "name": "rules"}
    await mcp.call_tool("panels_upsert", {**args, "panel": {"channel_id": str(CH), "content": "hi"}})
    assert payload(await mcp.call_tool("panels_get", args))["name"] == "rules"
    await mcp.call_tool("panels_delete", {**args, "keep_message": True})
    assert payload(await mcp.call_tool("panels_get", args))["status"] == 404
