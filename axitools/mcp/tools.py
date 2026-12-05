"""MCP tools over the AxiTools REST handlers.

Every server-scoped tool goes through ``_scoped``: a live Manage Server check,
audit attribution for the duration of the call, the in-process REST handler,
and a single content-free log line.
"""
from __future__ import annotations

import functools
import logging
from typing import Any

from aiohttp import web
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from axitools.api import server as rest
from axitools.api.bridge_worker import RateLimiter
from axitools.api.discord_actions import ACTIONS, audit_source, registry_listing
from axitools.mcp.access import UNAVAILABLE, manageable_guilds, require_manager
from axitools.mcp.rest_bridge import call_route
from axitools.panels.service import actor_id

log = logging.getLogger(__name__)

Result = dict | list | str
R, W, D = "read", "write", "destructive"

# name -> (REST handler attribute, hint). The table is the source of truth for
# the tool set; the function bodies below only shape each tool's arguments.
TOOL_TABLE: dict[str, tuple[str | None, str]] = {
    "list_servers": (None, R),
    "builds_list": ("_handle_builds_list", R),
    "builds_create": ("_handle_builds_create", W),
    "builds_update": ("_handle_builds_update", W),
    "builds_delete": ("_handle_builds_delete", D),
    "comp_config_get": ("_handle_comp_config_get", R),
    "comp_config_update": ("_handle_comp_config_patch", W),
    "comp_presets_list": ("_handle_comp_presets_list", R),
    "comp_presets_upsert": ("_handle_comp_presets_upsert", W),
    "comp_presets_delete": ("_handle_comp_presets_delete", D),
    "comp_schedules_list": ("_handle_comp_schedules_list", R),
    "comp_schedules_upsert": ("_handle_comp_schedules_upsert", W),
    "comp_schedules_delete": ("_handle_comp_schedules_delete", D),
    "config_get": ("_handle_config_get", R),
    "config_update": ("_handle_config_patch", W),
    "audit_discord": ("_handle_audit_discord", R),
    "audit_gw2": ("_handle_audit_gw2", R),
    "rss_list": ("_handle_rss_list", R),
    "rss_upsert": ("_handle_rss_upsert", W),
    "rss_delete": ("_handle_rss_delete", D),
    "streams_list": ("_handle_streams_list", R),
    "streams_upsert": ("_handle_streams_upsert", W),
    "streams_delete": ("_handle_streams_delete", D),
    "alliance_get": ("_handle_alliance_get", R),
    "alliance_set": ("_handle_alliance_put", W),
    "guild_roles_get": ("_handle_guild_roles_get", R),
    "guild_roles_set": ("_handle_guild_roles_put", W),
    "guild_roles_delete": ("_handle_guild_roles_delete", D),
    "guild_roles_allowlist_set": ("_handle_guild_roles_allowlist_put", W),
    "members_linked": ("_handle_members_linked", R),
    "key_holders": ("_handle_key_holders", R),
    "discord_snapshot": ("_handle_discord_snapshot", R),
    "discord_messages": ("_handle_discord_messages", R),
    "discord_actions_list": (None, R),
    "discord_action": ("_handle_discord_actions_post", W),
    "discord_action_destructive": ("_handle_discord_actions_post", D),
    "panels_list": ("_handle_panels_list", R),
    "panels_get": ("_handle_panels_get", R),
    "panels_upsert": ("_handle_panels_put", W),
    "panels_import": ("_handle_panels_import", W),
    "panels_repost": ("_handle_panels_repost", W),
    "panels_delete": ("_handle_panels_delete", D),
    "schedule_set": ("_handle_panels_schedule_put", W),
    "schedule_run_add": ("_handle_panels_runs_post", W),
    "schedule_run_update": ("_handle_panels_runs_patch", W),
    "schedule_run_remove": ("_handle_panels_runs_delete", W),
}


def _annotations(hint: str) -> ToolAnnotations:
    if hint == R:
        return ToolAnnotations(readOnlyHint=True)
    if hint == D:
        return ToolAnnotations(destructiveHint=True)
    return ToolAnnotations()


def current_user_id() -> int:
    token = get_access_token()
    if token is None:
        raise PermissionError("not signed in")
    return int(token.subject)


