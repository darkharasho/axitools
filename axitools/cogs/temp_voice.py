"""Join-to-create temporary voice channels.

Joining a hub voice channel creates a new voice channel next to it, copying the
hub's permissions, and moves the member into it. The channel is deleted once it
is empty. Hubs and the channels AxiTools created are kept in ``temp_voice.json``
so a restart can clean up channels that emptied while the bot was offline.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Iterable, Optional

import discord
from discord import app_commands
from discord.ext import commands

LOGGER = logging.getLogger(__name__)

DEFAULT_NAME = "#{n} - voice"
DEFAULT_USER_LIMIT = 99
DEFAULT_BITRATE = 96_000
NAME_LIMIT = 100
REASON = "AxiTools temporary voice channel"


def next_number(taken: Iterable[int]) -> int:
    """Lowest positive number not in ``taken``."""
    used = set(taken)
    n = 1
    while n in used:
        n += 1
    return n


def render_name(template: str, n: int) -> str:
    return template.replace("{n}", str(n))[:NAME_LIMIT]


def _copy_overwrites(channel) -> dict:
    return {target: discord.PermissionOverwrite.from_pair(*ow.pair())
            for target, ow in channel.overwrites.items()}


@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
class TempVoiceCog(commands.GroupCog, name="tempvoice",
                   group_description="Join-to-create temporary voice channels.",
                   group_extras={"category": "Server Setup"}):
    def __init__(self, bot) -> None:
        self.bot = bot
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def cog_load(self) -> None:
        if self.bot.is_ready():
            asyncio.create_task(self.sweep_all())

    # -- storage helpers -------------------------------------------------

    def _data(self, guild_id: int) -> dict:
        return self.bot.storage.get_temp_voice(guild_id)

    def _save(self, guild_id: int, data: dict) -> None:
        self.bot.storage.save_temp_voice(guild_id, data)

    @staticmethod
    def _hub(data: dict, channel_id: int) -> Optional[dict]:
        return next((h for h in data["hubs"] if h.get("hub_id") == channel_id), None)

    # -- core behaviour --------------------------------------------------

    async def spawn(self, member: discord.Member, hub_channel, hub: dict) -> None:
        """Create a temp channel for ``member`` from ``hub_channel`` and move them into it."""
        guild = member.guild
        async with self._locks[guild.id]:
            data = self._data(guild.id)
            taken = [c.get("n") for cid, c in data["channels"].items()
                     if c.get("hub_id") == hub["hub_id"] and guild.get_channel(int(cid))]
            n = next_number(t for t in taken if isinstance(t, int))
            overwrites = _copy_overwrites(hub_channel)
            for role_id in hub.get("connect_role_ids", []):
                role = guild.get_role(role_id)
                if role is None:
                    continue
                ow = overwrites.get(role) or discord.PermissionOverwrite()
                ow.connect = True
                overwrites[role] = ow
            overwrites[member] = discord.PermissionOverwrite(view_channel=True, connect=True)
            bitrate = int(min(hub.get("bitrate", DEFAULT_BITRATE), guild.bitrate_limit))
            try:
                channel = await guild.create_voice_channel(
                    render_name(hub.get("name", DEFAULT_NAME), n),
                    category=hub_channel.category, overwrites=overwrites, bitrate=bitrate,
                    user_limit=hub.get("user_limit", DEFAULT_USER_LIMIT), reason=REASON)
            except discord.HTTPException:
                LOGGER.exception("could not create temp voice channel in guild %s", guild.id)
                return
            data["channels"][str(channel.id)] = {"hub_id": hub["hub_id"], "n": n,
                                                 "owner_id": member.id}
            self._save(guild.id, data)
        try:
            await member.move_to(channel, reason=REASON)
        except discord.HTTPException:
            # Usually the member left voice before the channel existed. Only clean up
            # here: after a successful move the member cache may not show them yet.
            LOGGER.info("member %s left before being moved; removing %s", member.id, channel.id)
            await self.remove_if_empty(channel)

    async def remove_if_empty(self, channel) -> None:
        guild = channel.guild
        async with self._locks[guild.id]:
            data = self._data(guild.id)
            if str(channel.id) not in data["channels"]:
                return
            if channel.members:
                return
            try:
                await channel.delete(reason=REASON)
            except discord.NotFound:
                pass
            except discord.HTTPException:
                LOGGER.exception("could not delete temp voice channel %s", channel.id)
                return
            data["channels"].pop(str(channel.id), None)
            self._save(guild.id, data)

    async def sweep(self, guild: discord.Guild) -> None:
        """Forget vanished temp channels, delete empty ones, serve members waiting in hubs."""
        data = self._data(guild.id)
        if not data["hubs"] and not data["channels"]:
            return
        async with self._locks[guild.id]:
            data = self._data(guild.id)
            gone = [cid for cid in data["channels"] if guild.get_channel(int(cid)) is None]
            if gone:
                for cid in gone:
                    data["channels"].pop(cid)
                self._save(guild.id, data)
        for cid in list(data["channels"]):
            channel = guild.get_channel(int(cid))
            if channel is not None and not channel.members:
                await self.remove_if_empty(channel)
        for hub in data["hubs"]:
            hub_channel = guild.get_channel(hub["hub_id"])
            if hub_channel is None:
                continue
            for member in list(hub_channel.members):
                await self.spawn(member, hub_channel, hub)

    async def sweep_all(self) -> None:
        for guild_id in self.bot.storage.temp_voice_guild_ids():
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await self.sweep(guild)
            except Exception:
                LOGGER.exception("temp voice sweep failed for guild %s", guild_id)

    # -- events ----------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.sweep_all()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after) -> None:
        if before.channel == after.channel:
            return
        try:
            if after.channel is not None:
                hub = self._hub(self._data(member.guild.id), after.channel.id)
                if hub is not None:
                    await self.spawn(member, after.channel, hub)
            if before.channel is not None and not before.channel.members:
                if str(before.channel.id) in self._data(member.guild.id)["channels"]:
                    await self.remove_if_empty(before.channel)
        except Exception:
            LOGGER.exception("temp voice handling failed in guild %s", member.guild.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel) -> None:
        guild_id = channel.guild.id
        async with self._locks[guild_id]:
            data = self._data(guild_id)
            changed = data["channels"].pop(str(channel.id), None) is not None
            if self._hub(data, channel.id):
                data["hubs"] = [h for h in data["hubs"] if h.get("hub_id") != channel.id]
                LOGGER.info("hub %s deleted; removed from temp voice config", channel.id)
                changed = True
            if changed:
                self._save(guild_id, data)

    # -- commands --------------------------------------------------------

    async def _update_hub(self, interaction: discord.Interaction, hub_channel, change) -> None:
        guild_id = interaction.guild.id
        async with self._locks[guild_id]:
            data = self._data(guild_id)
            hub = self._hub(data, hub_channel.id)
            if hub is None:
                await interaction.response.send_message(
                    f"{hub_channel.mention} is not a temp voice hub.", ephemeral=True)
                return
            message = change(hub)
            self._save(guild_id, data)
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(name="add", description="Make a voice channel a join-to-create hub.")
    @app_commands.describe(
        hub="Voice channel members join to get their own channel.",
        name="Name for new channels; {n} becomes the channel number.",
        user_limit="User limit for new channels (0 = no limit).",
        bitrate_kbps="Audio bitrate for new channels, in kbps.")
    async def add(self, interaction: discord.Interaction, hub: discord.VoiceChannel,
                  name: str = DEFAULT_NAME,
                  user_limit: app_commands.Range[int, 0, 99] = DEFAULT_USER_LIMIT,
                  bitrate_kbps: app_commands.Range[int, 8, 384] = DEFAULT_BITRATE // 1000) -> None:
        name = name.strip()
        if not name:
            await interaction.response.send_message("Name can't be empty.", ephemeral=True)
            return
        guild_id = interaction.guild.id
        async with self._locks[guild_id]:
            data = self._data(guild_id)
            if str(hub.id) in data["channels"]:
                await interaction.response.send_message(
                    "That is a temporary channel; pick a permanent voice channel.", ephemeral=True)
                return
            existing = self._hub(data, hub.id)
            entry = {"hub_id": hub.id, "name": name, "user_limit": user_limit,
                     "bitrate": bitrate_kbps * 1000,
                     "connect_role_ids": existing.get("connect_role_ids", []) if existing else []}
            data["hubs"] = [h for h in data["hubs"] if h.get("hub_id") != hub.id] + [entry]
            self._save(guild_id, data)
        verb = "Updated" if existing else "Added"
        await interaction.response.send_message(
            f"{verb} hub {hub.mention}. New channels: `{render_name(name, 1)}`, "
            f"limit {user_limit or 'none'}, {bitrate_kbps} kbps.", ephemeral=True)

    @app_commands.command(name="remove", description="Stop a voice channel being a hub.")
    @app_commands.describe(hub="Hub voice channel.")
    async def remove(self, interaction: discord.Interaction, hub: discord.VoiceChannel) -> None:
        guild_id = interaction.guild.id
        async with self._locks[guild_id]:
            data = self._data(guild_id)
            found = self._hub(data, hub.id) is not None
            if found:
                data["hubs"] = [h for h in data["hubs"] if h.get("hub_id") != hub.id]
                self._save(guild_id, data)
        await interaction.response.send_message(
            f"Removed hub {hub.mention}. Existing temp channels are still cleaned up when empty."
            if found else f"{hub.mention} is not a temp voice hub.", ephemeral=True)

    @app_commands.command(name="allow", description="Let a role connect to a hub's new channels.")
    @app_commands.describe(hub="Hub voice channel.", role="Role to allow.")
    async def allow(self, interaction: discord.Interaction, hub: discord.VoiceChannel,
                    role: discord.Role) -> None:
        def change(entry):
            ids = entry.setdefault("connect_role_ids", [])
            if role.id not in ids:
                ids.append(role.id)
            return f"{role.mention} can connect to new channels from {hub.mention}."
        await self._update_hub(interaction, hub, change)

    @app_commands.command(name="disallow", description="Remove a role added with /tempvoice allow.")
    @app_commands.describe(hub="Hub voice channel.", role="Role to remove.")
    async def disallow(self, interaction: discord.Interaction, hub: discord.VoiceChannel,
                       role: discord.Role) -> None:
        def change(entry):
            ids = entry.setdefault("connect_role_ids", [])
            if role.id in ids:
                ids.remove(role.id)
            return f"{role.mention} no longer gets extra access from {hub.mention}."
        await self._update_hub(interaction, hub, change)

    @app_commands.command(name="list", description="Show join-to-create hubs.")
    async def list_hubs(self, interaction: discord.Interaction) -> None:
        data = self._data(interaction.guild.id)
        if not data["hubs"]:
            await interaction.response.send_message("No temp voice hubs yet. Add one with `/tempvoice add`.",
                                                    ephemeral=True)
            return
        lines = []
        for h in data["hubs"]:
            live = sum(1 for c in data["channels"].values() if c.get("hub_id") == h["hub_id"])
            roles = ", ".join(f"<@&{r}>" for r in h.get("connect_role_ids", [])) or "none"
            lines.append(f"<#{h['hub_id']}> → `{h.get('name', DEFAULT_NAME)}`, limit "
                         f"{h.get('user_limit', DEFAULT_USER_LIMIT) or 'none'}, "
                         f"{h.get('bitrate', DEFAULT_BITRATE) // 1000} kbps, extra roles: {roles}, "
                         f"{live} open now")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot) -> None:  # pragma: no cover - discord.py lifecycle
    await bot.add_cog(TempVoiceCog(bot))
