from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.panels.assets import AssetStore
from axitools.panels.model import PanelError
from axitools.panels.service import PanelService, actor_id, get_service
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


@pytest.mark.asyncio
async def test_create_posts_and_saves(svc, bot, channel):
    actor_id.set(4242)
    p = await svc.upsert(G, "rules", {"channel_id": str(CH), "embeds": [{"title": "Rules", "description": "be nice"}]})
    channel.send.assert_awaited_once()
    kwargs = channel.send.await_args.kwargs
    assert kwargs["allowed_mentions"].everyone is False and kwargs["embeds"][0].title == "Rules"
    assert p["message_id"] == str(MSG) and p["updated_by"] == "4242"
    assert p["created"] is True and p["warnings"] == []
    assert p["jump_url"] == f"https://discord.com/channels/{G}/{CH}/{MSG}"
    assert bot.storage.get_panels(G)[0]["name"] == "rules"


@pytest.mark.asyncio
async def test_update_edits_same_message(svc, channel, message):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    p = await svc.upsert(G, "rules", {"content": "b"})
    assert channel.send.await_count == 1 and p["created"] is False
    assert message.edit.await_args.kwargs["content"] == "b"
    assert message.edit.await_args.kwargs["allowed_mentions"].everyone is False


@pytest.mark.asyncio
async def test_create_requires_channel(svc):
    with pytest.raises(PanelError, match="channel_id") as exc:
        await svc.upsert(G, "rules", {"content": "a"})
    assert exc.value.status == 400


@pytest.mark.asyncio
async def test_unknown_channel_400(svc):
    with pytest.raises(PanelError) as exc:
        await svc.upsert(G, "rules", {"channel_id": "999", "content": "a"})
    assert exc.value.status == 400


@pytest.mark.asyncio
async def test_discord_rejection_saves_nothing(svc, bot, channel):
    channel.send.side_effect = discord.HTTPException(MagicMock(status=400), "bad")
    with pytest.raises(PanelError) as exc:
        await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    assert exc.value.status == 502 and bot.storage.get_panels(G) == []


@pytest.mark.asyncio
async def test_edit_rejection_keeps_stored_copy(svc, bot, message):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    message.edit.side_effect = discord.HTTPException(MagicMock(status=400), "bad")
    with pytest.raises(PanelError) as exc:
        await svc.upsert(G, "rules", {"content": "b"})
    assert exc.value.status == 502 and bot.storage.get_panels(G)[0]["content"] == "a"


@pytest.mark.asyncio
async def test_edit_after_message_deleted_saves_and_points_to_repost(svc, bot, channel):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    channel.fetch_message.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    with pytest.raises(PanelError, match="repost") as exc:
        await svc.upsert(G, "rules", {"content": "b"})
    assert exc.value.status == 409 and exc.value.extra["saved"] is True
    assert bot.storage.get_panels(G)[0]["content"] == "b"
    channel.fetch_message.side_effect = None
    await svc.repost(G, "rules")
    assert channel.send.await_args.kwargs["content"] == "b"


@pytest.mark.asyncio
async def test_missing_permissions_403(svc, channel):
    channel.permissions_for.return_value = perms(attach_files=False)
    with pytest.raises(PanelError, match="Attach Files") as exc:
        await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    assert exc.value.status == 403
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_url_becomes_asset_and_is_attached(svc, bot, channel):
    svc._fetch = AsyncMock(return_value=PNG)
    p = await svc.upsert(G, "verify", {"channel_id": str(CH), "embeds": [{"image": {"url": "https://cdn.mee6/x.png"}}]})
    name = p["embeds"][0]["image"]["asset"]
    assert channel.send.await_args.kwargs["files"][0].filename == name
    assert _store(bot).exists(name)


@pytest.mark.asyncio
async def test_thumbnail_and_author_icon_urls_become_assets(svc):
    svc._fetch = AsyncMock(side_effect=[PNG, PNG2])
    p = await svc.upsert(G, "v", {"channel_id": str(CH), "embeds": [{
        "title": "t", "thumbnail": {"url": "https://a/x.png"},
        "author": {"name": "n", "icon_url": "https://a/y.png"}}]})
    e = p["embeds"][0]
    assert "asset" in e["thumbnail"] and "asset" in e["author"]["icon"]


@pytest.mark.asyncio
async def test_failed_image_download_saves_nothing(svc, bot, channel):
    svc._fetch = AsyncMock(side_effect=PanelError("could not fetch image (HTTP 404)"))
    with pytest.raises(PanelError):
        await svc.upsert(G, "verify", {"channel_id": str(CH), "embeds": [{"image": {"url": "https://x/y.png"}}]})
    assert bot.storage.get_panels(G) == []
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_thumbnail_url_is_resolved_by_commit(svc, bot):
    svc._fetch = AsyncMock(return_value=PNG)

    def mutate(old):
        return {"kind": "schedule", "channel_id": str(CH), "schedule": {
            "title": "Raids", "timezone": "UTC", "guilds": [], "days": {}, "runs": [],
            "thumbnail": {"url": "https://a/t.png"}}}

    p = await svc._commit(G, "raids", mutate)
    name = p["schedule"]["thumbnail"]["asset"]
    assert _store(bot).exists(name)


@pytest.mark.asyncio
async def test_move_channel_posts_then_deletes_old(svc, bot, channel, other_channel, message):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    order = []
    other_channel.send.side_effect = lambda **kw: order.append("send") or other_channel.send.return_value
    message.delete.side_effect = lambda: order.append("delete")
    p = await svc.upsert(G, "rules", {"channel_id": str(CH2)})
    assert order == ["send", "delete"]
    assert p["channel_id"] == str(CH2) and p["message_id"] == str(MSG2)
    assert bot.storage.get_panels(G)[0]["channel_id"] == str(CH2)


