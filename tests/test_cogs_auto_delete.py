from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.cogs.auto_delete import DEFAULT_HINT, AutoDeleteCog
from axitools.storage import StorageManager

G = 42
VERIFY = 500
OTHER = 501


class FakeChannel:
    def __init__(self, cid, guild, can_manage=True):
        self.id, self.guild = cid, guild
        self.mention = f"<#{cid}>"
        self.send = AsyncMock()
        self.mods = set()
        self.can_manage = can_manage

    def permissions_for(self, who):
        if who is self.guild.me:
            return SimpleNamespace(manage_messages=self.can_manage)
        return SimpleNamespace(manage_messages=who.id in self.mods)


def member(mid, bot=False):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.mention = mid, bot, f"<@{mid}>"
    return m


def message(channel, author, kind=discord.MessageType.default, webhook_id=None):
    msg = SimpleNamespace(guild=channel.guild, channel=channel, author=author, type=kind,
                          webhook_id=webhook_id, delete=AsyncMock())
    return msg


@pytest.fixture
def env(tmp_path):
    guild = SimpleNamespace(id=G, me=object())
    verify, other = FakeChannel(VERIFY, guild), FakeChannel(OTHER, guild)
    storage = StorageManager(tmp_path)
    storage.save_auto_delete(G, {str(VERIFY): {"hint": "use `/apikey add` to verify."}})
    bot = MagicMock()
    bot.storage = storage
    return SimpleNamespace(cog=AutoDeleteCog(bot), storage=storage, guild=guild,
                           verify=verify, other=other)


def interaction(guild):
    return SimpleNamespace(guild=guild, response=SimpleNamespace(send_message=AsyncMock()))


@pytest.mark.asyncio
async def test_member_message_is_deleted_and_member_is_told_by_dm(env):
    author = member(7)
    msg = message(env.verify, author)
    await env.cog.on_message(msg)
    msg.delete.assert_awaited_once()
    author.send.assert_awaited_once_with(
        f"Your message in <#{VERIFY}> was removed: use `/apikey add` to verify.")
    env.verify.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_closed_dms_fall_back_to_self_removing_reply(env):
    author = member(7)
    author.send.side_effect = discord.Forbidden(MagicMock(status=403), "dms closed")
    await env.cog.on_message(message(env.verify, author))
    args, kwargs = env.verify.send.call_args
    assert args[0] == "<@7>, use `/apikey add` to verify."
    assert kwargs["delete_after"] == 10


@pytest.mark.asyncio
async def test_other_channels_bots_and_webhooks_are_left_alone(env):
    msgs = [message(env.other, member(7)), message(env.verify, member(8, bot=True)),
            message(env.verify, member(9), webhook_id=123)]
    for msg in msgs:
        await env.cog.on_message(msg)
        msg.delete.assert_not_awaited()
    env.verify.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_admins_and_mods_are_deleted_too(env):
    env.verify.mods.add(10)
    msg = message(env.verify, member(10))
    await env.cog.on_message(msg)
    msg.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_hint_is_rate_limited_per_member_but_every_message_is_deleted(env):
    author = member(7)
    msgs = [message(env.verify, author) for _ in range(3)]
    for msg in msgs:
        await env.cog.on_message(msg)
        msg.delete.assert_awaited_once()
    assert author.send.await_count == 1
    other = member(8)
    await env.cog.on_message(message(env.verify, other))
    other.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_system_messages_are_deleted_without_hint(env):
    author = member(7)
    msg = message(env.verify, author, kind=discord.MessageType.pins_add)
    await env.cog.on_message(msg)
    msg.delete.assert_awaited_once()
    author.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_deleted_message_still_hints_and_failure_does_not_raise(env):
    first, second = member(7), member(8)
    msg = message(env.verify, first)
    msg.delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    await env.cog.on_message(msg)
    first.send.assert_awaited_once()

    msg = message(env.verify, second)
    msg.delete.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    await env.cog.on_message(msg)
    second.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_list_remove_commands_update_cache_and_storage(env):
    i = interaction(env.guild)
    await env.cog.add.callback(env.cog, i, env.other, "  ")
    assert env.storage.get_auto_delete(G)[str(OTHER)] == {"hint": None}
    author = member(7)
    msg = message(env.other, author)
    await env.cog.on_message(msg)
    msg.delete.assert_awaited_once()
    assert author.send.call_args.args[0] == f"Your message in <#{OTHER}> was removed: {DEFAULT_HINT}"

    i = interaction(env.guild)
    await env.cog.list_channels.callback(env.cog, i)
    text = i.response.send_message.call_args.args[0]
    assert f"<#{VERIFY}>" in text and f"<#{OTHER}>" in text

    await env.cog.remove.callback(env.cog, interaction(env.guild), env.other)
    assert str(OTHER) not in env.storage.get_auto_delete(G)
    msg = message(env.other, member(9))
    await env.cog.on_message(msg)
    msg.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_refuses_without_manage_messages(env):
    env.other.can_manage = False
    i = interaction(env.guild)
    await env.cog.add.callback(env.cog, i, env.other, None)
    assert "Manage Messages" in i.response.send_message.call_args.args[0]
    assert str(OTHER) not in env.storage.get_auto_delete(G)


@pytest.mark.asyncio
async def test_deleted_channel_is_forgotten(env):
    await env.cog.on_guild_channel_delete(env.verify)
    assert env.storage.get_auto_delete(G) == {}


def test_storage_tolerates_bad_file(tmp_path):
    s = StorageManager(tmp_path)
    assert s.get_auto_delete(1) == {}
    (tmp_path / "guild_1").mkdir(exist_ok=True)
    (tmp_path / "guild_1" / "auto_delete.json").write_text('["nope"]')
    assert s.get_auto_delete(1) == {}
