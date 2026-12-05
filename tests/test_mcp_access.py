from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.mcp.access import (
    UNAVAILABLE,
    AccessDenied,
    manageable_guilds,
    require_manager,
    user_blocked,
)
from axitools.remote_config import RemoteConfig, hash_identity

USER = 123456789012345678
GID = 223456789012345678
GID2 = 323456789012345678
GID3 = 423456789012345678

pytestmark = pytest.mark.asyncio


def make_member(manage=True):
    m = MagicMock()
    m.guild_permissions.manage_guild = manage
    return m


def make_guild(gid, member=None, name="G", icon=None):
    g = MagicMock()
    g.id = gid
    g.name = name
    g.icon = icon
    g.get_member = MagicMock(return_value=member)
    g.fetch_member = AsyncMock()
    return g


def make_bot(*guilds, denied=()):
    bot = MagicMock()
    bot.guilds = list(guilds)
    bot.get_guild = lambda gid: next((g for g in guilds if g.id == gid), None)
    bot.remote_config = RemoteConfig(None)
    bot.remote_config.set_denylist([hash_identity(k, v) for k, v in denied])
    return bot


async def test_manager_passes():
    member = make_member()
    guild = make_guild(GID, member)
    g, m = await require_manager(make_bot(guild), USER, GID)
    assert g is guild and m is member


async def test_accepts_string_guild_id():
    guild = make_guild(GID, make_member())
    g, _ = await require_manager(make_bot(guild), USER, str(GID))
    assert g is guild


async def test_no_manage_guild_denied():
    bot = make_bot(make_guild(GID, make_member(False)))
    with pytest.raises(AccessDenied):
        await require_manager(bot, USER, GID)


async def test_permission_lost_between_calls():
    member = make_member()
    bot = make_bot(make_guild(GID, member))
    await require_manager(bot, USER, GID)
    member.guild_permissions.manage_guild = False
    with pytest.raises(AccessDenied):
        await require_manager(bot, USER, GID)


async def test_bot_not_in_guild_denied():
    with pytest.raises(AccessDenied):
        await require_manager(make_bot(), USER, GID)


async def test_non_numeric_guild_denied():
    bot = make_bot(make_guild(GID, make_member()))
    for bad in ("abc", "12a", "", "-5"):
        with pytest.raises(AccessDenied):
            await require_manager(bot, USER, bad)


async def test_fetch_member_fallback():
    guild = make_guild(GID, None)
    guild.fetch_member = AsyncMock(return_value=make_member())
    g, _ = await require_manager(make_bot(guild), USER, GID)
    assert g is guild
    guild.fetch_member.assert_awaited_once_with(USER)


@pytest.mark.parametrize("exc_type", [discord.NotFound, discord.HTTPException])
async def test_fetch_member_errors_denied(exc_type):
    guild = make_guild(GID, None)
    resp = MagicMock()
    resp.status = 404
    guild.fetch_member = AsyncMock(side_effect=exc_type(resp, "x"))
    with pytest.raises(AccessDenied):
        await require_manager(make_bot(guild), USER, GID)


async def test_fetch_member_notfound_denied():
    guild = make_guild(GID, None)
    resp = MagicMock()
    resp.status = 404
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(resp, "gone"))
    with pytest.raises(AccessDenied):
        await require_manager(make_bot(guild), USER, GID)


async def test_denylisted_user_denied():
    bot = make_bot(make_guild(GID, make_member()), denied=[("discord_user", str(USER))])
    assert user_blocked(bot, USER)
    with pytest.raises(AccessDenied):
        await require_manager(bot, USER, GID)


async def test_denylisted_server_denied():
    bot = make_bot(make_guild(GID, make_member()), denied=[("discord_server", str(GID))])
    assert not user_blocked(bot, USER)
    with pytest.raises(AccessDenied):
        await require_manager(bot, USER, GID)


async def test_user_blocked_without_policy():
    assert user_blocked(MagicMock(), USER) is False


async def test_all_denials_same_message():
    resp = MagicMock()
    resp.status = 404
    nf = make_guild(GID3, None)
    nf.fetch_member = AsyncMock(side_effect=discord.NotFound(resp, "x"))
    bot = make_bot(
        make_guild(GID, make_member(False)),
        make_guild(GID2, make_member()),
        nf,
        denied=[("discord_server", str(GID2))],
    )
    cases = [GID, GID2, GID3, 999999999999999999, "abc"]
    for gid in cases:
        with pytest.raises(AccessDenied) as ei:
            await require_manager(bot, USER, gid)
        assert str(ei.value) == UNAVAILABLE == "Unavailable."
    assert str(AccessDenied("secret detail")) == UNAVAILABLE


async def test_manageable_guilds_filters():
    icon = MagicMock()
    icon.url = "https://cdn/icon.png"
    ok = make_guild(GID, make_member(), name="Mine", icon=icon)
    nomanage = make_guild(GID2, make_member(False))
    banned = make_guild(GID3, make_member())
    bot = make_bot(ok, nomanage, banned, denied=[("discord_server", str(GID3))])
    result = await manageable_guilds(bot, USER)
    assert result == [{"id": str(GID), "name": "Mine", "icon": "https://cdn/icon.png"}]
    for g in (ok, nomanage, banned):
        g.fetch_member.assert_not_called()


async def test_manageable_guilds_no_icon_and_no_fetch():
    uncached = make_guild(GID, None)
    noicon = make_guild(GID2, make_member())
    result = await manageable_guilds(make_bot(uncached, noicon), USER)
    assert result == [{"id": str(GID2), "name": "G", "icon": None}]
    uncached.fetch_member.assert_not_called()
