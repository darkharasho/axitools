from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from axitools.panels.model import PanelError
from axitools.panels.schedule import (
    DIVIDER, next_occurrence, parse_day, parse_time, render_schedule_embed,
    run_label, run_offsets, validate_header, validate_run,
)

LA = ZoneInfo("America/Los_Angeles")
SCHED = {"title": "Raid Schedule", "author": "Defiance [DEFI]", "timezone": "America/Los_Angeles",
         "intro": "Below are all start times.", "open_emoji": "<:open_raid:1>", "open_legend": "Indicates the run is open to the alliance",
         "guilds": [{"tag": "RE", "name": "Resistànce", "emoji": "<:RE:2>", "invite": "https://discord.gg/x"}],
         "runs": [{"id": "r_1", "day": "tue", "time": "20:00", "guild": "RE", "open": True, "note": None},
                  {"id": "r_2", "day": "tue", "time": "18:30", "text": "Community In-houses", "open": False, "note": None}]}


def test_parse_time_and_day():
    assert parse_time("8:00") == "08:00" and parse_day("Tuesday") == "tue"
    assert parse_day("TUE") == "tue"
    for bad in ["8pm", "24:00", "1765677600"]:
        with pytest.raises(PanelError):
            parse_time(bad)
    with pytest.raises(PanelError):
        parse_day("tuesdays")


def test_next_occurrence_across_dst():
    before = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)   # PDT, UTC-7
    after = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)     # PST, UTC-8
    assert next_occurrence("tue", "20:00", LA, before) == datetime(2026, 10, 28, 3, tzinfo=timezone.utc)
    assert next_occurrence("tue", "20:00", LA, after) == datetime(2026, 11, 4, 4, tzinfo=timezone.utc)
    assert run_offsets(SCHED, before) == {"r_1": -420, "r_2": -420}
    assert run_offsets(SCHED, after) == {"r_1": -480, "r_2": -480}


def test_render_layout():
    e = render_schedule_embed(SCHED, datetime(2026, 11, 3, 12, tzinfo=timezone.utc))
    assert e["description"].startswith("<:RE:2> **[RE]** [Resistànce](https://discord.gg/x)\n\nBelow are all start times.\n• <:open_raid:1> - Indicates")
    assert e["description"].endswith("\n\n" + DIVIDER)
    assert e["author"] == {"name": "Defiance [DEFI]"}
    tue = e["fields"][1]
    assert tue["name"] == "🟩 **TUESDAY**"
    assert tue["value"].splitlines()[0].endswith("– Community In-houses")      # 18:30 sorts first
    assert "<:open_raid:1> <:RE:2> [RE]" in tue["value"].splitlines()[1]
    assert tue["value"].endswith("\n" + DIVIDER) and tue["inline"] is False
    assert e["fields"][0]["value"] == "—\n" + DIVIDER and len(e["fields"]) == 7


def test_header_rejects_removing_used_tag():
    with pytest.raises(PanelError, match="Tue 20:00 RE") as exc:
        validate_header({"guilds": []}, SCHED)
    assert exc.value.status == 409


def test_header_validation():
    h = validate_header({"title": "T", "timezone": " America/New_York ",
                         "guilds": [{"tag": "ab", "name": "A"}]}, None)
    assert h["timezone"] == "America/New_York" and h["runs"] == []
    for bad in [{"timezone": "UTC"}, {"title": "T"}, {"title": "T", "timezone": "Mars/Base"},
                {"title": "T", "timezone": "UTC", "guilds": [{"tag": "A", "name": "a"}, {"tag": "a", "name": "b"}]},
                {"title": "T", "timezone": "UTC", "guilds": [{"tag": "toolongtag", "name": "a"}]},
                {"title": "T", "timezone": "UTC", "guilds": [{"tag": "A", "name": "a", "invite": "ftp://x"}]},
                {"title": "T", "timezone": "UTC", "thumbnail": {"url": "nope"}}]:
        with pytest.raises(PanelError):
            validate_header(bad, None)
    merged = validate_header({"title": "New"}, SCHED)
    assert merged["title"] == "New" and merged["guilds"] == SCHED["guilds"] and merged["runs"] == SCHED["runs"]


def test_validate_run_rules():
    with pytest.raises(PanelError):
        validate_run({"day": "tue", "time": "20:00", "guild": "XX"}, SCHED)
    with pytest.raises(PanelError):
        validate_run({"day": "tue", "time": "20:00", "guild": "RE", "text": "x"}, SCHED)
    with pytest.raises(PanelError):
        validate_run({"day": "tue", "time": "20:00", "note": "x" * 201, "text": "a"}, SCHED)
    r = validate_run({"day": "Wed", "time": "9:15", "guild": "re"}, SCHED)
    assert (r["day"], r["time"], r["guild"], r["open"]) == ("wed", "09:15", "RE", False) and r["id"].startswith("r_")
    upd = validate_run({"text": "Reset"}, SCHED, existing=SCHED["runs"][0])
    assert "guild" not in upd and upd["text"] == "Reset" and upd["id"] == "r_1"
    back = validate_run({"guild": "RE"}, SCHED, existing=SCHED["runs"][1])
    assert "text" not in back and back["guild"] == "RE"


def test_run_label():
    assert run_label(SCHED["runs"][0]) == "Tue 20:00 RE"
    assert run_label({"day": "sat", "time": "18:00", "text": "Community Reset"}) == "Sat 18:00 Community Reset"
