import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from panels_fakes import (  # noqa: F401  (fixtures)
    CH, CH2, G, MSG, MSG2, PNG, _channel, _message, bot, channel, message,
    other_channel, other_message, perms, svc,
)

from axitools.panels.model import PanelError
from axitools.panels.service import parse_message_link

SRC = 777
IMG = "https://cdn-longterm.mee6.xyz/b.png"


@pytest.fixture
def source_message(channel):
    m = _message(SRC)
    m.content = "# Defiance Charter"
    rich = discord.Embed(title="Tenets", description="Be kind", color=0x112233,
                         timestamp=discord.utils.utcnow())
    rich.set_image(url=IMG)
    rich.set_author(name="Defiance", icon_url="https://cdn.example.com/a.png")
    rich.set_footer(text="foot", icon_url="https://cdn.example.com/f.png")
    link = discord.Embed.from_dict({"type": "link", "title": "link", "url": "https://example.com"})
    m.embeds = [rich, link]
    row = MagicMock()
    row.children = [MagicMock()]
    m.components = [row]
    m.stickers = []
    m.attachments = []
    m.poll = None
    channel.fetch_message = AsyncMock(return_value=m)
    return m


def test_parse_message_link():
    assert parse_message_link("https://discord.com/channels/1/2/3") == (1, 2, 3)
    assert parse_message_link("https://canary.discordapp.com/channels/1/2/3") == (1, 2, 3)
    assert parse_message_link("https://ptb.discord.com/channels/1/2/3") == (1, 2, 3)
    for bad in ("https://example.com/channels/1/2/3", "https://discord.com/channels/@me/2/3", "nope", None):
        with pytest.raises(PanelError):
            parse_message_link(bad)


@pytest.mark.asyncio
async def test_import_copies_text_embeds_and_images(svc, bot, channel, source_message):
    svc._fetch = AsyncMock(return_value=PNG)
    p = await svc.import_message(G, "tenets", message_link=f"https://discord.com/channels/{G}/{CH}/{SRC}")
    assert p["content"] == "# Defiance Charter"
    assert len(p["embeds"]) == 1
    e = p["embeds"][0]
    assert "asset" in e["image"] and "asset" in e["author"]["icon"]
    assert e["footer"] == {"text": "foot"} and e["color"] == 0x112233
    assert set(e) <= {"title", "description", "color", "image", "author", "footer"}
    assert "1 non-rich embed" in p["dropped"] and "1 buttons/menus" in p["dropped"]
    source_message.delete.assert_not_called()
    channel.send.assert_awaited_once()
    assert p["channel_id"] == str(CH) and p["message_id"] == str(MSG) and p["kind"] == "custom"
    assert bot.storage.get_panels(G)[0]["name"] == "tenets"


@pytest.mark.asyncio
async def test_import_nothing_dropped_and_target_channel(svc, channel, other_channel, source_message):
    source_message.embeds = []
    source_message.components = []
    p = await svc.import_message(G, "x", channel_id=CH, message_id=SRC, target_channel_id=CH2)
    assert p["dropped"] == [] and p["channel_id"] == str(CH2)
    other_channel.send.assert_awaited_once()
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_lists_stickers_poll_attachments(svc, source_message):
    source_message.embeds = []
    source_message.components = []
    source_message.stickers = [object(), object()]
    source_message.attachments = [object()]
    source_message.poll = object()
    p = await svc.import_message(G, "x", channel_id=CH, message_id=SRC)
    assert p["dropped"] == ["2 stickers", "poll", "1 attachment"]


@pytest.mark.asyncio
async def test_import_rejects_other_guild_link(svc):
    with pytest.raises(PanelError, match="another server") as exc:
        await svc.import_message(G, "x", message_link="https://discord.com/channels/999/2/3")
    assert exc.value.status == 400


@pytest.mark.asyncio
async def test_import_needs_a_source(svc):
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "x", channel_id=CH)
    assert exc.value.status == 400


@pytest.mark.asyncio
async def test_import_invalid_name_400_before_fetch(svc, channel):
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "Bad Name!", channel_id=CH, message_id=SRC)
    assert exc.value.status == 400
    channel.fetch_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_name_taken_409(svc, bot, channel, source_message):
    await svc.upsert(G, "tenets", {"channel_id": str(CH), "content": "a"})
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "tenets", channel_id=CH, message_id=SRC)
    assert exc.value.status == 409
    assert bot.storage.get_panels(G)[0]["content"] == "a"


@pytest.mark.asyncio
async def test_import_name_taken_inside_lock_409(svc, bot, channel, source_message):
    gate = svc._lock(G, "race")
    await gate.acquire()
    task = asyncio.ensure_future(svc.import_message(G, "race", channel_id=CH, message_id=SRC))
    await asyncio.sleep(0)
    bot.storage.save_panels(G, [{"name": "race", "kind": "custom", "channel_id": str(CH),
                                 "content": "x", "embeds": []}])
    gate.release()
    with pytest.raises(PanelError) as exc:
        await task
    assert exc.value.status == 409
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_content_too_long_400(svc, bot, channel, source_message):
    source_message.content = "x" * 2001
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "x", channel_id=CH, message_id=SRC)
    assert exc.value.status == 400
    channel.send.assert_not_awaited()
    assert bot.storage.get_panels(G) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("err,status", [
    (discord.NotFound(MagicMock(status=404), "gone"), 404),
    (discord.Forbidden(MagicMock(status=403), "no"), 403),
])
async def test_import_fetch_errors(svc, channel, err, status):
    channel.fetch_message.side_effect = err
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "x", channel_id=CH, message_id=SRC)
    assert exc.value.status == status


@pytest.mark.asyncio
async def test_import_unknown_source_channel_404(svc):
    with pytest.raises(PanelError) as exc:
        await svc.import_message(G, "x", channel_id=999, message_id=SRC)
    assert exc.value.status == 404
