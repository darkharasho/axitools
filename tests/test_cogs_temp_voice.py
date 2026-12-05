from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.cogs.temp_voice import TempVoiceCog, next_number, render_name
from axitools.storage import StorageManager


G = 42
HUB = 100
CATEGORY = SimpleNamespace(id=5, name="DEFI")


class FakeRole:
    def __init__(self, rid):
        self.id = rid
        self.mention = f"<@&{rid}>"

    def __hash__(self):
        return hash(("role", self.id))

    def __eq__(self, other):
        return isinstance(other, FakeRole) and other.id == self.id


class FakeChannel:
    def __init__(self, guild, cid, name, overwrites=None, category=CATEGORY):
        self.guild, self.id, self.name = guild, cid, name
        self.overwrites = overwrites or {}
        self.category = category
        self.members = []
        self.mention = f"<#{cid}>"
        self.deleted = False

    async def delete(self, reason=None):
        self.deleted = True
        self.guild.channels.pop(self.id, None)


class FakeMember:
    def __init__(self, guild, mid):
        self.guild, self.id = guild, mid
        self.channel = None
        self.fail_move = False

    def __hash__(self):
        return hash(("member", self.id))

    def __eq__(self, other):
        return isinstance(other, FakeMember) and other.id == self.id

    def join(self, channel):
        if self.channel:
            self.channel.members.remove(self)
        self.channel = channel
        if channel:
            channel.members.append(self)

    async def move_to(self, channel, reason=None):
        if self.fail_move:
            raise discord.HTTPException(MagicMock(status=400), "not connected")
        self.join(channel)


class FakeGuild:
    def __init__(self, bitrate_limit=384000.0):
        self.id = G
        self.bitrate_limit = bitrate_limit
        self.channels = {}
        self.roles = {}
        self.created = []
        self._next = 1000

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_role(self, rid):
        return self.roles.get(rid)

    def add_channel(self, cid, name, **kw):
        ch = FakeChannel(self, cid, name, **kw)
        self.channels[cid] = ch
        return ch

    async def create_voice_channel(self, name, **kw):
        self._next += 1
        ch = self.add_channel(self._next, name, overwrites=kw["overwrites"], category=kw["category"])
        self.created.append((name, kw))
        return ch


@pytest.fixture
def env(tmp_path):
    guild = FakeGuild()
    everyone, defi, leader = FakeRole(1), FakeRole(2), FakeRole(3)
    guild.roles = {r.id: r for r in (everyone, defi, leader)}
    hub_channel = guild.add_channel(HUB, "hub - Join to create", overwrites={
        everyone: discord.PermissionOverwrite(view_channel=False),
        defi: discord.PermissionOverwrite(view_channel=True, connect=True),
    })
    storage = StorageManager(tmp_path)
    hub = {"hub_id": HUB, "name": "#{n} - defi・voice", "user_limit": 99, "bitrate": 96000,
           "connect_role_ids": [leader.id]}
    storage.save_temp_voice(G, {"hubs": [hub], "channels": {}})
    bot = MagicMock()
    bot.storage = storage
    bot.get_guild = lambda gid: guild if gid == G else None
    bot.is_ready = lambda: False
    cog = TempVoiceCog(bot)
    return SimpleNamespace(guild=guild, hub_channel=hub_channel, hub=hub, storage=storage,
                           cog=cog, everyone=everyone, defi=defi, leader=leader)


def state(channel):
    return SimpleNamespace(channel=channel)


def test_next_number_and_render_name():
    assert next_number([]) == 1
    assert next_number([1, 2, 4]) == 3
    assert render_name("#{n} - defi・voice", 2) == "#2 - defi・voice"
    assert len(render_name("x" * 200, 1)) == 100


@pytest.mark.asyncio
async def test_spawn_creates_channel_like_mee6_and_moves_member(env):
    member = FakeMember(env.guild, 7)
    member.join(env.hub_channel)
    await env.cog.spawn(member, env.hub_channel, env.hub)

    name, kw = env.guild.created[0]
    assert name == "#1 - defi・voice"
    assert kw["category"] is CATEGORY and kw["bitrate"] == 96000 and kw["user_limit"] == 99
    ow = kw["overwrites"]
    assert ow[env.everyone].view_channel is False
    assert ow[env.defi].connect is True
    assert ow[env.leader].connect is True
    assert ow[member].view_channel is True and ow[member].connect is True
    new = member.channel
    assert new.name == "#1 - defi・voice"
    assert env.storage.get_temp_voice(G)["channels"] == {
        str(new.id): {"hub_id": HUB, "n": 1, "owner_id": 7}}
    # the hub's own overwrites are not modified
    assert env.leader not in env.hub_channel.overwrites


