"""Audit logging and query tooling for AxiTools."""
from __future__ import annotations

import asyncio
import json
import logging
import textwrap
import re
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Any, Iterable, Mapping, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..bot import AxiToolsBot
from ..branding import BRAND_COLOUR, brand_embed
from ..config_status import ConfigStatus, StatusField
from ..http_utils import read_response_text
from ..storage import normalise_guild_id, utcnow

LOGGER = logging.getLogger(__name__)

GW2_GUILD_LOG_URL = "https://api.guildwars2.com/v2/guild/{guild_id}/log"
GW2_LOG_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=30)
AUDIT_CHANNEL_MESSAGE_LIMIT = 1900
AUDIT_QUERY_LIMIT = 25
GW2_QUERY_LIMIT = 25
AUDIT_RETENTION_DAYS = 30

DISCORD_EVENT_TITLES = {
    "member_join": "Member joined",
    "member_leave": "Member left",
    "member_kick": "Member kicked",
    "member_ban": "Member banned",
    "member_unban": "Member unbanned",
    "member_role_update": "Member roles updated",
    "member_server_mute": "Member server muted",
    "member_server_unmute": "Member server unmuted",
    "member_server_deaf": "Member server deafened",
    "member_server_undeaf": "Member server undeafened",
    "message_delete": "Message deleted",
    "message_edit": "Message edited",
    "role_create": "Role created",
    "role_update": "Role updated",
    "role_delete": "Role deleted",
    "guild_update": "Server updated",
    "emoji_update": "Emojis updated",
    "channel_create": "Channel created",
    "channel_update": "Channel updated",
    "channel_delete": "Channel deleted",
}


def _truncate(value: str, max_length: int = 300) -> str:
    if value is None:
        return ""
    value = str(value)
    if len(value) <= max_length:
        return value
    return value[: max_length - 3] + "..."


def _escape_text(value: Optional[str]) -> str:
    if not value:
        return ""
    cleaned = value.replace("`", "'")
    cleaned = discord.utils.escape_markdown(cleaned)
    cleaned = discord.utils.escape_mentions(cleaned)
    return cleaned


def _format_channel_label(channel: discord.abc.GuildChannel | discord.Thread) -> str:
    name = getattr(channel, "name", "unknown")
    if isinstance(channel, discord.CategoryChannel):
        return name
    return getattr(channel, "mention", f"#{name}")


def _derive_target_type(event_type: str) -> Optional[str]:
    if event_type.startswith("channel_"):
        return "channel"
    if event_type.startswith("role_"):
        return "role"
    if event_type.startswith("message_"):
        return "message"
    if event_type.startswith("emoji"):
        return "emoji"
    if event_type.startswith("guild_"):
        return "guild"
    if event_type.startswith("member_"):
        return "user"
    return None


def build_discord_event_fields(*, event_type, actor, channel) -> dict:
    return {
        "actor_is_bot": bool(getattr(actor, "bot", False)) if actor is not None else None,
        "target_type": _derive_target_type(event_type),
        "channel_id": str(channel.id) if channel is not None else None,
        "channel_name": getattr(channel, "name", None) if channel is not None else None,
    }


def _format_multiline_value(value: str) -> str:
    if not value:
        return "None"
    return f"```\n{value}\n```"


def _display_user(user: Optional[discord.abc.User]) -> Optional[str]:
    if user is None:
        return None
    mention = getattr(user, "mention", str(user))
    username = getattr(user, "name", str(user))
    return f"{mention} ({username})"


def _format_user_field(user: Optional[discord.abc.User], *, fallback: str) -> str:
    if user is None:
        return fallback
    return _display_user(user) or fallback


def _avatar_url(user: Optional[discord.abc.User]) -> Optional[str]:
    if user is None:
        return None
    avatar = getattr(user, "display_avatar", None) or getattr(user, "avatar", None)
    if avatar is None:
        return None
    return getattr(avatar, "url", None)


def _author_name(user: Optional[discord.abc.User]) -> Optional[str]:
    if user is None:
        return None
    return getattr(user, "display_name", None) or getattr(user, "name", None) or str(user)


