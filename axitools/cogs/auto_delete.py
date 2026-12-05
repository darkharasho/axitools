"""Auto-delete channels.

Messages members post in an auto-delete channel are removed at once, so a
verify channel stays clean and an API key pasted as a plain message isn't left
readable. Bots and members with Manage Messages are not affected. The member
gets a short reply that removes itself.
"""
from __future__ import annotations

import logging
import time
from typing import Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands

LOGGER = logging.getLogger(__name__)

DEFAULT_HINT = "messages in this channel are removed automatically."
HINT_SECONDS = 10
HINT_COOLDOWN = 30
REASON = "AxiTools auto-delete channel"


@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
class AutoDeleteCog(commands.GroupCog, name="autodelete",
                    group_description="Channels where members' messages are removed automatically.",
                    group_extras={"category": "Server Setup"}):
    def __init__(self, bot) -> None:
        self.bot = bot
        # on_message runs for every message, so keep the config in memory.
        self._cache: Dict[int, Dict[str, dict]] = {}
        self._last_hint: Dict[tuple, float] = {}

    def _channels(self, guild_id: int) -> Dict[str, dict]:
        if guild_id not in self._cache:
            self._cache[guild_id] = self.bot.storage.get_auto_delete(guild_id)
        return self._cache[guild_id]

    def _save(self, guild_id: int, channels: Dict[str, dict]) -> None:
        self.bot.storage.save_auto_delete(guild_id, channels)
        self._cache[guild_id] = channels

    @staticmethod
    def _exempt(message: discord.Message) -> bool:
        author = message.author
        if author.bot or message.webhook_id is not None:
            return True
        perms = message.channel.permissions_for(author) if isinstance(author, discord.Member) else None
        return bool(perms and perms.manage_messages)

    def _should_hint(self, message: discord.Message, now: Optional[float] = None) -> bool:
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return False
        now = time.monotonic() if now is None else now
        key = (message.channel.id, message.author.id)
        if now - self._last_hint.get(key, float("-inf")) < HINT_COOLDOWN:
            return False
        self._last_hint[key] = now
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        config = self._channels(message.guild.id).get(str(message.channel.id))
        if config is None or self._exempt(message):
            return
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            LOGGER.exception("could not delete message in auto-delete channel %s", message.channel.id)
            return
        if not self._should_hint(message):
            return
        hint = config.get("hint") or DEFAULT_HINT
        try:
            await message.channel.send(
                f"{message.author.mention}, {hint}", delete_after=HINT_SECONDS,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        except discord.HTTPException:
            LOGGER.info("could not post auto-delete hint in channel %s", message.channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel) -> None:
        channels = dict(self._channels(channel.guild.id))
        if channels.pop(str(channel.id), None) is not None:
            self._save(channel.guild.id, channels)

    @app_commands.command(name="add", description="Remove members' messages in a channel automatically.")
    @app_commands.describe(
        channel="Text channel to keep clean.",
        hint="Reply shown to the member after their message is removed (it removes itself).")
    async def add(self, interaction: discord.Interaction, channel: discord.TextChannel,
                  hint: Optional[app_commands.Range[str, 1, 300]] = None) -> None:
        me = channel.guild.me
        if me is not None and not channel.permissions_for(me).manage_messages:
            await interaction.response.send_message(
                f"I need Manage Messages in {channel.mention} to remove messages there.", ephemeral=True)
            return
        channels = dict(self._channels(interaction.guild.id))
        hint = hint.strip() if hint else None
        channels[str(channel.id)] = {"hint": hint or None}
        self._save(interaction.guild.id, channels)
        await interaction.response.send_message(
            f"Members' messages in {channel.mention} are now removed automatically. "
            f"Reply: \"@member, {hint or DEFAULT_HINT}\"", ephemeral=True)

    @app_commands.command(name="remove", description="Stop removing messages in a channel.")
    @app_commands.describe(channel="Auto-delete channel.")
    async def remove(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        channels = dict(self._channels(interaction.guild.id))
        found = channels.pop(str(channel.id), None) is not None
        if found:
            self._save(interaction.guild.id, channels)
        await interaction.response.send_message(
            f"Messages in {channel.mention} are no longer removed." if found
            else f"{channel.mention} is not an auto-delete channel.", ephemeral=True)

    @app_commands.command(name="list", description="Show auto-delete channels.")
    async def list_channels(self, interaction: discord.Interaction) -> None:
        channels = self._channels(interaction.guild.id)
        if not channels:
            await interaction.response.send_message(
                "No auto-delete channels yet. Add one with `/autodelete add`.", ephemeral=True)
            return
        lines = [f"<#{cid}> → reply: \"{c.get('hint') or DEFAULT_HINT}\"" for cid, c in channels.items()]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot) -> None:  # pragma: no cover - discord.py lifecycle
    await bot.add_cog(AutoDeleteCog(bot))
