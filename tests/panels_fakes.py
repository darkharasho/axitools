"""Shared fakes and fixtures for the panel tests."""
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.panels.assets import AssetStore
from axitools.panels.service import PanelService, actor_id
from axitools.storage import StorageManager

G, CH, CH2, MSG, MSG2 = 111, 222, 333, 444, 555
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
PNG2 = b"\x89PNG\r\n\x1a\n" + b"1" * 32


def perms(**overrides):
    values = {"send_messages": True, "embed_links": True, "attach_files": True}
    values.update(overrides)
    return discord.Permissions(**values)


def _message(mid):
    m = MagicMock()
    m.id = mid
    m.edit = AsyncMock()
    m.delete = AsyncMock()
    return m


def _channel(cid, message):
    c = MagicMock()
    c.id = cid
    c.send = AsyncMock(return_value=message)
    c.fetch_message = AsyncMock(return_value=message)
    c.permissions_for.return_value = perms()
    return c


@pytest.fixture
def message():
    return _message(MSG)


@pytest.fixture
def other_message():
    return _message(MSG2)


@pytest.fixture
def channel(message):
    return _channel(CH, message)


@pytest.fixture
def other_channel(other_message):
    return _channel(CH2, other_message)


@pytest.fixture
def bot(tmp_path, channel, other_channel):
    b = MagicMock()
    b.storage = StorageManager(tmp_path)
    guild = MagicMock()
    guild.id = G
    guild.get_channel_or_thread.side_effect = {CH: channel, CH2: other_channel}.get
    b.get_guild.side_effect = lambda gid: guild if gid == G else None
    return b


@pytest.fixture
def svc(bot):
    actor_id.set(0)
    return PanelService(bot)


def _store(bot):
    return AssetStore(bot.storage.panel_assets_dir(G))
