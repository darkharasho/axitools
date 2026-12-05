"""Slash commands for panels and schedule panels, plus the daily daylight-saving check."""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..panels.model import PanelError
from ..panels.schedule import DAYS, run_label
from ..panels.service import actor_id, get_service

LOGGER = logging.getLogger(__name__)

EDIT_FIELD_LIMIT = 4000
_MCP_HINT = "Use the MCP server (`panel_set`) for edits this large."
_DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
              "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
_DAY_CHOICES = [app_commands.Choice(name=_DAY_NAMES[d], value=d) for d in DAYS]


def _format_result(result: dict, action: str) -> str:
    lines = [f"{action}: {result['jump_url']}" if result.get("jump_url") else action]
    lines += [f"- {w}" for w in result.get("warnings") or []]
    dropped = result.get("dropped")
    if dropped:
        items = dropped if isinstance(dropped, (list, tuple)) else [dropped]
        lines.append("Not imported: " + ", ".join(str(d) for d in items))
    return "\n".join(lines)


def _hex_color(value) -> str:
    return f"#{value:06x}" if isinstance(value, int) else ""


class PanelEditModal(discord.ui.Modal):
    def __init__(self, cog: "PanelsCog", name: str, panel: dict) -> None:
        super().__init__(title=f"Edit panel {name}"[:45])
        self.cog = cog
        self.panel_name = name
        self.embeds = [dict(e) for e in panel.get("embeds") or []]
        first = self.embeds[0] if self.embeds else {}
        self.content_input = discord.ui.TextInput(
            label="Message text", style=discord.TextStyle.paragraph, required=False,
            default=panel.get("content") or None, max_length=EDIT_FIELD_LIMIT)
        self.title_input = discord.ui.TextInput(
            label="Embed title", required=False, default=first.get("title") or None, max_length=256)
        self.description_input = discord.ui.TextInput(
            label="Embed description", style=discord.TextStyle.paragraph, required=False,
            default=first.get("description") or None, max_length=EDIT_FIELD_LIMIT)
        self.color_input = discord.ui.TextInput(
            label="Embed color (#rrggbb)", required=False,
            default=_hex_color(first.get("color")) or None, max_length=7)
        for item in (self.content_input, self.title_input, self.description_input, self.color_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        embeds = [dict(e) for e in self.embeds] or [{}]
        first = embeds[0]
        for key, field in (("title", self.title_input), ("description", self.description_input),
                           ("color", self.color_input)):
            value = field.value.strip()
            if value:
                first[key] = value
            else:
                first.pop(key, None)
        embeds[0] = first
        body = {"content": self.content_input.value, "embeds": [e for e in embeds if e]}
        try:
            await self.cog._run(interaction, lambda svc, gid: svc.upsert(gid, self.panel_name, body),
                                "Updated", defer=False, check=False)
        except Exception:
            LOGGER.exception("panel edit modal failed for %s", self.panel_name)
            await self._send_generic_error(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        LOGGER.error("panel edit modal error for %s", self.panel_name, exc_info=error)
        await self._send_generic_error(interaction)

    @staticmethod
    async def _send_generic_error(interaction: discord.Interaction) -> None:
        message = "Something went wrong updating the panel. Try again later."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            LOGGER.exception("could not report panel edit modal failure")


class PanelsCog(commands.Cog):
    panel = app_commands.Group(
        name="panel", description="Manage posted panels.", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True))
    schedule = app_commands.Group(
        name="schedule", description="Manage schedule panels.", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True))

    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self._dst_check.start()

    async def cog_unload(self) -> None:  # pragma: no cover - discord.py lifecycle
        self._dst_check.cancel()

    # -- helpers ---------------------------------------------------------

    @staticmethod
    async def _check_manage_guild(interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True)
            return False
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Unable to resolve your server membership.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need the **Manage Server** permission to manage panels.", ephemeral=True)
            return False
        return True

    async def _run(self, interaction: discord.Interaction, call, action: str, *,
                   defer: bool = True, check: bool = True):
        """Run ``call(service, guild_id)`` as the invoking user and reply ephemerally."""
        if check and not await self._check_manage_guild(interaction):
            return None
        if defer:
            await interaction.response.defer(ephemeral=True)
        token = actor_id.set(interaction.user.id)
        try:
            result = await call(get_service(self.bot), interaction.guild.id)
        except PanelError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
            return None
        finally:
            actor_id.reset(token)
        text = _format_result(result, action) if isinstance(result, dict) else action
        await interaction.followup.send(text, ephemeral=True)
        return result

    async def _names(self, interaction: discord.Interaction, current: str,
                     schedule_only: bool) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        try:
            rows = await get_service(self.bot).list(interaction.guild.id)
        except PanelError:
            return []
        needle = current.lower()
        return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows
                if (not schedule_only or r["kind"] == "schedule") and needle in r["name"].lower()][:25]

    async def _panel_autocomplete(self, interaction, current):
        return await self._names(interaction, current, False)

    async def _schedule_autocomplete(self, interaction, current):
        return await self._names(interaction, current, True)

    async def _selected_schedule(self, interaction: discord.Interaction) -> Optional[dict]:
        name = getattr(interaction.namespace, "panel", None)
        if not name or interaction.guild is None:
            return None
        try:
            panel = await get_service(self.bot).get(interaction.guild.id, name)
        except PanelError:
            return None
        return panel.get("schedule") if panel.get("kind") == "schedule" else None

    async def guild_autocomplete(self, interaction: discord.Interaction, current: str):
        schedule = await self._selected_schedule(interaction)
        needle = current.lower()
        return [app_commands.Choice(name=g["tag"], value=g["tag"])
                for g in (schedule or {}).get("guilds", []) if needle in g["tag"].lower()][:25]

    async def run_autocomplete(self, interaction: discord.Interaction, current: str):
        schedule = await self._selected_schedule(interaction)
        needle = current.lower()
        out = []
        for run in (schedule or {}).get("runs", []):
            label = run_label(run)
            if needle in label.lower():
                out.append(app_commands.Choice(name=label[:100], value=run["id"]))
        return out[:25]

    # -- /panel ----------------------------------------------------------

    @panel.command(name="list", description="List this server's panels.")
    async def panel_list(self, interaction: discord.Interaction) -> None:
        if not await self._check_manage_guild(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        token = actor_id.set(interaction.user.id)
        try:
            rows = await get_service(self.bot).list(interaction.guild.id)
        except PanelError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
            return
        finally:
            actor_id.reset(token)
        if not rows:
            await interaction.followup.send("No panels yet.", ephemeral=True)
            return
        lines = [f"- **{r['name']}** ({r['kind']})" + (f" {r['jump_url']}" if r.get("jump_url") else "")
                 for r in rows]
        await interaction.followup.send("\n".join(lines)[:2000], ephemeral=True)

    @panel.command(name="import", description="Adopt an existing message as a panel.")
    @app_commands.describe(message_link="Link to the message.", name="Panel name.",
                           channel="Channel to post the panel in (defaults to the message's channel).")
    async def panel_import(self, interaction: discord.Interaction, message_link: str, name: str,
                           channel: Optional[discord.TextChannel] = None) -> None:
        target = channel.id if channel else None
        await self._run(interaction, lambda svc, gid: svc.import_message(
            gid, name, message_link=message_link, target_channel_id=target), "Imported")

    @panel.command(name="repost", description="Post a panel again as a new message.")
    @app_commands.autocomplete(name=_panel_autocomplete)
    async def panel_repost(self, interaction: discord.Interaction, name: str) -> None:
        await self._run(interaction, lambda svc, gid: svc.repost(gid, name), "Reposted")

    @panel.command(name="delete", description="Delete a panel and its message.")
    @app_commands.autocomplete(name=_panel_autocomplete)
    async def panel_delete(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._check_manage_guild(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        token = actor_id.set(interaction.user.id)
        try:
            result = await get_service(self.bot).delete(interaction.guild.id, name)
        except PanelError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
            return
        finally:
            actor_id.reset(token)
        extra = " and its message" if result.get("message_deleted") else " (its message was left in place)"
        await interaction.followup.send(f"Deleted panel **{result['deleted']}**{extra}.", ephemeral=True)

    @panel.command(name="edit", description="Edit a panel's text, title, description and color.")
    @app_commands.autocomplete(name=_panel_autocomplete)
    async def panel_edit(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._check_manage_guild(interaction):
            return
        try:
            panel = await get_service(self.bot).get(interaction.guild.id, name)
        except PanelError as exc:
            await interaction.response.send_message(exc.message, ephemeral=True)
            return
        if panel.get("kind") == "schedule":
            await interaction.response.send_message(
                "This is a schedule panel; use `/schedule` or the MCP server to change it.", ephemeral=True)
            return
        embeds = panel.get("embeds") or []
        first = embeds[0] if embeds else {}
        values = [panel.get("content"), first.get("title"), first.get("description")]
        if any(isinstance(v, str) and len(v) > EDIT_FIELD_LIMIT for v in values):
            await interaction.response.send_message(
                f"This panel has text over {EDIT_FIELD_LIMIT} characters, too long for a form. {_MCP_HINT}",
                ephemeral=True)
            return
        await interaction.response.send_modal(PanelEditModal(self, name, panel))

    # -- /schedule -------------------------------------------------------

    @schedule.command(name="add", description="Add a run to a schedule panel.")
    @app_commands.describe(panel="Schedule panel.", day="Day of the week.", time="Start time, HH:MM (24h).",
                           guild="Guild tag from the schedule's guild list.",
                           text="Free text instead of a guild.", open="Mark the run as open to all.",
                           note="Short note shown with the run.")
    @app_commands.choices(day=_DAY_CHOICES)
    @app_commands.autocomplete(panel=_schedule_autocomplete, guild=guild_autocomplete)
    async def schedule_add(self, interaction: discord.Interaction, panel: str,
                           day: app_commands.Choice[str], time: str, guild: Optional[str] = None,
                           text: Optional[str] = None, open: bool = False,
                           note: Optional[str] = None) -> None:
        if not await self._check_manage_guild(interaction):
            return
        if not guild and not text:
            await interaction.response.send_message("Give a guild or some text for the run.", ephemeral=True)
            return
        run = {"day": day.value, "time": time, "guild": guild, "open": open, "note": note}
        if text is not None:
            run["text"] = text
        await self._run(interaction, lambda svc, gid: svc.run_add(gid, panel, run), "Added run", check=False)

    @schedule.command(name="edit", description="Change a run on a schedule panel.")
    @app_commands.describe(panel="Schedule panel.", run="Run to change.", day="New day.", time="New time, HH:MM.",
                           guild="New guild tag.", text="New free text.", open="Open to all.", note="New note.")
    @app_commands.choices(day=_DAY_CHOICES)
    @app_commands.autocomplete(panel=_schedule_autocomplete, run=run_autocomplete, guild=guild_autocomplete)
    async def schedule_edit(self, interaction: discord.Interaction, panel: str, run: str,
                            day: Optional[app_commands.Choice[str]] = None, time: Optional[str] = None,
                            guild: Optional[str] = None, text: Optional[str] = None,
                            open: Optional[bool] = None, note: Optional[str] = None) -> None:
        changes = {k: v for k, v in {"day": day.value if day else None, "time": time, "guild": guild,
                                     "text": text, "open": open, "note": note}.items() if v is not None}
        if not changes:
            if await self._check_manage_guild(interaction):
                await interaction.response.send_message("Nothing to change.", ephemeral=True)
            return
        await self._run(interaction, lambda svc, gid: svc.run_update(gid, panel, run, changes), "Updated run")

    @schedule.command(name="remove", description="Remove a run from a schedule panel.")
    @app_commands.describe(panel="Schedule panel.", run="Run to remove.")
    @app_commands.autocomplete(panel=_schedule_autocomplete, run=run_autocomplete)
    async def schedule_remove(self, interaction: discord.Interaction, panel: str, run: str) -> None:
        await self._run(interaction, lambda svc, gid: svc.run_remove(gid, panel, run), "Removed run")

    # -- daily daylight-saving check ---------------------------------------

    @tasks.loop(time=dt.time(hour=10, tzinfo=dt.timezone.utc))
    async def _dst_check(self) -> None:
        try:
            service = get_service(self.bot)
            targets = list(service.schedule_panels())
        except Exception:
            LOGGER.exception("daylight-saving check could not list schedule panels")
            return
        for guild_id, name in targets:
            try:
                await service.redraw_if_offsets_changed(guild_id, name)
            except Exception:
                LOGGER.exception("daylight-saving redraw failed for panel %s in guild %s", name, guild_id)

    @_dst_check.before_loop
    async def _before_dst_check(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot) -> None:  # pragma: no cover - discord.py lifecycle
    await bot.add_cog(PanelsCog(bot))
