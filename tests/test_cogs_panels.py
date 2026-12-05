from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

pytestmark = pytest.mark.asyncio
from discord import app_commands
from discord.app_commands import Choice

from axitools.cogs import panels as panels_mod
from axitools.cogs.panels import PanelEditModal, PanelsCog
from axitools.panels.model import PanelError
from axitools.panels.service import actor_id

G = 42


class FakeService:
    def __init__(self):
        self.seen_actor = None
        self.error = None
        self.panels = []
        self.panel = {}

    def _record(self, result):
        self.seen_actor = actor_id.get()
        if self.error:
            raise self.error
        return result

    async def run_add(self, *a):
        self.run_add_args = a
        return self._record({"jump_url": "https://x/1", "run": {"id": "r_1"}})

    async def run_update(self, *a):
        self.run_update_args = a
        return self._record({"jump_url": "https://x/1"})

    async def run_remove(self, *a):
        return self._record({"jump_url": "https://x/1"})

    async def delete(self, *a, **kw):
        return self._record({"deleted": a[1], "message_deleted": True})

    async def upsert(self, *a):
        self.upsert_args = a
        return self._record({"jump_url": "https://x/1"})

    async def import_message(self, *a, **kw):
        self.import_kwargs = kw
        return self._record({"jump_url": "https://x/1", "warnings": ["w1"], "dropped": ["buttons"]})

    async def get(self, gid, name):
        return self.panel

    async def list(self, gid):
        return self.panels


@pytest.fixture
def fake_service(monkeypatch):
    svc = FakeService()
    svc.assert_awaited = None
    monkeypatch.setattr(panels_mod, "get_service", lambda bot: svc)
    return svc


@pytest.fixture
def cog():
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()
    return PanelsCog(bot)


@pytest.fixture
def interaction():
    i = MagicMock()
    i.guild.id = G
    i.user = MagicMock(spec=discord.Member)
    i.user.id = 7
    i.user.guild_permissions.manage_guild = True
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.response.send_modal = AsyncMock()
    i.followup.send = AsyncMock()
    return i


def last_followup(i):
    return i.followup.send.await_args.args[0]


async def test_schedule_add_calls_service_with_actor(cog, interaction, fake_service):
    await cog.schedule_add.callback(cog, interaction, panel="raids", day=Choice(name="Tuesday", value="tue"),
                                    time="20:00", guild="RE", text=None, open=True, note=None)
    assert fake_service.run_add_args == (
        G, "raids", {"day": "tue", "time": "20:00", "guild": "RE", "open": True, "note": None})
    assert fake_service.seen_actor == interaction.user.id
    assert actor_id.get() == 0
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True


async def test_schedule_add_needs_guild_or_text(cog, interaction, fake_service):
    await cog.schedule_add.callback(cog, interaction, panel="raids", day=Choice(name="Tuesday", value="tue"),
                                    time="20:00", guild=None, text=None, open=False, note=None)
    assert not hasattr(fake_service, "run_add_args")
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_schedule_edit_only_sends_supplied_options(cog, interaction, fake_service):
    await cog.schedule_edit.callback(cog, interaction, panel="raids", run="r_1", time="21:00", open=False)
    assert fake_service.run_update_args == (G, "raids", "r_1", {"time": "21:00", "open": False})


async def test_non_manager_refused(cog, interaction, fake_service):
    interaction.user.guild_permissions.manage_guild = False
    await cog.panel_repost.callback(cog, interaction, name="rules")
    assert "Manage Server" in interaction.response.send_message.await_args.args[0]
    assert fake_service.seen_actor is None


async def test_panel_error_shown_ephemerally(cog, interaction, fake_service):
    fake_service.error = PanelError("no panel named rules", 404)
    await cog.panel_delete.callback(cog, interaction, name="rules")
    assert last_followup(interaction) == "no panel named rules"
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
    assert actor_id.get() == 0