def _error_from_http(exc: web.HTTPException) -> dict:
    return {"error": exc.text or exc.reason, "status": exc.status}


def _shape(status: int, body: Any) -> Result:
    if 200 <= status < 300:
        return {"ok": True} if body is None else body
    if isinstance(body, dict) and "error" in body:
        return {**body, "status": status}
    return {"error": body if body is not None else "request failed", "status": status}


def _safe(value: Any) -> Any:
    """Make a caller-supplied value safe for a single log line."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 24:
        return value
    if value == "-":
        return value
    return "invalid"


def _log_call(tool: str, user: Any, guild: Any, status: Any) -> None:
    log.info(
        "mcp tool=%s user=%s guild=%s status=%s", tool, _safe(user), _safe(guild), status
    )


def _user_or_dash() -> Any:
    try:
        return current_user_id()
    except Exception:
        return "-"


async def _scoped(
    bot,
    tool: str,
    guild_id: str,
    handler_name: str,
    *,
    path: dict | None = None,
    query: dict | None = None,
    body: dict | None = None,
) -> Result:
    user_id: Any = _user_or_dash()
    try:
        if user_id == "-":
            raise PermissionError("no user")
        guild, member = await require_manager(bot, user_id, guild_id)
    except Exception as exc:  # AccessDenied, or Discord/aiohttp failures
        _log_call(tool, user_id, guild_id, f"denied ({type(exc).__name__})")
        return UNAVAILABLE
    token = audit_source.set(f"AxiTools MCP for {member.name} {member.id}")
    actor_token = actor_id.set(int(user_id))
    status: Any = "error"
    try:
        try:
            status, parsed = await call_route(
                bot,
                getattr(rest, handler_name),
                guild_id=guild.id,
                path=path,
                query=query,
                body=body,
            )
            return _shape(status, parsed)
        except web.HTTPException as exc:
            status = exc.status
            return _error_from_http(exc)
        except Exception as exc:
            status = f"error ({type(exc).__name__})"
            return {"error": "Internal error", "status": 500}
    finally:
        actor_id.reset(actor_token)
        audit_source.reset(token)
        _log_call(tool, user_id, guild_id, status)


# Per signed-in user: 60 calls a minute, burst of 30.
RATE_LIMITED = {"error": "rate_limited", "status": 429}


def register_tools(mcp: MCPServer, bot) -> None:
    registered: set[str] = set()
    limiter = RateLimiter(rate_per_minute=60, burst=30)

    def tool(name: str, description: str):
        handler_name, hint = TOOL_TABLE[name]
        registered.add(name)
        register = mcp.tool(
            name=name,
            description=f"{description} Ids are strings.",
            annotations=_annotations(hint),
        )

        def decorate(fn):
            @functools.wraps(fn)
            async def limited(*args, **kwargs):
                user_id = _user_or_dash()
                # Not counted until the user is known; unauthenticated calls
                # are refused further down.
                if user_id != "-" and limiter.check(str(user_id)) is not None:
                    _log_call(name, user_id, "-", "rate_limited")
                    return RATE_LIMITED
                return await fn(*args, **kwargs)

            return register(limited)

        return decorate

    def run(name: str, guild_id: str, **kw):
        return _scoped(bot, name, guild_id, TOOL_TABLE[name][0], **kw)

    @tool("list_servers", "List the Discord servers you can manage with AxiTools. Call this first to get server ids.")
    async def list_servers() -> list[dict] | dict:
        user_id = _user_or_dash()
        try:
            if user_id == "-":
                raise PermissionError("no user")
            result = await manageable_guilds(bot, user_id)
        except Exception as exc:
            _log_call("list_servers", user_id, "-", f"error ({type(exc).__name__})")
            return []
        _log_call("list_servers", user_id, "-", "ok")
        return result

    @tool("builds_list", "List a server's saved builds.")
    async def builds_list(guild_id: str) -> Result:
        return await run("builds_list", guild_id)

    @tool("builds_create", "Create a build. `build` has name, profession, chat_code and optional fields.")
    async def builds_create(guild_id: str, build: dict) -> Result:
        return await run("builds_create", guild_id, body=build)

    @tool("builds_update", "Update a build by build_id with the fields in `changes`.")
    async def builds_update(guild_id: str, build_id: str, changes: dict) -> Result:
        return await run("builds_update", guild_id, path={"build_id": build_id}, body=changes)

    @tool("builds_delete", "Delete a build by build_id.")
    async def builds_delete(guild_id: str, build_id: str) -> Result:
        return await run("builds_delete", guild_id, path={"build_id": build_id})

    @tool("comp_config_get", "Get a server's composition configuration.")
    async def comp_config_get(guild_id: str) -> Result:
        return await run("comp_config_get", guild_id)

    @tool("comp_config_update", "Update a server's composition configuration with the fields in `changes`.")
    async def comp_config_update(guild_id: str, changes: dict) -> Result:
        return await run("comp_config_update", guild_id, body=changes)

    @tool("comp_presets_list", "List a server's composition presets.")
    async def comp_presets_list(guild_id: str) -> Result:
        return await run("comp_presets_list", guild_id)

    @tool("comp_presets_upsert", "Create or replace the composition preset called `name`.")
    async def comp_presets_upsert(guild_id: str, name: str, preset: dict) -> Result:
        return await run("comp_presets_upsert", guild_id, path={"name": name}, body=preset)

    @tool("comp_presets_delete", "Delete the composition preset called `name`.")
    async def comp_presets_delete(guild_id: str, name: str) -> Result:
        return await run("comp_presets_delete", guild_id, path={"name": name})

    @tool("comp_schedules_list", "List a server's composition schedules.")
    async def comp_schedules_list(guild_id: str) -> Result:
        return await run("comp_schedules_list", guild_id)

    @tool("comp_schedules_upsert", "Create or replace a composition schedule by schedule_id.")
    async def comp_schedules_upsert(guild_id: str, schedule_id: str, schedule: dict) -> Result:
        return await run(
            "comp_schedules_upsert", guild_id, path={"schedule_id": schedule_id}, body=schedule
        )

    @tool("comp_schedules_delete", "Delete a composition schedule by schedule_id.")
    async def comp_schedules_delete(guild_id: str, schedule_id: str) -> Result:
        return await run("comp_schedules_delete", guild_id, path={"schedule_id": schedule_id})

    @tool("config_get", "Get a server's AxiTools configuration.")
    async def config_get(guild_id: str) -> Result:
        return await run("config_get", guild_id)

    @tool("config_update", "Update a server's AxiTools configuration with the fields in `changes`.")
    async def config_update(guild_id: str, changes: dict) -> Result:
        return await run("config_update", guild_id, body=changes)

    @tool("audit_discord", "Read a server's Discord audit events, optionally filtered.")
    async def audit_discord(
        guild_id: str,
        limit: int | None = None,
        event_type: str | None = None,
        actor: str | None = None,
        target: str | None = None,
        since_id: str | None = None,
    ) -> Result:
        return await run(
            "audit_discord",
            guild_id,
            query={
                "limit": limit,
                "event_type": event_type,
                "actor": actor,
                "target": target,
                "since_id": since_id,
            },
        )

    @tool("audit_gw2", "Read a server's Guild Wars 2 audit log, optionally filtered.")
    async def audit_gw2(
        guild_id: str,
        limit: int | None = None,
        event_type: str | None = None,
        user: str | None = None,
        since_log_id: str | None = None,
    ) -> Result:
        return await run(
            "audit_gw2",
            guild_id,
            query={
                "limit": limit,
                "event_type": event_type,
                "user": user,
                "since_log_id": since_log_id,
            },
        )

    @tool("rss_list", "List a server's RSS feeds.")
    async def rss_list(guild_id: str) -> Result:
        return await run("rss_list", guild_id)

    @tool("rss_upsert", "Create or replace the RSS feed called `name`.")
    async def rss_upsert(guild_id: str, name: str, feed: dict) -> Result:
        return await run("rss_upsert", guild_id, path={"name": name}, body=feed)

    @tool("rss_delete", "Delete the RSS feed called `name`.")
    async def rss_delete(guild_id: str, name: str) -> Result:
        return await run("rss_delete", guild_id, path={"name": name})

    @tool("streams_list", "List a server's stream alerts.")
    async def streams_list(guild_id: str) -> Result:
        return await run("streams_list", guild_id)

    @tool("streams_upsert", "Create or replace the stream alert called `name`.")
    async def streams_upsert(guild_id: str, name: str, stream: dict) -> Result:
        return await run("streams_upsert", guild_id, path={"name": name}, body=stream)

    @tool("streams_delete", "Delete the stream alert called `name`.")
    async def streams_delete(guild_id: str, name: str) -> Result:
        return await run("streams_delete", guild_id, path={"name": name})

    @tool("alliance_get", "Get a server's alliance settings.")
    async def alliance_get(guild_id: str) -> Result:
        return await run("alliance_get", guild_id)

    @tool("alliance_set", "Replace a server's alliance settings with `alliance`.")
    async def alliance_set(guild_id: str, alliance: dict) -> Result:
        return await run("alliance_set", guild_id, body=alliance)

    @tool("guild_roles_get", "List a server's Guild Wars 2 guild to Discord role mappings.")
    async def guild_roles_get(guild_id: str) -> Result:
        return await run("guild_roles_get", guild_id)

    @tool("guild_roles_set", "Set the role mapping for a Guild Wars 2 guild (gw2_guild_id).")
    async def guild_roles_set(guild_id: str, gw2_guild_id: str, mapping: dict) -> Result:
        return await run(
            "guild_roles_set", guild_id, path={"gw2_guild_id": gw2_guild_id}, body=mapping
        )

    @tool("guild_roles_delete", "Delete the role mapping for a Guild Wars 2 guild (gw2_guild_id).")
    async def guild_roles_delete(guild_id: str, gw2_guild_id: str) -> Result:
        return await run("guild_roles_delete", guild_id, path={"gw2_guild_id": gw2_guild_id})

    @tool("guild_roles_allowlist_set", "Replace the guild-roles allowlist with `allowlist`.")
    async def guild_roles_allowlist_set(guild_id: str, allowlist: dict) -> Result:
        return await run("guild_roles_allowlist_set", guild_id, body=allowlist)

    @tool("members_linked", "List server members who linked a Guild Wars 2 account.")
    async def members_linked(guild_id: str) -> Result:
        return await run("members_linked", guild_id)

    @tool("key_holders", "Find which linked members hold the given Guild Wars 2 account names.")
    async def key_holders(guild_id: str, account_names: list[str]) -> Result:
        return await run("key_holders", guild_id, body={"account_names": account_names})

    @tool("discord_snapshot", "Snapshot a server's channels and roles, optionally with members.")
    async def discord_snapshot(guild_id: str, include_members: bool = False) -> Result:
        return await run(
            "discord_snapshot", guild_id, query={"include": "members" if include_members else None}
        )

    @tool("discord_messages", "Read recent messages from a channel or thread.")
    async def discord_messages(
        guild_id: str,
        channel_id: str | None = None,
        thread_id: str | None = None,
        limit: int | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> Result:
        return await run(
            "discord_messages",
            guild_id,
            query={
                "channel_id": channel_id,
                "thread_id": thread_id,
                "limit": limit,
                "before": before,
                "after": after,
            },
        )

    @tool("discord_actions_list", "List the Discord actions available to discord_action and discord_action_destructive.")
    async def discord_actions_list() -> list[dict] | dict:
        _log_call("discord_actions_list", _user_or_dash(), "-", "ok")
        return registry_listing()

    async def _action(name: str, guild_id: str, action: str, params: dict, want_destructive: bool):
        spec = ACTIONS.get(action)
        if spec is not None and bool(spec["destructive"]) != want_destructive:
            other = "discord_action" if want_destructive else "discord_action_destructive"
            _log_call(name, _user_or_dash(), guild_id, "redirect")
            return {"error": f"use {other} for {action}"}
        return await run(name, guild_id, body={"action": action, "params": params})

    @tool("discord_action", "Run a non-destructive Discord action, such as creating a channel or assigning a role.")
    async def discord_action(guild_id: str, action: str, params: dict | None = None) -> Result:
        return await _action("discord_action", guild_id, action, params or {}, False)

    @tool("discord_action_destructive", "Run a destructive Discord action, such as deleting, kicking or banning.")
    async def discord_action_destructive(guild_id: str, action: str, params: dict | None = None) -> Result:
        return await _action("discord_action_destructive", guild_id, action, params or {}, True)

    call = run  # `schedule_run_add` has an argument named `run`.
    _LIMITS = " Errors say which Discord limit was hit (text, embed, field or total size)."
    _SCHEDULE = (
        " Times are wall-clock \"HH:MM\" in the schedule's timezone, never Unix timestamps."
        " Days are mon, tue, wed, thu, fri, sat, sun."
        " A run has either `guild` (a tag from the schedule's guilds) or `text`."
    )

    @tool("panels_list", "List a server's panels: bot-posted messages you can edit later.")
    async def panels_list(guild_id: str) -> Result:
        return await run("panels_list", guild_id)

    @tool("panels_get", "Get the panel called `name`, including its channel, message and jump_url.")
    async def panels_get(guild_id: str, name: str) -> Result:
        return await run("panels_get", guild_id, path={"name": name})

    @tool(
        "panels_upsert",
        "Create or replace the panel called `name` (lowercase letters, digits, dashes) and post or edit"
        " its Discord message. `panel` has channel_id, content and embeds."
        " Each embed may use title, url, description, color, author, thumbnail, image, fields and footer."
        " Image URLs are downloaded, copied and hosted by AxiTools." + _LIMITS,
    )
    async def panels_upsert(guild_id: str, name: str, panel: dict) -> Result:
        return await run("panels_upsert", guild_id, path={"name": name}, body=panel)

    @tool(
        "panels_import",
        "Turn an existing message (`message_link`) into the panel `name` by copying it as a new bot message."
        " The original message is not deleted. `channel_id` is where to post the copy"
        " (default: the original's channel)." + _LIMITS,
    )
    async def panels_import(
        guild_id: str, name: str, message_link: str, channel_id: str | None = None
    ) -> Result:
        body: dict = {"message_link": message_link}
        if channel_id is not None:
            body["target_channel_id"] = channel_id
        return await run("panels_import", guild_id, path={"name": name}, body=body)

    @tool("panels_repost", "Delete and post the panel `name` again, so it is the newest message in its channel.")
    async def panels_repost(guild_id: str, name: str) -> Result:
        return await run("panels_repost", guild_id, path={"name": name})

    @tool("panels_delete", "Delete the panel `name` and its Discord message; with keep_message the message stays.")
    async def panels_delete(guild_id: str, name: str, keep_message: bool = False) -> Result:
        return await run(
            "panels_delete", guild_id, path={"name": name},
            query={"keep_message": "1" if keep_message else None},
        )

    @tool("schedule_set", "Create or update the schedule panel `name`. Fails if `name` is an existing custom panel; creating one needs channel_id, title and timezone." + _SCHEDULE)
    async def schedule_set(guild_id: str, name: str, schedule: dict) -> Result:
        return await run("schedule_set", guild_id, path={"name": name}, body=schedule)

    @tool("schedule_run_add", "Add a run to the schedule of the panel `name`." + _SCHEDULE)
    async def schedule_run_add(guild_id: str, name: str, run: dict) -> Result:
        return await call("schedule_run_add", guild_id, path={"name": name}, body=run)

    @tool("schedule_run_update", "Change the run `run_id` of the panel `name` with the fields in `changes`." + _SCHEDULE)
    async def schedule_run_update(guild_id: str, name: str, run_id: str, changes: dict) -> Result:
        return await call(
            "schedule_run_update", guild_id, path={"name": name, "run_id": run_id}, body=changes
        )

    @tool("schedule_run_remove", "Remove the run `run_id` from the schedule of the panel `name`.")
    async def schedule_run_remove(guild_id: str, name: str, run_id: str) -> Result:
        return await run("schedule_run_remove", guild_id, path={"name": name, "run_id": run_id})

    missing = set(TOOL_TABLE) - registered
    if missing:
        raise RuntimeError(f"tools not registered: {sorted(missing)}")