@pytest.mark.asyncio
async def test_spawn_clamps_bitrate_to_guild_limit(env):
    env.guild.bitrate_limit = 64000.0
    member = FakeMember(env.guild, 7)
    member.join(env.hub_channel)
    await env.cog.spawn(member, env.hub_channel, env.hub)
    assert env.guild.created[0][1]["bitrate"] == 64000


@pytest.mark.asyncio
async def test_numbers_reuse_lowest_free_slot(env):
    a, b, c = (FakeMember(env.guild, i) for i in (7, 8, 9))
    for m in (a, b, c):
        m.join(env.hub_channel)
        await env.cog.spawn(m, env.hub_channel, env.hub)
    assert [m.channel.name for m in (a, b, c)] == [
        "#1 - defi・voice", "#2 - defi・voice", "#3 - defi・voice"]
    old = b.channel
    b.join(None)
    await env.cog.on_voice_state_update(b, state(old), state(None))
    assert old.deleted
    d = FakeMember(env.guild, 10)
    d.join(env.hub_channel)
    await env.cog.spawn(d, env.hub_channel, env.hub)
    assert d.channel.name == "#2 - defi・voice"


@pytest.mark.asyncio
async def test_vanished_channel_frees_its_number(env):
    env.storage.save_temp_voice(G, {"hubs": [env.hub], "channels": {
        "555": {"hub_id": HUB, "n": 1, "owner_id": 1}}})
    member = FakeMember(env.guild, 7)
    member.join(env.hub_channel)
    await env.cog.spawn(member, env.hub_channel, env.hub)
    assert member.channel.name == "#1 - defi・voice"


@pytest.mark.asyncio
async def test_failed_move_deletes_new_channel(env):
    member = FakeMember(env.guild, 7)
    member.fail_move = True
    await env.cog.spawn(member, env.hub_channel, env.hub)
    created = env.guild._next
    assert created not in env.guild.channels
    assert env.storage.get_temp_voice(G)["channels"] == {}


@pytest.mark.asyncio
async def test_successful_move_keeps_channel_even_if_cache_lags(env):
    member = FakeMember(env.guild, 7)

    async def move_without_cache_update(channel, reason=None):
        member.moved_to = channel  # gateway update not processed yet

    member.move_to = move_without_cache_update
    await env.cog.spawn(member, env.hub_channel, env.hub)
    new = member.moved_to
    assert not new.deleted and new.id in env.guild.channels
    assert str(new.id) in env.storage.get_temp_voice(G)["channels"]


@pytest.mark.asyncio
async def test_joining_hub_via_event_spawns(env):
    member = FakeMember(env.guild, 7)
    member.join(env.hub_channel)
    await env.cog.on_voice_state_update(member, state(None), state(env.hub_channel))
    assert member.channel is not env.hub_channel
    assert len(env.guild.created) == 1


@pytest.mark.asyncio
async def test_leaving_keeps_channel_while_others_remain(env):
    a, b = FakeMember(env.guild, 7), FakeMember(env.guild, 8)
    a.join(env.hub_channel)
    await env.cog.spawn(a, env.hub_channel, env.hub)
    temp = a.channel
    b.join(temp)
    a.join(None)
    await env.cog.on_voice_state_update(a, state(temp), state(None))
    assert not temp.deleted
    b.join(None)
    await env.cog.on_voice_state_update(b, state(temp), state(None))
    assert temp.deleted
    assert env.storage.get_temp_voice(G)["channels"] == {}


@pytest.mark.asyncio
async def test_leaving_permanent_channel_never_deletes(env):
    perm = env.guild.add_channel(300, "LEADER voice")
    member = FakeMember(env.guild, 7)
    member.join(perm)
    member.join(None)
    await env.cog.on_voice_state_update(member, state(perm), state(None))
    assert not perm.deleted
    env.hub_channel.members.clear()
    await env.cog.on_voice_state_update(member, state(env.hub_channel), state(None))
    assert not env.hub_channel.deleted


@pytest.mark.asyncio
async def test_sweep_cleans_up_after_restart(env):
    empty = env.guild.add_channel(201, "#1 - defi・voice")
    busy = env.guild.add_channel(202, "#2 - defi・voice")
    FakeMember(env.guild, 8).join(busy)
    waiting = FakeMember(env.guild, 9)
    waiting.join(env.hub_channel)
    env.storage.save_temp_voice(G, {"hubs": [env.hub], "channels": {
        "201": {"hub_id": HUB, "n": 1, "owner_id": 1},
        "202": {"hub_id": HUB, "n": 2, "owner_id": 2},
        "203": {"hub_id": HUB, "n": 3, "owner_id": 3},
    }})
    await env.cog.sweep_all()
    channels = env.storage.get_temp_voice(G)["channels"]
    assert empty.deleted and not busy.deleted
    assert "201" not in channels and "203" not in channels and "202" in channels
    assert waiting.channel.name == "#1 - defi・voice"