class AuditCog(commands.Cog):
    """Audit logging and query commands."""

    audit = app_commands.Group(
        name="audit",
        description="Configure and query audit logging.",
        extras={"category": "Server Setup"},
    )
    audit_setup = app_commands.Group(
        name="setup",
        description="Configure audit logging.",
        parent=audit,
    )
    audit_query = app_commands.Group(
        name="query",
        description="Query audit entries.",
        parent=audit,
    )
    audit_gw2_key = app_commands.Group(
        name="apikey",
        description="Manage GW2 API keys used for audit syncing.",
        parent=audit,
    )
    audit_blacklist = app_commands.Group(
        name="blacklist",
        description="Exclude channels from audit logging.",
        parent=audit,
    )

    def __init__(self, bot: AxiToolsBot) -> None:
        self.bot = bot
        self._session = aiohttp.ClientSession(timeout=GW2_LOG_FETCH_TIMEOUT)
        self._poll_gw2_logs.start()
        self._purge_audit_logs.start()

    def cog_unload(self) -> None:  # pragma: no cover - discord.py lifecycle
        self._poll_gw2_logs.cancel()
        self._purge_audit_logs.cancel()
        if not self._session.closed:
            self.bot.loop.create_task(self._session.close())

    # ------------------------------------------------------------------
    # Configuration commands
    # ------------------------------------------------------------------
    async def _reply(
        self,
        interaction: discord.Interaction,
        description: str,
        *,
        title: str = "Audit",
        use_followup: bool = False,
    ) -> None:
        """Send a branded ephemeral embed reply."""
        embed = brand_embed(title=title, description=description)
        if use_followup:
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------
    @audit_setup.command(
        name="channel",
        description="Set the audit log channel (leave blank to disable).",
    )
    @app_commands.describe(channel="Channel for audit logging.")
    async def audit_channel_command(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        config = self.bot.get_config(interaction.guild.id)
        if channel is None:
            config.audit_channel_id = None
            message = "Audit logging disabled."
        else:
            config.audit_channel_id = channel.id
            message = f"Audit log channel set to {channel.mention}."
        self.bot.save_config(interaction.guild.id, config)
        await self._reply(interaction, message)

    @audit_gw2_key.command(
        name="add",
        description="Add or update a GW2 API key for guild log syncing.",
    )
    @app_commands.describe(
        name="Label for this key (letters, numbers, spaces, _, -, .).",
        api_key="Guild Wars 2 API key with guild log access.",
    )
    async def audit_gw2_key_add_command(
        self, interaction: discord.Interaction, name: str, api_key: str
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        cleaned_name = self._normalise_key_name(name)
        cleaned_key = api_key.strip()
        if not cleaned_name:
            await self._reply(
                interaction,
                "Key name cannot be empty and must contain letters, numbers, spaces, `_`, `-`, or `.`.",
                title="GW2 audit keys",
            )
            return
        if not cleaned_key:
            await self._reply(
                interaction, "API key cannot be empty.", title="GW2 audit keys"
            )
            return

        guild_id = interaction.guild.id
        keys = self.bot.storage.get_audit_gw2_api_keys(guild_id)
        existed = cleaned_name in keys
        keys[cleaned_name] = cleaned_key
        self.bot.storage.save_audit_gw2_api_keys(guild_id, keys)
        message = (
            f"Updated GW2 audit key `{cleaned_name}`."
            if existed
            else f"Added GW2 audit key `{cleaned_name}`."
        )
        await self._reply(interaction, message, title="GW2 audit keys")

    @audit_gw2_key.command(
        name="list",
        description="List configured GW2 API keys for audit syncing.",
    )
    async def audit_gw2_key_list_command(
        self, interaction: discord.Interaction
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        keys = self.bot.storage.get_audit_gw2_api_keys(interaction.guild.id)
        if not keys:
            await self._reply(
                interaction,
                "No managed GW2 audit keys configured.",
                title="GW2 audit keys",
            )
            return

        lines = [
            f"- `{name}`: `{self._mask_api_key(key)}`"
            for name, key in sorted(keys.items(), key=lambda item: item[0].casefold())
        ]
        await self._reply(
            interaction,
            "Configured GW2 audit keys:\n" + "\n".join(lines),
            title="GW2 audit keys",
        )

    @audit_gw2_key.command(
        name="remove",
        description="Remove a stored GW2 API key used for audit syncing.",
    )
    @app_commands.describe(name="Label of the key to remove.")
    async def audit_gw2_key_remove_command(
        self, interaction: discord.Interaction, name: str
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        cleaned_name = self._normalise_key_name(name)
        if not cleaned_name:
            await self._reply(
                interaction,
                "Please provide a key name to remove.",
                title="GW2 audit keys",
            )
            return

        guild_id = interaction.guild.id
        keys = self.bot.storage.get_audit_gw2_api_keys(guild_id)
        if cleaned_name not in keys:
            await self._reply(
                interaction,
                f"No GW2 audit key named `{cleaned_name}` was found.",
                title="GW2 audit keys",
            )
            return
        keys.pop(cleaned_name, None)
        self.bot.storage.save_audit_gw2_api_keys(guild_id, keys)
        await self._reply(
            interaction,
            f"Removed GW2 audit key `{cleaned_name}`.",
            title="GW2 audit keys",
        )

    @audit_gw2_key_remove_command.autocomplete("name")
    async def audit_gw2_key_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        query = self._normalise_key_name(current)
        keys = self.bot.storage.get_audit_gw2_api_keys(interaction.guild.id)
        matches = [
            app_commands.Choice(name=name, value=name)
            for name in sorted(keys.keys(), key=str.casefold)
            if not query or query in name
        ]
        return matches[:25]

    @audit_gw2_key.command(
        name="migrate",
        description="Migrate the legacy single GW2 audit key into managed keys.",
    )
    @app_commands.describe(
        name="Optional label for the migrated key.",
    )
    async def audit_gw2_key_migrate_command(
        self, interaction: discord.Interaction, name: Optional[str] = None
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        guild_id = interaction.guild.id
        config = self.bot.get_config(guild_id)
        legacy_key = (config.audit_gw2_admin_api_key or "").strip()
        if not legacy_key:
            await self._reply(
                interaction,
                "No legacy GW2 audit key is set in config, so there is nothing to migrate.",
                title="GW2 audit keys",
            )
            return

        desired_name = self._normalise_key_name(name or "legacy")
        if not desired_name:
            desired_name = "legacy"

        keys = self.bot.storage.get_audit_gw2_api_keys(guild_id)
        if desired_name in keys and keys[desired_name] != legacy_key:
            suffix = 2
            while True:
                candidate = f"{desired_name}-{suffix}"
                if candidate not in keys:
                    desired_name = candidate
                    break
                suffix += 1

        keys[desired_name] = legacy_key
        self.bot.storage.save_audit_gw2_api_keys(guild_id, keys)

        config.audit_gw2_admin_api_key = None
        self.bot.save_config(guild_id, config)
        await self._reply(
            interaction,
            f"Migrated legacy GW2 audit key to managed key `{desired_name}` and cleared the legacy config key.",
            title="GW2 audit keys",
        )

    @audit_setup.command(
        name="guild",
        description="Set the Guild Wars 2 guild ID to audit.",
    )
    @app_commands.describe(guild_id="Guild Wars 2 guild UUID (leave blank to clear).")
    async def audit_gw2_guild_command(
        self, interaction: discord.Interaction, guild_id: Optional[str]
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        config = self.bot.get_config(interaction.guild.id)
        cleaned = normalise_guild_id(guild_id or "")
        config.audit_gw2_guild_id = cleaned or None
        self.bot.save_config(interaction.guild.id, config)
        message = (
            f"Guild Wars 2 audit guild set to `{cleaned}`."
            if cleaned
            else "Guild Wars 2 audit guild cleared."
        )
        await self._reply(interaction, message)

    @audit_blacklist.command(
        name="add",
        description="Exclude a channel from audit logging.",
    )
    @app_commands.describe(channel="Channel to exclude from audit logging.")
    async def audit_blacklist_add_command(
        self, interaction: discord.Interaction, channel: discord.abc.GuildChannel
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        config = self.bot.get_config(interaction.guild.id)
        if channel.id in config.audit_channel_blacklist:
            await self._reply(
                interaction,
                f"<#{channel.id}> is already excluded from audit logging.",
                title="Audit blacklist",
            )
            return
        config.audit_channel_blacklist.append(channel.id)
        self.bot.save_config(interaction.guild.id, config)
        await self._reply(
            interaction,
            f"<#{channel.id}> will no longer be audit logged.",
            title="Audit blacklist",
        )

    @audit_blacklist.command(
        name="remove",
        description="Resume audit logging for a previously excluded channel.",
    )
    @app_commands.describe(
        channel="Channel to resume audit logging for.",
        channel_id="Raw channel ID (use when the channel no longer exists).",
    )
    async def audit_blacklist_remove_command(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.abc.GuildChannel] = None,
        channel_id: Optional[str] = None,
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        target_id: Optional[int] = None
        if channel is not None:
            target_id = channel.id
        elif channel_id:
            try:
                target_id = int(channel_id.strip())
            except ValueError:
                target_id = None
        if target_id is None:
            await self._reply(
                interaction,
                "Provide a channel or a numeric channel ID to remove.",
                title="Audit blacklist",
            )
            return

        config = self.bot.get_config(interaction.guild.id)
        if target_id not in config.audit_channel_blacklist:
            await self._reply(
                interaction,
                f"<#{target_id}> is not in the audit blacklist.",
                title="Audit blacklist",
            )
            return
        config.audit_channel_blacklist = [
            cid for cid in config.audit_channel_blacklist if cid != target_id
        ]
        self.bot.save_config(interaction.guild.id, config)
        await self._reply(
            interaction,
            f"<#{target_id}> will be audit logged again.",
            title="Audit blacklist",
        )

    @audit_blacklist_remove_command.autocomplete("channel_id")
    async def audit_blacklist_channel_id_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        config = self.bot.get_config(interaction.guild.id)
        query = current.strip()
        query_lower = query.casefold()
        choices: list[app_commands.Choice[str]] = []
        for cid in config.audit_channel_blacklist:
            channel = interaction.guild.get_channel(cid)
            label = f"#{channel.name}" if channel is not None else f"#{cid}"
            if query and query not in str(cid) and query_lower not in label.casefold():
                continue
            choices.append(app_commands.Choice(name=label, value=str(cid)))
        return choices[:25]

    @audit_blacklist.command(
        name="list",
        description="List channels excluded from audit logging.",
    )
    async def audit_blacklist_list_command(
        self, interaction: discord.Interaction
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        config = self.bot.get_config(interaction.guild.id)
        if not config.audit_channel_blacklist:
            await self._reply(
                interaction,
                "No channels are excluded from audit logging.",
                title="Audit blacklist",
            )
            return
        lines = "\n".join(f"<#{cid}>" for cid in config.audit_channel_blacklist)
        await self._reply(
            interaction,
            f"Channels excluded from audit logging:\n{lines}",
            title="Audit blacklist",
        )

    @audit.command(
        name="pause",
        description="Pause audit logging in this channel.",
    )
    async def audit_pause_command(self, interaction: discord.Interaction) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None or interaction.channel is None:
            return

        channel_id = interaction.channel.id
        config = self.bot.get_config(interaction.guild.id)
        if channel_id in config.audit_channel_blacklist:
            await self._reply(
                interaction,
                f"Audit logging is already paused in <#{channel_id}>.",
            )
            return
        config.audit_channel_blacklist.append(channel_id)
        self.bot.save_config(interaction.guild.id, config)
        await self._announce_pause_change(interaction, config, paused=True)
        await self._reply(
            interaction,
            f"Audit logging paused in <#{channel_id}>. "
            "Run `/audit resume` here to turn it back on.",
        )

    @audit.command(
        name="resume",
        description="Resume audit logging in this channel.",
    )
    async def audit_resume_command(self, interaction: discord.Interaction) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None or interaction.channel is None:
            return

        channel_id = interaction.channel.id
        config = self.bot.get_config(interaction.guild.id)
        if channel_id not in config.audit_channel_blacklist:
            await self._reply(
                interaction,
                f"Audit logging is not paused in <#{channel_id}>.",
            )
            return
        config.audit_channel_blacklist = [
            cid for cid in config.audit_channel_blacklist if cid != channel_id
        ]
        self.bot.save_config(interaction.guild.id, config)
        await self._announce_pause_change(interaction, config, paused=False)
        await self._reply(interaction, f"Audit logging resumed in <#{channel_id}>.")

    async def _announce_pause_change(
        self, interaction: discord.Interaction, config: Any, *, paused: bool
    ) -> None:
        """Leave a trail in the audit channel when a channel is paused/resumed."""
        if interaction.guild is None or interaction.channel is None:
            return
        if not config.audit_channel_id:
            return
        state = "paused" if paused else "resumed"
        embed = brand_embed(
            title=f"Audit logging {state}",
            description=(
                f"{interaction.user.mention} {state} audit logging in "
                f"<#{interaction.channel.id}>."
            ),
        )
        await self._send_audit_message(
            interaction.guild, config.audit_channel_id, embed
        )

    # ------------------------------------------------------------------
    # Query commands
    # ------------------------------------------------------------------
    @audit_query.command(
        name="discord",
        description="Query Discord audit entries for a user.",
    )
    @app_commands.describe(user="Discord user to search for.")
    async def audit_query_command(
        self, interaction: discord.Interaction, user: discord.User
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        user_id = user.id
        store = self.bot.storage.get_audit_store(interaction.guild.id)
        discord_rows = store.query_discord_events(
            user_id=user_id, user_query=str(user), limit=AUDIT_QUERY_LIMIT
        )
        api_key_records = self.bot.storage.get_user_api_keys(
            interaction.guild.id, user_id
        )
        account_names = {
            record.account_name.strip()
            for record in api_key_records
            if record.account_name and record.account_name.strip()
        }
        gw2_rows = []
        seen_gw2 = set()
        for account_name in sorted(account_names):
            for row in store.query_gw2_events(
                user_query=account_name, limit=GW2_QUERY_LIMIT
            ):
                key = row["log_id"] if row["log_id"] is not None else row["id"]
                if key in seen_gw2:
                    continue
                seen_gw2.add(key)
                gw2_rows.append(row)
        if not discord_rows and not gw2_rows:
            await self._reply(
                interaction,
                "No audit entries found for that user.",
                use_followup=True,
            )
            return

        combined_rows: list[tuple[datetime, list[str]]] = []
        for row in discord_rows:
            formatted = self._format_discord_table_row(row, guild=interaction.guild)
            combined_rows.append(
                (
                    self._parse_timestamp_for_sort(row["created_at"]),
                    [
                        formatted[0],
                        "Discord",
                        formatted[1],
                        formatted[2],
                        formatted[3],
                        formatted[4],
                    ],
                )
            )
        for row in gw2_rows:
            formatted = self._format_gw2_table_row(row)
            combined_rows.append(
                (
                    self._parse_timestamp_for_sort(row["created_at"]),
                    [
                        formatted[0],
                        "GW2",
                        formatted[1],
                        formatted[2],
                        "-",
                        formatted[3],
                    ],
                )
            )
        combined_rows.sort(key=lambda entry: entry[0], reverse=True)

        table = self._format_table(
            headers=["Timestamp", "Source", "Event", "Actor/User", "Target", "Details"],
            rows=[row for _, row in combined_rows],
            max_widths=[26, 10, 20, 30, 30, 80],
            row_divider=True,
        )
        buffer = StringIO()
        buffer.write("Audit results (Discord + Guild Wars 2)\n")
        buffer.write(table)
        buffer.write("\n")
        buffer.seek(0)
        file = discord.File(fp=buffer, filename="audit_results.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    @audit_query.command(
        name="historical",
        description="Query Discord audit entries by username (including departed members).",
    )
    @app_commands.describe(username="Discord username to search for.")
    async def audit_historical_query_command(
        self, interaction: discord.Interaction, username: str
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return

        query = username.strip()
        if not query:
            await self._reply(
                interaction,
                "Please provide a Discord username to search for.",
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        store = self.bot.storage.get_audit_store(interaction.guild.id)
        rows = store.query_discord_events(
            user_query=query, limit=AUDIT_QUERY_LIMIT
        )
        if not rows:
            await self._reply(
                interaction,
                "No Discord audit entries found for that username.",
                use_followup=True,
            )
            return

        table = self._format_table(
            headers=["Timestamp", "Event", "Actor", "Target", "Details"],
            rows=[
                self._format_discord_table_row(row, guild=interaction.guild)
                for row in rows
            ],
            max_widths=[26, 20, 30, 30, 80],
            row_divider=True,
        )
        buffer = StringIO()
        buffer.write("Discord audit results\n")
        buffer.write(table)
        buffer.write("\n")
        buffer.seek(0)
        file = discord.File(fp=buffer, filename="discord_audit.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    @audit_query.command(
        name="gw2",
        description="Query GW2 guild log entries for a user.",
    )
    @app_commands.describe(user="Guild Wars 2 account name to search for.")
    async def audit_gw2_query_command(
        self, interaction: discord.Interaction, user: str
    ) -> None:
        if not await self.bot.ensure_authorised(interaction):
            return
        if interaction.guild is None:
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        store = self.bot.storage.get_audit_store(interaction.guild.id)
        rows = store.query_gw2_events(user_query=user, limit=GW2_QUERY_LIMIT)
        if not rows:
            await self._reply(
                interaction,
                "No Guild Wars 2 audit entries found for that user.",
                use_followup=True,
            )
            return

        table = self._format_table(
            headers=["Timestamp", "Event", "User", "Summary"],
            rows=[self._format_gw2_table_row(row) for row in rows],
            max_widths=[26, 20, 30, 90],
        )
        buffer = StringIO()
        buffer.write("Guild Wars 2 audit results\n")
        buffer.write(table)
        buffer.write("\n")
        buffer.seek(0)
        file = discord.File(fp=buffer, filename="gw2_audit.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    # ------------------------------------------------------------------
    # Event listeners
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self._log_discord_event(
            member.guild,
            event_type="member_join",
            actor=None,
            target=member,
            details={"Details": "Member joined the server."},
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        actor = None
        event_type = "member_leave"
        reason = None
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.kick, member.id
        )
        if entry:
            actor = entry.user
            event_type = "member_kick"
            reason = entry.reason
        if event_type == "member_leave":
            details_map = {"Details": "Member left the server."}
        else:
            details_map = {"Details": "Member was kicked."}
            if reason:
                details_map["Reason"] = _format_multiline_value(
                    _truncate(_escape_text(reason))
                )
        await self._log_discord_event(
            guild,
            event_type=event_type,
            actor=actor,
            target=member,
            details=details_map,
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        actor = None
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.ban, user.id
        )
        if entry:
            actor = entry.user
        details = "Member was banned."
        await self._log_discord_event(
            guild,
            event_type="member_ban",
            actor=actor,
            target=user,
            details={"Details": details},
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        actor = None
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.unban, user.id
        )
        if entry:
            actor = entry.user
        details = "Member was unbanned."
        await self._log_discord_event(
            guild,
            event_type="member_unban",
            actor=actor,
            target=user,
            details={"Details": details},
        )

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        if self._is_channel_blacklisted(message.guild, message.channel.id):
            return
        # Everything in an auto-delete channel is removed by design, and logging the
        # content would copy a pasted API key into the audit channel.
        if self._is_auto_delete_channel(message.guild, message.channel.id):
            return
        author = message.author if isinstance(message.author, discord.abc.User) else None
        actor = None
        if author:
            actor = await self._find_audit_entry_user(
                message.guild,
                discord.AuditLogAction.message_delete,
                author.id,
            )
        details: dict[str, str] = {
            "Channel": _format_channel_label(message.channel),
        }
        if message.content:
            details["Content"] = _format_multiline_value(
                _truncate(_escape_text(message.content))
            )
        else:
            details["Content"] = "Unavailable (message content intent missing or not cached)."
        if message.attachments:
            details["Attachments"] = str(len(message.attachments))
        await self._log_discord_event(
            message.guild,
            event_type="message_delete",
            actor=actor or author,
            target=author,
            details=details,
            channel=message.channel,
        )

    @commands.Cog.listener()
    async def on_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        if after.guild is None:
            return
        if self._is_channel_blacklisted(after.guild, after.channel.id):
            return
        if self._is_auto_delete_channel(after.guild, after.channel.id):
            return
        content_changed = before.content != after.content
        attachments_changed = len(before.attachments) != len(after.attachments)
        embeds_changed = len(before.embeds) != len(after.embeds)
        if (
            not content_changed
            and not attachments_changed
            and not embeds_changed
            and self.bot.intents.message_content
        ):
            return
        author = after.author if isinstance(after.author, discord.abc.User) else None
        details: dict[str, str] = {
            "Channel": _format_channel_label(after.channel),
        }
        if content_changed and before.content:
            details["Before"] = _format_multiline_value(
                _truncate(_escape_text(before.content))
            )
        if content_changed and after.content:
            details["After"] = _format_multiline_value(
                _truncate(_escape_text(after.content))
            )
        if (
            not content_changed
            and not attachments_changed
            and not embeds_changed
            and not self.bot.intents.message_content
        ):
            details["Content"] = "Unavailable (message content intent missing)."
        if attachments_changed:
            details["Attachments"] = (
                f"{len(before.attachments)} -> {len(after.attachments)}"
            )
        if embeds_changed:
            details["Embeds"] = f"{len(before.embeds)} -> {len(after.embeds)}"
        await self._log_discord_event(
            after.guild,
            event_type="message_edit",
            actor=author,
            target=author,
            details=details,
            channel=after.channel,
        )

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.guild is None:
            return
        before_roles = {role for role in before.roles if not role.is_default()}
        after_roles = {role for role in after.roles if not role.is_default()}
        added = sorted(after_roles - before_roles, key=lambda role: role.name.lower())
        removed = sorted(before_roles - after_roles, key=lambda role: role.name.lower())
        if not added and not removed:
            return
        actor = await self._find_audit_entry_user(
            after.guild,
            discord.AuditLogAction.member_role_update,
            after.id,
        )
        details: dict[str, str] = {}
        if added:
            details["Added"] = ", ".join(role.mention for role in added)
        if removed:
            details["Removed"] = ", ".join(role.mention for role in removed)
        await self._log_discord_event(
            after.guild,
            event_type="member_role_update",
            actor=actor,
            target=after,
            details=details,
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.guild is None:
            return
        before_id = before.channel.id if before.channel else None
        after_id = after.channel.id if after.channel else None
        if self._is_channel_blacklisted(
            member.guild, before_id
        ) or self._is_channel_blacklisted(member.guild, after_id):
            return
        event_type = None
        if before.mute != after.mute:
            event_type = "member_server_mute" if after.mute else "member_server_unmute"
        elif before.deaf != after.deaf:
            event_type = "member_server_deaf" if after.deaf else "member_server_undeaf"
        if not event_type:
            return
        actor = await self._find_audit_entry_user(
            member.guild,
            discord.AuditLogAction.member_update,
            member.id,
        )
        details = {}
        if after.channel:
            details["Channel"] = _format_channel_label(after.channel)
        await self._log_discord_event(
            member.guild,
            event_type=event_type,
            actor=actor,
            target=member,
            details=details or {"Details": "Voice state updated."},
        )

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        if after is None:
            return
        details: dict[str, str] = {}
        if before.name != after.name:
            details["Name"] = f"{before.name} -> {after.name}"
        if before.afk_channel != after.afk_channel:
            before_label = (
                _format_channel_label(before.afk_channel)
                if before.afk_channel
                else "None"
            )
            after_label = (
                _format_channel_label(after.afk_channel)
                if after.afk_channel
                else "None"
            )
            details["AFK Channel"] = f"{before_label} -> {after_label}"
        if before.afk_timeout != after.afk_timeout:
            details["AFK Timeout"] = f"{before.afk_timeout}s -> {after.afk_timeout}s"
        if not details:
            return
        actor = await self._find_audit_entry_user(
            after,
            discord.AuditLogAction.guild_update,
            after.id,
        )
        await self._log_discord_event(
            after,
            event_type="guild_update",
            actor=actor,
            target=None,
            details=details,
        )

    @commands.Cog.listener()
    async def on_guild_emojis_update(
        self,
        guild: discord.Guild,
        before: list[discord.Emoji],
        after: list[discord.Emoji],
    ) -> None:
        before_names = {emoji.name for emoji in before}
        after_names = {emoji.name for emoji in after}
        added = sorted(after_names - before_names)
        removed = sorted(before_names - after_names)
        if not added and not removed:
            return
        details: dict[str, str] = {}
        if added:
            details["Added"] = _format_multiline_value(", ".join(added))
        if removed:
            details["Removed"] = _format_multiline_value(", ".join(removed))
        actor = await self._find_audit_entry_any(
            guild, discord.AuditLogAction.emoji_update
        )
        await self._log_discord_event(
            guild,
            event_type="emoji_update",
            actor=actor,
            target=None,
            details=details,
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        actor = await self._find_audit_entry_user(
            role.guild, discord.AuditLogAction.role_create, role.id
        )
        await self._log_discord_event(
            role.guild,
            event_type="role_create",
            actor=actor,
            target=None,
            details={"Role": role.name},
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        actor = await self._find_audit_entry_user(
            role.guild, discord.AuditLogAction.role_delete, role.id
        )
        await self._log_discord_event(
            role.guild,
            event_type="role_delete",
            actor=actor,
            target=None,
            details={"Role": role.name},
        )

    @commands.Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        details: dict[str, str] = {}
        if before.name != after.name:
            details["Name"] = f"{before.name} -> {after.name}"
        if before.color != after.color:
            details["Color"] = f"{before.color} -> {after.color}"
        if not details:
            return
        actor = await self._find_audit_entry_user(
            after.guild, discord.AuditLogAction.role_update, after.id
        )
        await self._log_discord_event(
            after.guild,
            event_type="role_update",
            actor=actor,
            target=None,
            details=details,
        )

    @commands.Cog.listener()
    async def on_guild_channel_create(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        if self._is_channel_blacklisted(channel.guild, channel.id):
            return
        actor = await self._find_audit_entry_user(
            channel.guild, discord.AuditLogAction.channel_create, channel.id
        )
        await self._log_discord_event(
            channel.guild,
            event_type="channel_create",
            actor=actor,
            target=None,
            details={},
            channel=channel,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        if self._is_channel_blacklisted(channel.guild, channel.id):
            return
        actor = await self._find_audit_entry_user(
            channel.guild, discord.AuditLogAction.channel_delete, channel.id
        )
        await self._log_discord_event(
            channel.guild,
            event_type="channel_delete",
            actor=actor,
            target=None,
            details={},
            channel=channel,
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        if self._is_channel_blacklisted(after.guild, after.id):
            return
        details: dict[str, str] = {}
        if before.name != after.name:
            details["Name"] = f"{before.name} -> {after.name}"
        if not details:
            return
        actor = await self._find_audit_entry_user(
            after.guild, discord.AuditLogAction.channel_update, after.id
        )
        await self._log_discord_event(
            after.guild,
            event_type="channel_update",
            actor=actor,
            target=None,
            details=details,
            channel=after,
        )

    # ------------------------------------------------------------------
    # GW2 sync loop
    # ------------------------------------------------------------------
    @tasks.loop(hours=24)
    async def _poll_gw2_logs(self) -> None:
        if not self.bot.guilds:
            return

        for guild in self.bot.guilds:
            config = self.bot.get_config(guild.id)
            if not config.audit_gw2_guild_id:
                continue
            api_keys = self._resolve_audit_gw2_api_keys(guild.id, config)
            if not api_keys:
                continue
            for api_key in api_keys:
                if await self._sync_gw2_guild_log(
                    guild.id,
                    config.audit_gw2_guild_id,
                    api_key,
                ):
                    break

    @_poll_gw2_logs.before_loop
    async def _before_poll_gw2_logs(self) -> None:  # pragma: no cover - lifecycle
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def _purge_audit_logs(self) -> None:
        if not self.bot.guilds:
            return
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=AUDIT_RETENTION_DAYS)
        ).isoformat()
        for guild in self.bot.guilds:
            store = self.bot.storage.get_audit_store(guild.id)
            store.purge_events_before(cutoff)

    @_purge_audit_logs.before_loop
    async def _before_purge_audit_logs(self) -> None:  # pragma: no cover - lifecycle
        await self.bot.wait_until_ready()

    async def _sync_gw2_guild_log(
        self, guild_id: int, gw2_guild_id: str, api_key: str
    ) -> bool:
        store = self.bot.storage.get_audit_store(guild_id)
        last_log_id = store.get_gw2_last_log_id()
        params = {"access_token": api_key}
        if last_log_id is not None:
            params["since"] = str(last_log_id)

        url = GW2_GUILD_LOG_URL.format(guild_id=gw2_guild_id)
        try:
            async with self._session.get(url, params=params) as response:
                if response.status != 200:
                    body = await read_response_text(response)
                    LOGGER.warning(
                        "Failed to fetch GW2 guild log for %s: %s %s",
                        gw2_guild_id,
                        response.status,
                        body,
                    )
                    return False
                payload = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            LOGGER.exception("Failed to fetch GW2 guild log for %s", gw2_guild_id)
            return False
        except Exception:
            LOGGER.exception("Unexpected error fetching GW2 guild log for %s", gw2_guild_id)
            return False

        if not isinstance(payload, list):
            LOGGER.warning("Unexpected GW2 guild log payload for %s: %s", gw2_guild_id, payload)
            return False

        max_log_id = last_log_id
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            log_id = entry.get("id")
            if isinstance(log_id, int):
                max_log_id = max(max_log_id or log_id, log_id)
            created_at = entry.get("time") or utcnow()
            event_type = entry.get("type", "unknown")
            user = entry.get("user")
            details = json.dumps(entry, sort_keys=True)
            store.add_gw2_event(
                created_at=created_at,
                event_type=event_type,
                user=user,
                details=details,
                log_id=log_id if isinstance(log_id, int) else None,
            )

        store.set_gw2_last_log_id(max_log_id, utcnow())
        return True

    @staticmethod
    def _normalise_key_name(value: str) -> str:
        cleaned = re.sub(r"\s+", " ", value.strip().casefold())
        cleaned = re.sub(r"[^a-z0-9_.\- ]", "", cleaned)
        return cleaned

    @staticmethod
    def _mask_api_key(value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) <= 8:
            return "****"
        return f"{cleaned[:4]}...{cleaned[-4:]}"

    def _resolve_audit_gw2_api_keys(self, guild_id: int, config: Any) -> list[str]:
        resolved: list[str] = []
        seen: set[str] = set()

        for value in self.bot.storage.get_audit_gw2_api_keys(guild_id).values():
            cleaned = value.strip()
            if cleaned and cleaned not in seen:
                resolved.append(cleaned)
                seen.add(cleaned)
        if config.audit_gw2_admin_api_key:
            cleaned = config.audit_gw2_admin_api_key.strip()
            if cleaned and cleaned not in seen:
                resolved.append(cleaned)
        return resolved

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _is_auto_delete_channel(self, guild: discord.Guild, channel_id: Optional[int]) -> bool:
        if channel_id is None:
            return False
        return str(channel_id) in self.bot.storage.get_auto_delete(guild.id)

    def _is_channel_blacklisted(
        self, guild: discord.Guild, channel_id: Optional[int]
    ) -> bool:
        if channel_id is None:
            return False
        config = self.bot.get_config(guild.id)
        return channel_id in config.audit_channel_blacklist

    def _audit_channel_id(self, guild: discord.Guild) -> Optional[int]:
        config = self.bot.get_config(guild.id)
        return config.audit_channel_id

    async def _log_discord_event(
        self,
        guild: discord.Guild,
        *,
        event_type: str,
        actor: Optional[discord.abc.User],
        target: Optional[discord.abc.User],
        details: Mapping[str, str],
        channel: "Optional[discord.abc.GuildChannel | discord.Thread]" = None,
    ) -> None:
        channel_id = self._audit_channel_id(guild)
        if not channel_id:
            return

        created_at = utcnow()
        store = self.bot.storage.get_audit_store(guild.id)
        details_text = "\n".join(f"{key}: {value}" for key, value in details.items())
        fields = build_discord_event_fields(event_type=event_type, actor=actor, channel=channel)
        store.add_discord_event(
            created_at=created_at,
            event_type=event_type,
            actor_id=actor.id if actor else None,
            actor_name=_display_user(actor),
            target_id=target.id if target else None,
            target_name=_display_user(target),
            details=details_text,
            channel_id=fields["channel_id"],
            channel_name=fields["channel_name"],
            actor_is_bot=fields["actor_is_bot"],
            target_type=fields["target_type"],
        )

        title = DISCORD_EVENT_TITLES.get(event_type, event_type.replace("_", " ").title())
        embed = discord.Embed(title=title, colour=BRAND_COLOUR)
        avatar_user = actor or target
        author_name = _author_name(avatar_user)
        if author_name:
            embed.set_author(
                name=author_name,
                icon_url=_avatar_url(avatar_user) or _avatar_url(target),
            )
        elif guild.icon is not None:
            embed.set_author(name=guild.name, icon_url=guild.icon.url)
        embed.add_field(
            name="Actor",
            value=_format_user_field(actor, fallback="Unknown"),
            inline=True,
        )
        embed.add_field(
            name="Target",
            value=_format_user_field(target, fallback="Unknown"),
            inline=True,
        )
        if details:
            for key, value in details.items():
                embed.add_field(name=key, value=value or "None", inline=False)
        else:
            embed.add_field(
                name="Details",
                value="No additional details.",
                inline=False,
            )
        embed.set_footer(text="Guild Wars 2 Tools")
        await self._send_audit_message(guild, channel_id, embed)

    async def _send_audit_message(
        self, guild: discord.Guild, channel_id: int, embed: discord.Embed
    ) -> None:
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                LOGGER.warning(
                    "Failed to resolve audit channel %s for guild %s", channel_id, guild.id
                )
                return

        if embed.description:
            embed.description = _truncate(embed.description, AUDIT_CHANNEL_MESSAGE_LIMIT)
        for index, field in enumerate(embed.fields):
            if field.value and len(field.value) > AUDIT_CHANNEL_MESSAGE_LIMIT:
                embed.set_field_at(
                    index,
                    name=field.name,
                    value=_truncate(field.value, AUDIT_CHANNEL_MESSAGE_LIMIT),
                    inline=field.inline,
                )
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.warning(
                "Failed to send audit log message to channel %s for guild %s",
                channel_id,
                guild.id,
            )

    async def _find_audit_entry_user(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
    ) -> Optional[discord.abc.User]:
        entry = await self._find_audit_entry(guild, action, target_id)
        if entry:
            return entry.user
        return None

    async def _find_audit_entry(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
    ) -> Optional[discord.AuditLogEntry]:
        try:
            async for entry in guild.audit_logs(limit=5, action=action):
                if entry.target and getattr(entry.target, "id", None) != target_id:
                    continue
                if entry.created_at:
                    delta = datetime.now(timezone.utc) - entry.created_at
                    if delta > timedelta(minutes=2):
                        continue
                return entry
        except discord.Forbidden:
            return None
        except discord.HTTPException:
            return None
        return None

    async def _find_audit_entry_any(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
    ) -> Optional[discord.abc.User]:
        try:
            async for entry in guild.audit_logs(limit=5, action=action):
                if entry.created_at:
                    delta = datetime.now(timezone.utc) - entry.created_at
                    if delta > timedelta(minutes=2):
                        continue
                return entry.user
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    @staticmethod
    def _parse_user_id(user: str) -> Optional[int]:
        match = re.match(r"<@!?(\d+)>", user.strip())
        if match:
            return int(match.group(1))
        cleaned = user.strip()
        if cleaned.isdigit():
            return int(cleaned)
        return None

    @staticmethod
    def _format_discord_table_row(
        row: Mapping[str, Any],
        *,
        guild: Optional[discord.Guild] = None,
    ) -> list[str]:
        created_at = AuditCog._format_timestamp(row["created_at"])
        event_type = row["event_type"]
        actor = AuditCog._format_user_label(row["actor_name"], guild=guild)
        target = AuditCog._format_user_label(row["target_name"], guild=guild)
        details_text = row["details"] or ""
        details = AuditCog._normalise_table_cell(
            AuditCog._resolve_role_mentions(
                AuditCog._resolve_channel_mentions(details_text, guild=guild),
                guild=guild,
            )
        )
        return [
            created_at,
            event_type,
            actor,
            target,
            details,
        ]

    @staticmethod
    def _format_gw2_table_row(row: Mapping[str, Any]) -> list[str]:
        created_at = AuditCog._format_timestamp(row["created_at"])
        event_type = row["event_type"]
        user = AuditCog._normalise_table_cell(row["user"] or "Unknown")
        details = row["details"] or "{}"
        try:
            payload = json.loads(details)
        except json.JSONDecodeError:
            summary = details
        else:
            summary = AuditCog._summarise_gw2_payload(payload)
        return [
            created_at,
            event_type,
            user,
            AuditCog._normalise_table_cell(summary),
        ]

    @staticmethod
    def _truncate_cell(value: str, max_length: int) -> str:
        if len(value) <= max_length:
            return value
        if max_length <= 1:
            return value[:max_length]
        return value[: max_length - 1] + "…"

    @staticmethod
    def _normalise_table_cell(value: str) -> str:
        cleaned = re.sub(r"\s+", " ", str(value)).strip()
        cleaned = re.sub(r"\(\d{5,}\)", "", cleaned).strip()
        cleaned = re.sub(r"<@!?\d+>", "@user", cleaned)
        cleaned = cleaned.replace(" ,", ",").replace("  ", " ")
        return cleaned

    @staticmethod
    def _format_user_label(
        value: Optional[str],
        *,
        guild: Optional[discord.Guild] = None,
    ) -> str:
        if not value:
            return "Unknown"
        match = re.search(r"<@!?\d+>\s*\(([^)]+)\)", value)
        if match:
            username = match.group(1)
            return AuditCog._normalise_table_cell(f"@{username} ({username})")
        mention_match = re.search(r"<@!?(\d+)>", value)
        if mention_match and guild is not None:
            member = guild.get_member(int(mention_match.group(1)))
            if member:
                return AuditCog._normalise_table_cell(
                    f"@{member.name} ({member.name})"
                )
        cleaned = AuditCog._normalise_table_cell(value)
        if cleaned.startswith("<@") and cleaned.endswith(">"):
            return "Unknown"
        return cleaned

    @staticmethod
    def _resolve_channel_mentions(
        value: str,
        *,
        guild: Optional[discord.Guild] = None,
    ) -> str:
        if not value:
            return ""

        def replace(match: re.Match[str]) -> str:
            channel_id = int(match.group(1))
            if guild is not None:
                channel = guild.get_channel(channel_id)
                if channel is not None:
                    return f"#{channel.name}"
            return "#deleted-channel"

        return re.sub(r"<#(\d+)>", replace, str(value))

    @staticmethod
    def _resolve_role_mentions(
        value: str,
        *,
        guild: Optional[discord.Guild] = None,
    ) -> str:
        if not value:
            return ""

        def replace(match: re.Match[str]) -> str:
            role_id = int(match.group(1))
            if guild is not None:
                role = guild.get_role(role_id)
                if role is not None:
                    return f"@{role.name}"
            return "@deleted-role"

        return re.sub(r"<@&(\d+)>", replace, str(value))

    @staticmethod
    def _format_timestamp(value: Any) -> str:
        if isinstance(value, datetime):
            timestamp = value
        else:
            text = str(value)
            try:
                timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return text
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    @staticmethod
    def _parse_timestamp_for_sort(value: Any) -> datetime:
        if isinstance(value, datetime):
            timestamp = value
        else:
            text = str(value)
            try:
                timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return datetime.min.replace(tzinfo=timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp

    @staticmethod
    def _format_table(
        headers: list[str],
        rows: Iterable[list[str]],
        *,
        max_widths: Optional[list[int]] = None,
        row_divider: bool = False,
    ) -> str:
        normalised_rows = [
            ["" if cell is None else str(cell) for cell in row] for row in rows
        ]
        widths = [len(header) for header in headers]
        for row in normalised_rows:
            for index, cell in enumerate(row):
                widths[index] = max(widths[index], len(cell))
        if max_widths:
            widths = [min(width, max_widths[idx]) for idx, width in enumerate(widths)]

        def wrap_cell(value: str, width: int) -> list[str]:
            if not value:
                return [""]
            if width <= 0:
                return [value]
            return textwrap.wrap(
                value,
                width=width,
                break_long_words=True,
                break_on_hyphens=False,
            ) or [""]

        def format_row(row: list[str]) -> list[str]:
            wrapped_cells = [
                wrap_cell(cell, widths[idx]) for idx, cell in enumerate(row)
            ]
            height = max(len(cell_lines) for cell_lines in wrapped_cells)
            lines = []
            for line_index in range(height):
                cells = []
                for idx, cell_lines in enumerate(wrapped_cells):
                    cell_value = (
                        cell_lines[line_index] if line_index < len(cell_lines) else ""
                    )
                    cells.append(cell_value.ljust(widths[idx]))
                lines.append("| " + " | ".join(cells) + " |")
            return lines

        divider = "+-" + "-+-".join("-" * width for width in widths) + "-+"
        header_row = [AuditCog._truncate_cell(header, widths[idx]) for idx, header in enumerate(headers)]
        lines = [divider, format_row(header_row)[0], divider]
        for row in normalised_rows:
            lines.extend(format_row(row))
            if row_divider:
                lines.append(divider)
        if not row_divider:
            lines.append(divider)
        return "\n".join(lines)

    @staticmethod
    def _summarise_gw2_payload(payload: dict[str, Any]) -> str:
        ignore = {"id", "time", "type", "user"}
        parts = []
        for key, value in payload.items():
            if key in ignore:
                continue
            if isinstance(value, (dict, list)):
                formatted = json.dumps(value, sort_keys=True)
            else:
                formatted = str(value)
            parts.append(f"{key}={formatted}")
        return ", ".join(parts) if parts else "No extra details"



    def get_config_status(self, guild_id: int) -> ConfigStatus:
        config = self.bot.get_config(guild_id)
        fields = []
        if config.audit_channel_id:
            fields.append(StatusField(
                label="Audit Channel",
                value=f"<#{config.audit_channel_id}>",
                state="ok",
            ))
        else:
            fields.append(StatusField(
                label="Audit Channel",
                value="Not configured — use /audit setup channel",
                state="missing",
            ))
        if config.audit_gw2_guild_id:
            fields.append(StatusField(
                label="GW2 Guild",
                value=config.audit_gw2_guild_id,
                state="ok",
            ))
        else:
            fields.append(StatusField(
                label="GW2 Guild",
                value="Not configured — use /audit setup guild",
                state="missing",
            ))
        blacklist = config.audit_channel_blacklist
        if isinstance(blacklist, list) and blacklist:
            fields.append(StatusField(
                label="Blacklisted Channels",
                value=", ".join(f"<#{cid}>" for cid in blacklist),
                state="ok",
            ))
        return ConfigStatus(
            title="Audit Logging",
            fields=fields,
            setup_command="/audit setup channel",
        )


async def setup(bot: AxiToolsBot) -> None:
    await bot.add_cog(AuditCog(bot))
