"""The panel service: every front end (REST, MCP, slash commands) goes through here."""
from __future__ import annotations

import asyncio
import copy
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Callable

import discord

from .assets import AssetStore, fetch_image
from .model import PanelError, image_refs, normalise_custom, validate_name
from .render import render_panel, to_discord
from .schedule import run_offsets, validate_header, validate_run

# Who is acting. Callers set this; REST leaves the default (API_ACTOR_ID).
actor_id: ContextVar[int] = ContextVar("panel_actor_id", default=0)

_CUSTOM_BODY_KEYS = {"channel_id", "content", "embeds", "last_updated_footer"}
_PERMISSIONS = (("send_messages", "Send Messages"),
                ("embed_links", "Embed Links"),
                ("attach_files", "Attach Files"))


def get_service(bot) -> "PanelService":
    svc = getattr(bot, "panel_service", None)
    if not isinstance(svc, PanelService):
        svc = PanelService(bot)
        bot.panel_service = svc
    return svc


_LINK_RE = re.compile(
    r"^https?://(?:(?:ptb|canary)\.)?(?:discord|discordapp)\.com/channels/(\d+)/(\d+)/(\d+)/?(?:[?#].*)?$",
    re.I)


def parse_message_link(link: str) -> tuple[int, int, int]:
    """Return (guild_id, channel_id, message_id) from a Discord message link."""
    m = _LINK_RE.match(link.strip()) if isinstance(link, str) else None
    if not m:
        raise PanelError("that is not a Discord message link "
                         "(expected https://discord.com/channels/<server>/<channel>/<message>)")
    guild_id, channel_id, message_id = (int(g) for g in m.groups())
    return guild_id, channel_id, message_id


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _embed_for_import(data: dict) -> dict:
    """Reduce a Discord embed dict to what normalise_embed accepts.

    Discord adds proxy urls, sizes, timestamp and similar bookkeeping; those are dropped.
    """
    out = {k: data[k] for k in ("title", "description", "url", "color", "fields") if k in data}
    for key in ("thumbnail", "image"):
        if (data.get(key) or {}).get("url"):
            out[key] = {"url": data[key]["url"]}
    author = data.get("author")
    if author:
        a = {k: author[k] for k in ("name", "url", "icon_url") if author.get(k)}
        out["author"] = a
    footer = data.get("footer")
    if footer and footer.get("text"):
        out["footer"] = {"text": footer["text"]}
    return out


