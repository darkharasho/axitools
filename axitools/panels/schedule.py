"""Raid-schedule panel: data validation, timestamps and drawing. Pure: no Discord calls."""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..storage import normalise_timezone
from .model import PanelError, _http_url, _image_ref, parse_color

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_DAY_LABELS = {
    "mon": "🟦 **MONDAY**", "tue": "🟩 **TUESDAY**", "wed": "🟨 **WEDNESDAY**",
    "thu": "🟥 **THURSDAY**", "fri": "🟪 **FRIDAY**", "sat": "🟧 **SATURDAY**",
    "sun": "⬜ **SUNDAY**",
}
DIVIDER = "═" * 23
NOTE_LIMIT = 200

_HEADER_KEYS = ("title", "author", "color", "thumbnail", "timezone", "intro",
                "open_emoji", "open_legend", "guilds", "days")
_TEXT_KEYS = ("title", "author", "intro", "open_emoji", "open_legend")
_TAG_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_RUN_KEYS = {"day", "time", "guild", "text", "open", "note"}


_FULL_DAYS = {"mon": "monday", "tue": "tuesday", "wed": "wednesday", "thu": "thursday",
              "fri": "friday", "sat": "saturday", "sun": "sunday"}


def parse_day(raw: str) -> str:
    value = raw.strip().lower() if isinstance(raw, str) else ""
    for key, full in _FULL_DAYS.items():
        if value in (key, full):
            return key
    raise PanelError("day must be one of mon, tue, wed, thu, fri, sat, sun")


