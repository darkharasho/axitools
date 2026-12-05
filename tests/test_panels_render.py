from datetime import datetime, timezone

import pytest

from axitools.panels import render as render_mod
from axitools.panels.assets import AssetStore
from axitools.panels.model import PanelError
from axitools.panels.render import RenderedMessage, footer_text, render_panel, to_discord

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
SCHED = {"title": "Raid Schedule", "author": "Defiance [DEFI]", "timezone": "America/Los_Angeles",
         "intro": "Below are all start times.", "open_emoji": "<:open_raid:1>", "open_legend": "Open",
         "guilds": [{"tag": "RE", "name": "Resistànce", "emoji": "<:RE:2>", "invite": "https://discord.gg/x"}],
         "runs": [{"id": "r_1", "day": "tue", "time": "20:00", "guild": "RE", "open": True, "note": None}]}


def test_footer_text():
    assert footer_text("2026-12-04T05:00:00Z") == "Last updated Dec 4, 2026"


def test_custom_render_footer_and_assets():
    panel = {"kind": "custom", "content": "", "last_updated_footer": True, "updated_at": "2026-12-04T05:00:00Z",
             "embeds": [{"title": "a", "image": {"asset": "ab" * 16 + ".png"}},
                        {"title": "b", "footer": {"text": "DEFI"}, "author": {"name": "x", "icon": {"asset": "cd" * 16 + ".gif"}}}]}
    r = render_panel(panel, NOW)
    assert r.content is None
    assert r.embeds[0]["image"] == {"url": "attachment://" + "ab" * 16 + ".png"}
    assert r.embeds[1]["footer"]["text"] == "DEFI · Last updated Dec 4, 2026"
    assert r.embeds[1]["author"]["icon_url"].startswith("attachment://")
    assert "icon" not in r.embeds[1]["author"]
    assert r.assets == ["ab" * 16 + ".png", "cd" * 16 + ".gif"]
    assert panel["embeds"][0]["image"] == {"asset": "ab" * 16 + ".png"}   # stored copy untouched


def test_footer_off():
    panel = {"kind": "custom", "content": "hi", "last_updated_footer": False, "updated_at": "2026-12-04T05:00:00Z", "embeds": [{"title": "a"}]}
    assert "footer" not in render_panel(panel, NOW).embeds[0]


def test_footer_pushes_over_limit_rejected():
    panel = {"kind": "custom", "content": "", "last_updated_footer": True, "updated_at": "2026-12-04T05:00:00Z",
             "embeds": [{"description": "x" * 4096}, {"description": "x" * 1890}]}
    with pytest.raises(PanelError, match="6000"):
        render_panel(panel, NOW)


def test_schedule_render_has_footer():
    r = render_panel({"kind": "schedule", "updated_at": "2026-12-04T05:00:00Z", "schedule": SCHED}, NOW)
    assert r.embeds[0]["footer"]["text"] == "Last updated Dec 4, 2026"


def test_url_ref_is_a_bug():
    panel = {"kind": "custom", "content": "", "last_updated_footer": False, "updated_at": "2026-12-04T05:00:00Z",
             "embeds": [{"image": {"url": "https://example.com/a.png"}}]}
    with pytest.raises(ValueError):
        render_panel(panel, NOW)


def test_shared_asset_listed_once():
    a = {"asset": "ab" * 16 + ".png"}
    panel = {"kind": "custom", "content": "", "last_updated_footer": False, "updated_at": "2026-12-04T05:00:00Z",
             "embeds": [{"image": dict(a)}, {"thumbnail": dict(a)}]}
    assert render_panel(panel, NOW).assets == ["ab" * 16 + ".png"]


def test_to_discord_files(tmp_path):
    store = AssetStore(tmp_path); name = store.save(PNG)
    content, embeds, files = to_discord(RenderedMessage("hi", [{"image": {"url": f"attachment://{name}"}}], [name]), store)
    assert content == "hi" and embeds[0].image.url == f"attachment://{name}" and files[0].filename == name


def test_to_discord_total_size_rejected(tmp_path, monkeypatch):
    store = AssetStore(tmp_path); name = store.save(PNG)
    monkeypatch.setattr(render_mod, "MAX_MESSAGE_BYTES", 10)
    with pytest.raises(PanelError, match="Discord allows"):
        to_discord(RenderedMessage(None, [], [name]), store)