@pytest.mark.asyncio
async def test_channel_delete_event_forgets_temp_and_hub(env):
    env.storage.save_temp_voice(G, {"hubs": [env.hub], "channels": {
        "201": {"hub_id": HUB, "n": 1, "owner_id": 1}}})
    await env.cog.on_guild_channel_delete(SimpleNamespace(id=201, guild=env.guild))
    assert env.storage.get_temp_voice(G)["channels"] == {}
    await env.cog.on_guild_channel_delete(SimpleNamespace(id=HUB, guild=env.guild))
    assert env.storage.get_temp_voice(G)["hubs"] == []


def interaction(guild):
    return SimpleNamespace(guild=guild, response=SimpleNamespace(send_message=AsyncMock()))


@pytest.mark.asyncio
async def test_add_remove_allow_disallow_commands(env):
    env.storage.save_temp_voice(G, {"hubs": [], "channels": {}})
    pub = env.guild.add_channel(101, "PUBLIC hub")
    i = interaction(env.guild)
    await env.cog.add.callback(env.cog, i, pub, "#{n} - open・voice", 99, 96)
    assert "#1 - open・voice" in i.response.send_message.call_args.args[0]
    hubs = env.storage.get_temp_voice(G)["hubs"]
    assert hubs == [{"hub_id": 101, "name": "#{n} - open・voice", "user_limit": 99,
                     "bitrate": 96000, "connect_role_ids": []}]

    await env.cog.allow.callback(env.cog, interaction(env.guild), pub, env.leader)
    await env.cog.allow.callback(env.cog, interaction(env.guild), pub, env.leader)
    assert env.storage.get_temp_voice(G)["hubs"][0]["connect_role_ids"] == [3]

    # re-adding keeps the allowed roles
    await env.cog.add.callback(env.cog, interaction(env.guild), pub, "#{n} - open", 10, 64)
    hub = env.storage.get_temp_voice(G)["hubs"][0]
    assert hub["connect_role_ids"] == [3] and hub["user_limit"] == 10 and hub["bitrate"] == 64000

    await env.cog.disallow.callback(env.cog, interaction(env.guild), pub, env.leader)
    assert env.storage.get_temp_voice(G)["hubs"][0]["connect_role_ids"] == []

    i = interaction(env.guild)
    await env.cog.list_hubs.callback(env.cog, i)
    assert "<#101>" in i.response.send_message.call_args.args[0]

    await env.cog.remove.callback(env.cog, interaction(env.guild), pub)
    assert env.storage.get_temp_voice(G)["hubs"] == []


@pytest.mark.asyncio
async def test_add_rejects_temp_channel_and_blank_name(env):
    env.storage.save_temp_voice(G, {"hubs": [env.hub], "channels": {
        "201": {"hub_id": HUB, "n": 1, "owner_id": 1}}})
    temp = env.guild.add_channel(201, "#1 - defi・voice")
    i = interaction(env.guild)
    await env.cog.add.callback(env.cog, i, temp, "#{n}", 99, 96)
    assert "temporary channel" in i.response.send_message.call_args.args[0]
    i = interaction(env.guild)
    await env.cog.add.callback(env.cog, i, env.hub_channel, "   ", 99, 96)
    assert "empty" in i.response.send_message.call_args.args[0]
    assert len(env.storage.get_temp_voice(G)["hubs"]) == 1


@pytest.mark.asyncio
async def test_allow_on_non_hub_says_so(env):
    other = env.guild.add_channel(300, "LEADER voice")
    i = interaction(env.guild)
    await env.cog.allow.callback(env.cog, i, other, env.leader)
    assert "not a temp voice hub" in i.response.send_message.call_args.args[0]


@pytest.mark.asyncio
async def test_group_requires_manage_channels_and_guild(env):
    group = env.cog.app_command
    assert group.name == "tempvoice"
    assert group.default_permissions.manage_channels
    assert group.guild_only
    assert group.extras.get("category") == "Server Setup"


def test_storage_tolerates_bad_file(tmp_path):
    s = StorageManager(tmp_path)
    assert s.get_temp_voice(1) == {"hubs": [], "channels": {}}
    (tmp_path / "guild_1" / "temp_voice.json").write_text('["nope"]')
    assert s.get_temp_voice(1) == {"hubs": [], "channels": {}}
    s.save_temp_voice(2, {"hubs": [{"hub_id": 1}], "channels": {"9": {"n": 1}}})
    assert s.get_temp_voice(2)["channels"] == {"9": {"n": 1}}
    assert sorted(s.temp_voice_guild_ids()) == [1, 2]