@pytest.mark.asyncio
async def test_move_old_delete_failure_warns(svc, bot, message):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    message.delete.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    p = await svc.upsert(G, "rules", {"channel_id": str(CH2)})
    assert p["warnings"] and bot.storage.get_panels(G)[0]["channel_id"] == str(CH2)


@pytest.mark.asyncio
async def test_delete_removes_message_and_gcs_assets(svc, bot, message):
    svc._fetch = AsyncMock(return_value=PNG)
    p = await svc.upsert(G, "v", {"channel_id": str(CH), "embeds": [{"image": {"url": "https://a/x.png"}}]})
    name = p["embeds"][0]["image"]["asset"]
    out = await svc.delete(G, "v")
    assert out == {"deleted": "v", "message_deleted": True}
    message.delete.assert_awaited_once()
    assert bot.storage.get_panels(G) == [] and not _store(bot).exists(name)


@pytest.mark.asyncio
async def test_delete_keep_message(svc, bot, message):
    await svc.upsert(G, "v", {"channel_id": str(CH), "content": "a"})
    out = await svc.delete(G, "v", keep_message=True)
    assert out["message_deleted"] is False
    message.delete.assert_not_awaited()
    assert bot.storage.get_panels(G) == []


@pytest.mark.asyncio
async def test_delete_message_already_gone(svc, bot, message):
    await svc.upsert(G, "v", {"channel_id": str(CH), "content": "a"})
    message.delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    assert (await svc.delete(G, "v"))["deleted"] == "v"
    assert bot.storage.get_panels(G) == []


@pytest.mark.asyncio
async def test_delete_unknown_404(svc):
    with pytest.raises(PanelError) as exc:
        await svc.delete(G, "nope")
    assert exc.value.status == 404


@pytest.mark.asyncio
async def test_list_and_get(svc):
    await svc.upsert(G, "b-panel", {"channel_id": str(CH), "content": "b"})
    await svc.upsert(G, "a-panel", {"channel_id": str(CH), "content": "a"})
    rows = await svc.list(G)
    assert [r["name"] for r in rows] == ["a-panel", "b-panel"]
    assert rows[0]["kind"] == "custom" and rows[0]["jump_url"] == f"https://discord.com/channels/{G}/{CH}/{MSG}"
    got = await svc.get(G, "a-panel")
    assert got["content"] == "a" and got["jump_url"] == rows[0]["jump_url"]
    with pytest.raises(PanelError) as exc:
        await svc.get(G, "nope")
    assert exc.value.status == 404 and "no panel named nope" in str(exc.value)


@pytest.mark.asyncio
async def test_upsert_on_schedule_panel_only_moves(svc, bot, other_message):
    bot.storage.save_panels(G, [{
        "name": "raids", "kind": "schedule", "channel_id": str(CH), "message_id": str(MSG),
        "updated_at": "2026-12-01T00:00:00Z", "updated_by": "0",
        "schedule": {"title": "Raids", "timezone": "UTC", "guilds": [], "days": {}, "runs": []}}])
    with pytest.raises(PanelError, match="schedule tools") as exc:
        await svc.upsert(G, "raids", {"embeds": [{"title": "x"}]})
    assert exc.value.status == 400
    p = await svc.upsert(G, "raids", {"channel_id": str(CH2)})
    assert p["channel_id"] == str(CH2) and p["kind"] == "schedule"


@pytest.mark.asyncio
async def test_repost_sends_fresh_and_keeps_updated_at(svc, bot, channel, other_message, message):
    first = await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "a"})
    channel.send.return_value = other_message
    p = await svc.repost(G, "rules")
    assert channel.send.await_count == 2 and p["message_id"] == str(MSG2)
    message.delete.assert_awaited_once()
    assert p["updated_at"] == first["updated_at"]
    with pytest.raises(PanelError) as exc:
        await svc.repost(G, "nope")
    assert exc.value.status == 404


@pytest.mark.asyncio
async def test_gc_keeps_assets_of_in_flight_commits_and_other_panels(svc, bot):
    store = _store(bot)
    svc._fetch = AsyncMock(return_value=PNG)
    a = await svc.upsert(G, "a", {"channel_id": str(CH), "embeds": [{"image": {"url": "https://a/x.png"}}]})
    keep = a["embeds"][0]["image"]["asset"]
    in_flight = store.save(PNG2)
    svc._in_flight[G] = {object(): {in_flight}}
    await svc.upsert(G, "b", {"channel_id": str(CH), "content": "b"})
    assert store.exists(keep) and store.exists(in_flight)
    svc._in_flight.clear()
    await svc.upsert(G, "b", {"content": "c"})
    assert store.exists(keep) and not store.exists(in_flight)


@pytest.mark.asyncio
async def test_in_flight_names_cleared_after_commit(svc):
    svc._fetch = AsyncMock(return_value=PNG)
    await svc.upsert(G, "a", {"channel_id": str(CH), "embeds": [{"image": {"url": "https://a/x.png"}}]})
    assert svc._in_flight.get(G, {}) == {}


@pytest.mark.asyncio
async def test_missing_asset_ref_rejected(svc):
    with pytest.raises(PanelError, match="not found"):
        await svc.upsert(G, "a", {"channel_id": str(CH), "embeds": [{"image": {"asset": "0" * 32 + ".png"}}]})


def test_get_service_caches_on_bot(bot):
    bot.panel_service = None
    s = get_service(bot)
    assert isinstance(s, PanelService) and get_service(bot) is s
