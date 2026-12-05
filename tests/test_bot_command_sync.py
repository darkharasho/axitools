import asyncio
from pathlib import Path

import pytest

from axitools.bot import AxiToolsBot
from axitools.remote_config import RemoteConfig


class FakeGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id


@pytest.fixture
def bot(tmp_path: Path) -> AxiToolsBot:
    bot = AxiToolsBot(storage_root=tmp_path)
    bot.remote_config = RemoteConfig(None)
    return bot


@pytest.mark.asyncio
async def test_concurrent_guild_available_syncs_global_commands_once(bot, monkeypatch):
    calls = {"global": 0, "guild": []}

    async def fake_sync(*, guild=None):
        await asyncio.sleep(0.01)  # a slow, rate-limited PUT
        if guild is None:
            calls["global"] += 1
        else:
            calls["guild"].append(guild.id)
        return []

    monkeypatch.setattr(bot.tree, "sync", fake_sync)
    guilds = [FakeGuild(i) for i in range(1, 6)] + [FakeGuild(1)]

    await asyncio.gather(*(bot.on_guild_available(g) for g in guilds))

    assert calls["global"] == 1
    assert sorted(calls["guild"]) == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_failed_global_sync_is_retried(bot, monkeypatch):
    attempts = []

    async def flaky_sync(*, guild=None):
        if guild is None:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("boom")
        return []

    monkeypatch.setattr(bot.tree, "sync", flaky_sync)
    await bot._sync_global_commands()
    await bot._sync_global_commands()
    await bot._sync_global_commands()

    assert len(attempts) == 2