def parse_time(raw: str) -> str:
    m = _TIME_RE.match(raw.strip()) if isinstance(raw, str) else None
    if not m:
        raise PanelError("time must be 24-hour HH:MM, for example 20:00")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _optional_text(value, label: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PanelError(f"{label} must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        raise PanelError(f"{label} is {len(value)} characters; limit is {limit}")
    return value


def _guilds(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise PanelError("guilds must be a list")
    out, seen = [], set()
    for i, g in enumerate(raw, 1):
        where = f"guild {i}"
        if not isinstance(g, dict):
            raise PanelError(f"{where} must be an object")
        unknown = sorted(set(g) - {"tag", "name", "emoji", "invite"})
        if unknown:
            raise PanelError(f"{where}: unknown key {', '.join(repr(k) for k in unknown)}")
        tag = g.get("tag")
        if not isinstance(tag, str) or not _TAG_RE.match(tag):
            raise PanelError(f"{where}: tag must be 1-8 letters or digits")
        if tag.lower() in seen:
            raise PanelError(f"guild tag {tag} appears more than once")
        seen.add(tag.lower())
        name = _optional_text(g.get("name"), f"{where} name", 100)
        if not name:
            raise PanelError(f"{where}: name is required")
        entry = {"tag": tag, "name": name}
        emoji = _optional_text(g.get("emoji"), f"{where} emoji", 100)
        if emoji:
            entry["emoji"] = emoji
        if g.get("invite") not in (None, ""):
            entry["invite"] = _http_url(g["invite"], f"{where} invite")
        out.append(entry)
    return out


def _days(raw) -> dict:
    if not isinstance(raw, dict):
        raise PanelError("days must be an object of day -> {label}")
    out = {}
    for key, val in raw.items():
        day = parse_day(key)
        if not isinstance(val, dict) or set(val) - {"label"}:
            raise PanelError(f"days.{day} must be {{\"label\": ...}}")
        label = _optional_text(val.get("label"), f"days.{day} label", 256)
        if label:
            out[day] = {"label": label}
    return out


def validate_header(raw: dict, existing: dict | None) -> dict:
    if not isinstance(raw, dict):
        raise PanelError("schedule must be an object")
    unknown = sorted(set(raw) - set(_HEADER_KEYS))
    if unknown:
        raise PanelError(f"unknown schedule key {', '.join(repr(k) for k in unknown)}")
    merged = {k: existing[k] for k in _HEADER_KEYS if existing and k in existing}
    merged.update(raw)

    out: dict = {}
    for key in _TEXT_KEYS:
        limit = 2000 if key == "intro" else 256
        text = _optional_text(merged.get(key), key, limit)
        if text is not None:
            out[key] = text
    if "title" not in out:
        raise PanelError("title is required")
    if merged.get("color") is not None:
        out["color"] = parse_color(merged["color"])
    if merged.get("thumbnail") is not None:
        out["thumbnail"] = _image_ref(merged["thumbnail"], "thumbnail")

    tz_raw = merged.get("timezone")
    if not isinstance(tz_raw, str) or not tz_raw.strip():
        raise PanelError("timezone is required (an IANA name such as America/Los_Angeles)")
    tz = normalise_timezone(tz_raw)
    try:
        ZoneInfo(tz)
    except Exception:
        raise PanelError(f"unknown timezone {tz!r}; use an IANA name such as America/Los_Angeles") from None
    out["timezone"] = tz

    out["guilds"] = _guilds(merged.get("guilds", []))
    out["days"] = _days(merged.get("days", {}))

    runs = list((existing or {}).get("runs") or [])
    tags = {g["tag"].lower() for g in out["guilds"]}
    for tag in sorted({r["guild"] for r in runs if r.get("guild")}, key=str.lower):
        if tag.lower() not in tags:
            using = ", ".join(run_label(r) for r in runs if r.get("guild") == tag)
            raise PanelError(f"guild tag {tag} is used by runs: {using}", status=409)
    out["runs"] = runs
    return out


def new_run_id(existing_ids) -> str:
    taken = set(existing_ids)
    while True:
        rid = "r_" + secrets.token_hex(2)
        if rid not in taken:
            return rid


def validate_run(raw: dict, schedule: dict, existing: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        raise PanelError("run must be an object")
    unknown = sorted(set(raw) - _RUN_KEYS)
    if unknown:
        raise PanelError(f"unknown run key {', '.join(repr(k) for k in unknown)}")
    merged = {k: existing[k] for k in _RUN_KEYS if existing and k in existing}
    if raw.get("guild") not in (None, ""):
        merged.pop("text", None)
    if raw.get("text") not in (None, ""):
        merged.pop("guild", None)
    merged.update(raw)

    if merged.get("day") is None or merged.get("time") is None:
        raise PanelError("day and time are required")
    run = {"id": existing["id"] if existing else
           new_run_id(r["id"] for r in schedule.get("runs", [])),
           "day": parse_day(merged["day"]), "time": parse_time(merged["time"])}

    guild = merged.get("guild") or None
    text = merged.get("text")
    text = text.strip() if isinstance(text, str) else text
    if (guild is None) == (not text):
        raise PanelError("give exactly one of guild or text")
    if guild is not None:
        if not isinstance(guild, str):
            raise PanelError("guild must be a guild tag")
        match = next((g["tag"] for g in schedule.get("guilds", [])
                      if g["tag"].lower() == guild.strip().lower()), None)
        if match is None:
            raise PanelError(f"guild tag {guild} is not in the schedule's guild list")
        run["guild"] = match
    else:
        if not isinstance(text, str):
            raise PanelError("text must be text")
        if len(text) > 200:
            raise PanelError(f"text is {len(text)} characters; limit is 200")
        run["text"] = text

    is_open = merged.get("open", False)
    if not isinstance(is_open, bool):
        raise PanelError("open must be true or false")
    run["open"] = is_open
    run["note"] = _optional_text(merged.get("note"), "note", NOTE_LIMIT)
    return run


def run_label(run: dict) -> str:
    return f"{run['day'].capitalize()} {run['time']} {run.get('guild') or run.get('text', '')}"


def next_occurrence(day: str, hhmm: str, tz: ZoneInfo, now: datetime) -> datetime:
    today = now.astimezone(tz).date()
    target = today + timedelta(days=(DAYS.index(day) - today.weekday()) % 7)
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    local = datetime(target.year, target.month, target.day, hour, minute, tzinfo=tz)
    return local.astimezone(timezone.utc)


def run_offsets(schedule: dict, now: datetime) -> dict[str, int]:
    tz = ZoneInfo(schedule["timezone"])
    out = {}
    for run in schedule.get("runs", []):
        when = next_occurrence(run["day"], run["time"], tz, now)
        out[run["id"]] = int(when.astimezone(tz).utcoffset().total_seconds() // 60)
    return out


def render_schedule_embed(schedule: dict, now: datetime) -> dict:
    tz = ZoneInfo(schedule["timezone"])
    guilds = {g["tag"].lower(): g for g in schedule.get("guilds", [])}
    open_emoji = schedule.get("open_emoji")

    lines = []
    for g in schedule.get("guilds", []):
        name = f"[{g['name']}]({g['invite']})" if g.get("invite") else g["name"]
        lines.append(f"{g['emoji']} **[{g['tag']}]** {name}" if g.get("emoji")
                     else f"**[{g['tag']}]** {name}")
    desc = "\n".join(lines)
    if schedule.get("intro"):
        desc += ("\n\n" if desc else "") + schedule["intro"]
    if open_emoji and schedule.get("open_legend"):
        desc += f"\n• {open_emoji} - {schedule['open_legend']}"
    desc += ("\n\n" if desc else "") + DIVIDER

    fields = []
    for day in DAYS:
        runs = sorted((r for r in schedule.get("runs", []) if r["day"] == day),
                      key=lambda r: r["time"])
        rows = []
        for r in runs:
            ts = int(next_occurrence(day, r["time"], tz, now).timestamp())
            row = f"• <t:{ts}:t> – "
            if r.get("open") and open_emoji:
                row += f"{open_emoji} "
            if r.get("guild"):
                g = guilds.get(r["guild"].lower(), {})
                row += (f"{g['emoji']} " if g.get("emoji") else "") + f"[{r['guild']}]"
            else:
                row += r.get("text", "")
            if r.get("note"):
                row += f" – {r['note']}"
            rows.append(row)
        label = schedule.get("days", {}).get(day, {}).get("label") or DEFAULT_DAY_LABELS[day]
        fields.append({"name": label, "value": "\n".join(rows or ["—"]) + "\n" + DIVIDER,
                       "inline": False})

    embed = {"title": schedule["title"], "description": desc, "fields": fields}
    if schedule.get("author"):
        embed["author"] = {"name": schedule["author"]}
    if schedule.get("color") is not None:
        embed["color"] = schedule["color"]
    if schedule.get("thumbnail"):
        embed["thumbnail"] = schedule["thumbnail"]
    return embed