def _parse_id(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
        raise PanelError(f"{label} must be a Discord id")
    return int(str(value).strip())


def _jump_url(guild_id: int, panel: dict) -> str | None:
    if panel.get("channel_id") and panel.get("message_id"):
        return f"https://discord.com/channels/{guild_id}/{panel['channel_id']}/{panel['message_id']}"
    return None


def _referenced_assets(panel: dict) -> set[str]:
    refs = []
    for embed in panel.get("embeds") or []:
        refs.extend(image_refs(embed))
    thumb = (panel.get("schedule") or {}).get("thumbnail")
    if isinstance(thumb, dict):
        refs.append(thumb)
    return {r["asset"] for r in refs if "asset" in r}


def _url_refs(panel: dict) -> list[dict]:
    refs = []
    for embed in panel.get("embeds") or []:
        refs.extend(image_refs(embed))
    thumb = (panel.get("schedule") or {}).get("thumbnail")
    if isinstance(thumb, dict):
        refs.append(thumb)
    return refs


class PanelService:
    def __init__(self, bot, *, fetch=fetch_image, clock=lambda: datetime.now(timezone.utc)):
        self.bot = bot
        self._fetch = fetch
        self._clock = clock
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._asset_locks: dict[int, asyncio.Lock] = {}
        self._in_flight: dict[int, dict[object, set[str]]] = {}

    # -- helpers ---------------------------------------------------------

    def _lock(self, guild_id: int, name: str) -> asyncio.Lock:
        return self._locks.setdefault((guild_id, name), asyncio.Lock())

    def _asset_lock(self, guild_id: int) -> asyncio.Lock:
        return self._asset_locks.setdefault(guild_id, asyncio.Lock())

    def _store(self, guild_id: int) -> AssetStore:
        return AssetStore(self.bot.storage.panel_assets_dir(guild_id))

    def _guild(self, guild_id: int):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise PanelError("the bot is not in that server", 404)
        return guild

    def _find(self, guild_id: int, name: str) -> dict | None:
        return next((p for p in self.bot.storage.get_panels(guild_id) if p.get("name") == name), None)

    def _public(self, guild_id: int, panel: dict) -> dict:
        out = copy.deepcopy(panel)
        out["jump_url"] = _jump_url(guild_id, out)
        return out

    async def _gc(self, guild_id: int) -> None:
        async with self._asset_lock(guild_id):
            keep: set[str] = set()
            for names in self._in_flight.get(guild_id, {}).values():
                keep |= names
            for panel in self.bot.storage.get_panels(guild_id):
                keep |= _referenced_assets(panel)
            self._store(guild_id).gc(keep)

    async def _protect(self, guild_id: int, token: object, names: set[str]) -> None:
        async with self._asset_lock(guild_id):
            self._in_flight.setdefault(guild_id, {}).setdefault(token, set()).update(names)

    async def _swap_urls_for_assets(self, guild_id: int, token: object, panel: dict) -> None:
        store = self._store(guild_id)
        seen: dict[str, str] = {}
        for ref in _url_refs(panel):
            if "url" in ref:
                url = ref["url"]
                if url not in seen:
                    data = await self._fetch(url)
                    async with self._asset_lock(guild_id):
                        name = store.save(data)
                        self._in_flight.setdefault(guild_id, {}).setdefault(token, set()).add(name)
                    seen[url] = name
                ref.clear()
                ref["asset"] = seen[url]
        existing = _referenced_assets(panel)
        missing = sorted(n for n in existing if not store.exists(n))
        if missing:
            raise PanelError(f"image asset not found: {', '.join(missing)}")
        await self._protect(guild_id, token, existing)

    def _channel(self, guild, channel_id: int):
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            raise PanelError(f"channel {channel_id} was not found in this server")
        return channel

    def _check_permissions(self, guild, channel) -> None:
        perms = channel.permissions_for(guild.me)
        missing = [label for attr, label in _PERMISSIONS if not getattr(perms, attr)]
        if missing:
            raise PanelError(
                f"the bot needs {', '.join(missing)} in <#{channel.id}>", 403, missing=missing)

    async def _delete_message(self, guild, channel_id, message_id) -> None:
        """Delete a stored message. Already gone counts as success."""
        channel = guild.get_channel_or_thread(int(channel_id))
        if channel is None:
            return
        try:
            message = await channel.fetch_message(int(message_id))
            await message.delete()
        except discord.NotFound:
            return

    # -- reads -----------------------------------------------------------

    async def list(self, guild_id: int) -> list[dict]:
        rows = [{
            "name": p["name"],
            "kind": p.get("kind", "custom"),
            "channel_id": p.get("channel_id"),
            "message_id": p.get("message_id"),
            "jump_url": _jump_url(guild_id, p),
            "updated_at": p.get("updated_at"),
        } for p in self.bot.storage.get_panels(guild_id)]
        return sorted(rows, key=lambda r: r["name"])

    async def get(self, guild_id: int, name: str) -> dict:
        panel = self._find(guild_id, name)
        if panel is None:
            raise PanelError(f"no panel named {name}", 404)
        return self._public(guild_id, panel)

    # -- writes ----------------------------------------------------------

    async def upsert(self, guild_id: int, name: str, body: dict) -> dict:
        name = validate_name(name)
        if not isinstance(body, dict):
            raise PanelError("body must be an object")

        def mutate(old: dict | None) -> dict:
            if old is not None and old.get("kind") == "schedule":
                if set(body) - {"channel_id"}:
                    raise PanelError("this is a schedule panel; use the schedule tools to change it")
                return {**old, "channel_id": str(_parse_id(body["channel_id"], "channel_id"))} \
                    if "channel_id" in body else old
            unknown = sorted(set(body) - _CUSTOM_BODY_KEYS)
            if unknown:
                raise PanelError(f"unknown key {', '.join(repr(k) for k in unknown)}")
            merged = {k: old[k] for k in ("content", "embeds", "last_updated_footer")
                      if old and k in old}
            merged.update({k: v for k, v in body.items() if k != "channel_id"})
            new = {**(old or {}), **normalise_custom(merged), "kind": "custom"}
            if body.get("channel_id") is not None:
                new["channel_id"] = str(_parse_id(body["channel_id"], "channel_id"))
            elif old is None:
                raise PanelError("channel_id is required to create a panel")
            return new

        return await self._commit(guild_id, name, mutate)

    async def import_message(self, guild_id: int, name: str, *, message_link: str | None = None,
                             channel_id: int | None = None, message_id: int | None = None,
                             target_channel_id: int | None = None) -> dict:
        """Copy an existing message into a new panel posted by the bot. The source is left alone."""
        name = validate_name(name)
        if message_link:
            link_guild, channel_id, message_id = parse_message_link(message_link)
            if link_guild != guild_id:
                raise PanelError("that message is in another server")
        elif channel_id is None or message_id is None:
            raise PanelError("give a message_link, or both channel_id and message_id")
        else:
            channel_id = _parse_id(channel_id, "channel_id")
            message_id = _parse_id(message_id, "message_id")
        if target_channel_id is not None:
            target_channel_id = _parse_id(target_channel_id, "target_channel_id")
        if self._find(guild_id, name) is not None:
            raise PanelError(f"a panel named {name} already exists", 409)

        guild = self._guild(guild_id)
        source_channel = guild.get_channel_or_thread(channel_id)
        if source_channel is None:
            raise PanelError(f"channel {channel_id} was not found in this server", 404)
        try:
            source = await source_channel.fetch_message(message_id)
        except discord.NotFound:
            raise PanelError("that message was not found", 404) from None
        except discord.Forbidden:
            raise PanelError("the bot can't read that message", 403) from None
        except discord.HTTPException as exc:
            raise PanelError(f"Discord would not return that message: {exc.text}", 502) from None

        content = source.content or ""
        embeds, other_embeds = [], 0
        for embed in source.embeds or []:
            if embed.type == "rich":
                embeds.append(_embed_for_import(embed.to_dict()))
            else:
                other_embeds += 1
        buttons = sum(len(getattr(row, "children", None) or [None]) for row in source.components or [])
        stickers = len(source.stickers or [])
        attachments = len(source.attachments or [])
        dropped = []
        if buttons:
            dropped.append(f"{buttons} buttons/menus")
        if stickers:
            dropped.append(_plural(stickers, "sticker"))
        if getattr(source, "poll", None):
            dropped.append("poll")
        if other_embeds:
            dropped.append(_plural(other_embeds, "non-rich embed"))
        if attachments:
            dropped.append(_plural(attachments, "attachment"))

        def mutate(old: dict | None) -> dict:
            if old is not None:
                raise PanelError(f"a panel named {name} already exists", 409)
            # A copy should look like the original, so no "last updated" footer is added.
            body = {"content": content, "embeds": embeds, "last_updated_footer": False}
            return {**normalise_custom(body), "kind": "custom"}

        result = await self._commit(guild_id, name, mutate,
                                    create_channel_id=target_channel_id or channel_id)
        result["dropped"] = dropped
        return result

    async def _commit(self, guild_id: int, name: str, mutate: Callable[[dict | None], dict], *,
                      create_channel_id: int | None = None, touch: bool = True,
                      force_send: bool = False,
                      only_if: Callable[[dict | None], bool] | None = None) -> dict | None:
        """Build, render, publish and save one panel. Nothing is saved if Discord rejects it.

        only_if is checked under the lock; when it returns False nothing happens and None is returned.
        """
        token = object()
        try:
            async with self._lock(guild_id, name):
                if only_if is not None and not only_if(self._find(guild_id, name)):
                    return None
                return await self._commit_locked(
                    guild_id, name, mutate, token, create_channel_id, touch, force_send)
        finally:
            self._in_flight.get(guild_id, {}).pop(token, None)

    async def _commit_locked(self, guild_id, name, mutate, token, create_channel_id, touch, force_send):
        old = self._find(guild_id, name)
        new = mutate(copy.deepcopy(old))
        if not isinstance(new, dict):
            raise PanelError("internal error: panel mutation returned nothing")
        new = copy.deepcopy(new)
        new["name"] = name
        if old:
            for key in ("kind", "channel_id", "message_id", "updated_at", "updated_by"):
                if key not in new and key in old:
                    new[key] = old[key]
        if not new.get("channel_id") and create_channel_id is not None:
            new["channel_id"] = create_channel_id
        if not new.get("channel_id"):
            raise PanelError("channel_id is required to create a panel")
        new["channel_id"] = str(new["channel_id"])
        if new.get("message_id") is not None:
            new["message_id"] = str(new["message_id"])

        await self._swap_urls_for_assets(guild_id, token, new)

        now = self._clock()
        if touch or "updated_at" not in new:
            new["updated_at"] = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            new["updated_by"] = str(actor_id.get())
        new["updated_by"] = str(new.get("updated_by", actor_id.get()))
        if new.get("kind") == "schedule":
            new["schedule"]["rendered_offsets"] = run_offsets(new["schedule"], now)

        store = self._store(guild_id)
        content, embeds, files = to_discord(render_panel(new, now), store)

        guild = self._guild(guild_id)
        channel = self._channel(guild, int(new["channel_id"]))
        self._check_permissions(guild, channel)

        warnings: list[str] = []
        edit_gone = False
        same_place = (old is not None and old.get("message_id") and not force_send
                      and str(old.get("channel_id")) == new["channel_id"])
        mentions = discord.AllowedMentions.none()
        try:
            if same_place:
                try:
                    message = await channel.fetch_message(int(old["message_id"]))
                    await message.edit(content=content, embeds=embeds, attachments=files,
                                       allowed_mentions=mentions)
                except discord.NotFound:
                    edit_gone = True
            else:
                message = await channel.send(content=content, embeds=embeds, files=files,
                                             allowed_mentions=mentions)
                new["message_id"] = str(message.id)
        except discord.HTTPException as exc:
            raise PanelError(f"Discord rejected the message: {exc.text}", 502) from None

        if not same_place and old is not None and old.get("message_id"):
            try:
                await self._delete_message(guild, old["channel_id"], old["message_id"])
            except discord.HTTPException as exc:
                warnings.append(f"could not delete the old message: {exc.text}")

        # Re-read and write with no await in between so other panels' commits are not lost.
        panels = [p for p in self.bot.storage.get_panels(guild_id) if p.get("name") != name]
        panels.append(new)
        self.bot.storage.save_panels(guild_id, panels)
        await self._gc(guild_id)

        if edit_gone:
            raise PanelError(
                "the panel's message was deleted in Discord; your change is saved. "
                "Use panels_repost (/panel repost) to post it again", 409,
                saved=True, panel=self._public(guild_id, new))
        result = self._public(guild_id, new)
        result["warnings"] = warnings
        result["created"] = old is None
        return result

    async def delete(self, guild_id: int, name: str, keep_message: bool = False) -> dict:
        name = validate_name(name)
        async with self._lock(guild_id, name):
            panel = self._find(guild_id, name)
            if panel is None:
                raise PanelError(f"no panel named {name}", 404)
            message_deleted = False
            if not keep_message and panel.get("message_id"):
                guild = self._guild(guild_id)
                try:
                    await self._delete_message(guild, panel["channel_id"], panel["message_id"])
                    message_deleted = True
                except discord.HTTPException as exc:
                    raise PanelError(
                        f"could not delete the message: {exc.text}; the panel was kept "
                        "(delete with keep_message to remove it anyway)", 502) from None
            self.bot.storage.save_panels(
                guild_id, [p for p in self.bot.storage.get_panels(guild_id) if p.get("name") != name])
            await self._gc(guild_id)
            return {"deleted": name, "message_deleted": message_deleted}

    async def repost(self, guild_id: int, name: str) -> dict:
        name = validate_name(name)
        if self._find(guild_id, name) is None:
            raise PanelError(f"no panel named {name}", 404)
        return await self._commit(guild_id, name, lambda old: old, touch=False, force_send=True)

    # -- schedule panels ---------------------------------------------------

    def _schedule_commit(self, guild_id: int, name: str, change, **kw):
        """Commit a change to a schedule panel's data; change(schedule) -> new schedule."""
        name = validate_name(name)

        def mutate(old: dict | None) -> dict:
            if old is None:
                raise PanelError(f"no panel named {name}", 404)
            if old.get("kind") != "schedule":
                raise PanelError(f"{name} is a custom panel, not a schedule panel")
            return {**old, "schedule": change(old["schedule"])}

        return self._commit(guild_id, name, mutate, **kw)

    async def schedule_set(self, guild_id: int, name: str, body: dict) -> dict:
        name = validate_name(name)
        if not isinstance(body, dict):
            raise PanelError("body must be an object")
        header = {k: v for k, v in body.items() if k != "channel_id"}

        def mutate(old: dict | None) -> dict:
            if old is not None and old.get("kind") != "schedule":
                raise PanelError(f"{name} is a custom panel, not a schedule panel")
            if old is None:
                missing = [k for k in ("channel_id", "title", "timezone") if not body.get(k)]
                if missing:
                    raise PanelError(f"{', '.join(missing)} required to create a schedule panel")
            new = {**(old or {}), "kind": "schedule",
                   "schedule": validate_header(header, old["schedule"] if old else None)}
            if body.get("channel_id") is not None:
                new["channel_id"] = str(_parse_id(body["channel_id"], "channel_id"))
            return new

        return await self._commit(guild_id, name, mutate)

    async def run_add(self, guild_id: int, name: str, run: dict) -> dict:
        added: dict = {}

        def change(schedule: dict) -> dict:
            added.clear()
            added.update(validate_run(run, schedule))
            return {**schedule, "runs": [*schedule.get("runs", []), dict(added)]}

        result = await self._schedule_commit(guild_id, name, change)
        result["run"] = dict(added)
        return result

    async def run_update(self, guild_id: int, name: str, run_id: str, changes: dict) -> dict:
        def change(schedule: dict) -> dict:
            runs = list(schedule.get("runs", []))
            idx = next((i for i, r in enumerate(runs) if r["id"] == run_id), None)
            if idx is None:
                raise PanelError(f"no run with id {run_id}", 404)
            runs[idx] = validate_run(changes, schedule, runs[idx])
            return {**schedule, "runs": runs}

        return await self._schedule_commit(guild_id, name, change)

    async def run_remove(self, guild_id: int, name: str, run_id: str) -> dict:
        def change(schedule: dict) -> dict:
            runs = [r for r in schedule.get("runs", []) if r["id"] != run_id]
            if len(runs) == len(schedule.get("runs", [])):
                raise PanelError(f"no run with id {run_id}", 404)
            return {**schedule, "runs": runs}

        return await self._schedule_commit(guild_id, name, change)

    async def redraw_if_offsets_changed(self, guild_id: int, name: str) -> bool:
        """Redraw a schedule whose UTC offsets moved (daylight saving). Never raises for a missing panel."""
        def stale(panel: dict | None) -> bool:
            if panel is None or panel.get("kind") != "schedule":
                return False
            schedule = panel["schedule"]
            return run_offsets(schedule, self._clock()) != schedule.get("rendered_offsets")

        result = await self._commit(guild_id, name, lambda old: old, touch=False, only_if=stale)
        return result is not None

    def schedule_panels(self) -> list[tuple[int, str]]:
        return [(guild.id, p["name"]) for guild in self.bot.guilds
                for p in self.bot.storage.get_panels(guild.id) if p.get("kind") == "schedule"]
