"""Live access check shared by every server-scoped MCP tool.

Every refusal raises AccessDenied with the same message so a caller can't
tell which check failed.
"""
from __future__ import annotations

import discord

from axitools.remote_config import policy_for

UNAVAILABLE = "Unavailable."


class AccessDenied(Exception):
    def __init__(self, *_args: object) -> None:
        super().__init__(UNAVAILABLE)

    def __str__(self) -> str:
        return UNAVAILABLE


def user_blocked(bot, user_id: int) -> bool:
    policy = policy_for(bot)
    return bool(policy and policy.is_blocked("discord_user", str(user_id)))


def _check_guild(bot, user_id: int, guild_id) -> tuple[int, discord.Guild]:
    gid_text = str(guild_id)
    if not (gid_text.isascii() and gid_text.isdigit()):
        raise AccessDenied()
    policy = policy_for(bot)
    if policy and (
        policy.is_blocked("discord_user", str(user_id))
        or policy.is_blocked("discord_server", gid_text)
    ):
        raise AccessDenied()
    guild = bot.get_guild(int(gid_text))
    if guild is None:
        raise AccessDenied()
    return int(gid_text), guild


def _check_member(member) -> None:
    if member is None or not member.guild_permissions.manage_guild:
        raise AccessDenied()


async def require_manager(bot, user_id: int, guild_id: int | str):
    _, guild = _check_guild(bot, user_id, guild_id)
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            raise AccessDenied() from None
    _check_member(member)
    return guild, member


async def manageable_guilds(bot, user_id: int) -> list[dict]:
    """Guilds the user manages, from cache only (no API calls)."""
    result = []
    for guild in list(bot.guilds):
        try:
            _, g = _check_guild(bot, user_id, guild.id)
            _check_member(g.get_member(user_id))
        except AccessDenied:
            continue
        result.append({
            "id": str(g.id),
            "name": g.name,
            "icon": str(g.icon.url) if g.icon else None,
        })
    return result