async def test_import_maps_channel_and_reports_warnings(cog, interaction, fake_service):
    channel = MagicMock()
    channel.id = 99
    await cog.panel_import.callback(cog, interaction, message_link="L", name="rules", channel=channel)
    assert fake_service.import_kwargs == {"message_link": "L", "target_channel_id": 99}
    text = last_followup(interaction)
    assert "w1" in text and "buttons" in text and "https://x/1" in text


async def test_edit_modal_refuses_long_fields(cog, interaction, fake_service):
    fake_service.panel = {"kind": "custom", "embeds": [{"description": "x" * 4001}]}
    await cog.panel_edit.callback(cog, interaction, name="rules")
    interaction.response.send_modal.assert_not_awaited()
    assert "MCP" in interaction.response.send_message.await_args.args[0]


async def test_edit_refuses_schedule_panel(cog, interaction, fake_service):
    fake_service.panel = {"kind": "schedule"}
    await cog.panel_edit.callback(cog, interaction, name="raids")
    interaction.response.send_modal.assert_not_awaited()
    assert "schedule" in interaction.response.send_message.await_args.args[0]


async def test_edit_modal_submit_changes_only_four_values(cog, interaction, fake_service):
    panel = {"kind": "custom", "content": "hi",
             "embeds": [{"title": "T", "description": "D", "color": 255, "fields": [{"name": "a", "value": "b"}]},
                        {"description": "second"}]}
    modal = PanelEditModal(cog, "rules", panel)
    assert modal.color_input.default == "#0000ff"
    modal.title_input._value = "New"
    modal.color_input._value = "#ff0000"
    await modal.on_submit(interaction)
    _, name, body = fake_service.upsert_args
    assert name == "rules"
    assert body["content"] == "hi"
    assert body["embeds"][0] == {"title": "New", "description": "D", "color": "#ff0000",
                                 "fields": [{"name": "a", "value": "b"}]}
    assert body["embeds"][1] == {"description": "second"}


async def test_run_autocomplete_labels(cog, interaction, fake_service):
    fake_service.panel = {"kind": "schedule", "schedule": {
        "guilds": [{"tag": "RE"}],
        "runs": [{"id": "r_1", "day": "tue", "time": "20:00", "guild": "RE"}]}}
    interaction.namespace.panel = "raids"
    choices = await cog.run_autocomplete(interaction, "")
    assert [(c.name, c.value) for c in choices] == [("Tue 20:00 RE", "r_1")]
    guilds = await cog.guild_autocomplete(interaction, "r")
    assert [c.value for c in guilds] == ["RE"]


async def test_dst_loop_continues_after_error(cog, fake_service):
    calls = []

    async def redraw(gid, name):
        calls.append(name)
        if name == "a":
            raise RuntimeError("boom")
        return True

    fake_service.schedule_panels = lambda: [(1, "a"), (1, "b")]
    fake_service.redraw_if_offsets_changed = redraw
    await cog._dst_check.coro(cog)
    assert calls == ["a", "b"]


async def test_groups_require_manage_server(cog):
    for group in (cog.panel, cog.schedule):
        assert group.guild_only is True
        assert group.default_permissions.manage_guild is True


async def test_dst_loop_survives_schedule_panels_error(cog, fake_service, caplog):
    def boom():
        raise RuntimeError("storage down")

    fake_service.schedule_panels = boom
    await cog._dst_check.coro(cog)
    assert "could not list schedule panels" in caplog.text


async def test_edit_modal_unexpected_error_sends_generic_followup(cog, interaction, fake_service):
    async def boom(*a, **k):
        raise RuntimeError("db exploded")

    fake_service.upsert = boom
    interaction.response.is_done = MagicMock(return_value=True)
    modal = PanelEditModal(cog, "rules", {"kind": "custom", "content": "hi", "embeds": []})
    await modal.on_submit(interaction)
    assert "went wrong" in last_followup(interaction)
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
