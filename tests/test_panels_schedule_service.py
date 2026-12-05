import asyncio
from datetime import datetime, timezone

import pytest
from panels_fakes import (  # noqa: F401  (fixtures)
    CH, G, MSG, _channel, _message, bot, channel, message, other_channel,
    other_message, svc,
)

from axitools.panels.model import PanelError
from axitools.panels.service import PanelService

pytestmark = pytest.mark.asyncio

HEADER = {"title": "Raids", "timezone": "America/New_York",
          "guilds": [{"tag": "RE", "name": "Resistance"}]}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


async def test_schedule_create_and_run_add(svc, channel, message):
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    p = await svc.run_add(G, "raids", {"day": "tue", "time": "20:00", "guild": "RE", "open": True})
    assert p["run"]["id"].startswith("r_")
    value = message.edit.await_args.kwargs["embeds"][0].fields[1].value
    assert "<t:" in value and "[RE]" in value
    assert "rendered_offsets" in p["schedule"]


async def test_schedule_create_requires_fields(svc):
    with pytest.raises(PanelError, match="channel_id") as exc:
        await svc.schedule_set(G, "raids", HEADER)
    assert exc.value.status == 400
    with pytest.raises(PanelError, match="title"):
        await svc.schedule_set(G, "raids", {"channel_id": str(CH), "timezone": "UTC"})


async def test_schedule_header_update_keeps_runs(svc, bot):
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    await svc.run_add(G, "raids", {"day": "tue", "time": "20:00", "text": "A"})
    await svc.schedule_set(G, "raids", {"title": "New"})
    s = bot.storage.get_panels(G)[0]["schedule"]
    assert s["title"] == "New" and len(s["runs"]) == 1


async def test_run_update_and_remove(svc, message):
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    rid = (await svc.run_add(G, "raids", {"day": "tue", "time": "20:00", "text": "A"}))["run"]["id"]
    before = message.edit.await_args.kwargs["embeds"][0].fields[1].value
    p = await svc.run_update(G, "raids", rid, {"time": "21:30"})
    after = message.edit.await_args.kwargs["embeds"][0].fields[1].value
    assert after != before and p["schedule"]["runs"][0]["time"] == "21:30"
    await svc.run_remove(G, "raids", rid)
    assert message.edit.await_args.kwargs["embeds"][0].fields[1].value.startswith("—")
    for call in (svc.run_update(G, "raids", "r_nope", {"time": "10:00"}),
                 svc.run_remove(G, "raids", "r_nope")):
        with pytest.raises(PanelError) as exc:
            await call
        assert exc.value.status == 404


async def test_run_ops_on_custom_panel_400(svc):
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "hi"})
    for call in (svc.run_add(G, "rules", {"day": "mon", "time": "10:00", "text": "A"}),
                 svc.run_update(G, "rules", "r_x", {}),
                 svc.run_remove(G, "rules", "r_x"),
                 svc.schedule_set(G, "rules", {"title": "T"})):
        with pytest.raises(PanelError) as exc:
            await call
        assert exc.value.status == 400


async def test_parallel_run_adds_both_kept(svc, bot):
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    await asyncio.gather(svc.run_add(G, "raids", {"day": "mon", "time": "19:00", "text": "A"}),
                         svc.run_add(G, "raids", {"day": "mon", "time": "20:00", "text": "B"}))
    assert len(bot.storage.get_panels(G)[0]["schedule"]["runs"]) == 2


async def test_dst_redraw_only_when_offsets_change(bot, channel, message):
    clock = Clock(datetime(2026, 10, 27, 12, tzinfo=timezone.utc))
    svc = PanelService(bot, clock=clock)
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    await svc.run_add(G, "raids", {"day": "tue", "time": "20:00", "text": "A"})
    updated_at = bot.storage.get_panels(G)[0]["updated_at"]
    edits = message.edit.await_count
    assert await svc.redraw_if_offsets_changed(G, "raids") is False and message.edit.await_count == edits
    clock.now = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    assert await svc.redraw_if_offsets_changed(G, "raids") is True and message.edit.await_count == edits + 1
    assert bot.storage.get_panels(G)[0]["updated_at"] == updated_at
    assert await svc.redraw_if_offsets_changed(G, "raids") is False


async def test_redraw_missing_or_custom_returns_false(svc):
    assert await svc.redraw_if_offsets_changed(G, "nope") is False
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "hi"})
    assert await svc.redraw_if_offsets_changed(G, "rules") is False


async def test_schedule_panels_lists_only_schedules(svc, bot):
    guild = bot.get_guild(G)
    bot.guilds = [guild]
    await svc.upsert(G, "rules", {"channel_id": str(CH), "content": "hi"})
    await svc.schedule_set(G, "raids", {"channel_id": str(CH), **HEADER})
    assert svc.schedule_panels() == [(G, "raids")]
