"""Persistent storage utilities for the AxiTools bot."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
from sqlcipher3 import dbapi2 as sqlcipher
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .db_key import resolve_db_key


logger = logging.getLogger(__name__)


def connect_encrypted(path, key: str, *, foreign_keys: bool = False):
    """Open a SQLCipher connection to ``path`` keyed with the raw hex ``key``."""

    connection = sqlcipher.connect(str(path))
    connection.execute(f"PRAGMA key = \"x'{key}'\"")
    connection.row_factory = sqlcipher.Row
    if foreign_keys:
        connection.execute("PRAGMA foreign_keys = ON")
    return connection


_PLAINTEXT_MAGIC = b"SQLite format 3\x00"


def _encrypt_in_place(path: Path, key: str) -> None:
    """Re-encrypt a plaintext SQLite file at ``path``, keeping a backup."""

    backup = path.with_name(path.name + ".plaintext.bak")
    shutil.copy2(path, backup)

    tmp = path.with_name(path.name + ".enc.tmp")
    if tmp.exists():
        tmp.unlink()

    # Open the plaintext database (no key on main), attach an encrypted target,
    # and export the full schema + data into it. Escape single quotes in the
    # temp path so an unusual filename cannot break out of the SQL string.
    tmp_escaped = str(tmp).replace("'", "''")
    connection = sqlcipher.connect(str(path))
    try:
        connection.execute(
            f"ATTACH DATABASE '{tmp_escaped}' AS encrypted KEY \"x'{key}'\""
        )
        connection.execute("SELECT sqlcipher_export('encrypted')")
        connection.execute("DETACH DATABASE encrypted")
    finally:
        connection.close()

    os.replace(tmp, path)


def migrate_data_dir(root: Path, key: str) -> None:
    """Encrypt any plaintext ``*.sqlite`` files under ``root`` in place.

    Idempotent: SQLCipher-encrypted files do not carry the plaintext header,
    so they are skipped on subsequent runs.
    """

    for path in Path(root).rglob("*.sqlite"):
        if not path.is_file():
            continue
        with path.open("rb") as handle:
            header = handle.read(16)
        if header != _PLAINTEXT_MAGIC:
            continue
        logger.warning("Encrypting pre-existing plaintext database at %s", path)
        _encrypt_in_place(path, key)


ISOFORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

ZERO_WIDTH_CHARS = {
    "\u200b",  # zero width space
    "\u200c",  # zero width non-joiner
    "\u200d",  # zero width joiner
    "\u200e",  # left-to-right mark
    "\u200f",  # right-to-left mark
    "\u202a",  # left-to-right embedding
    "\u202b",  # right-to-left embedding
    "\u202c",  # pop directional formatting
    "\u202d",  # left-to-right override
    "\u202e",  # right-to-left override
    "\u2060",  # word joiner
    "\ufeff",  # zero width no-break space / BOM
}
ZERO_WIDTH_TRANSLATION = {ord(char): None for char in ZERO_WIDTH_CHARS}


_GUILD_ID_ALLOWED = re.compile(r"[a-f0-9-]+")


def normalise_timezone(value: str) -> str:
    """Return a cleaned timezone string suitable for IANA lookup."""

    if value is None:
        cleaned = ""
    else:
        cleaned = str(value)

    # Remove zero width characters that sneak through Discord inputs
    if ZERO_WIDTH_TRANSLATION:
        cleaned = cleaned.translate(ZERO_WIDTH_TRANSLATION)

    # Drop any remaining control / format characters that break ZoneInfo lookup
    cleaned = "".join(
        ch for ch in cleaned if unicodedata.category(ch) not in {"Cf", "Cc"}
    )

    # Replace non-breaking spaces with normal spaces so stripping works reliably
    cleaned = cleaned.replace("\u00a0", " ").replace("\u202f", " ")

    cleaned = cleaned.strip()
    if "  " in cleaned:
        cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "UTC"
    return cleaned


def utcnow() -> str:
    """Return the current UTC timestamp formatted for storage."""

    return datetime.now(timezone.utc).strftime(ISOFORMAT)


def normalise_guild_id(guild_id: str) -> str:
    """Return a canonical Guild Wars 2 guild ID for matching and persistence."""

    cleaned = guild_id.strip().lower()
    # Strip any invisible or non-hex characters to avoid mismatches from pasted values
    cleaned = "".join(_GUILD_ID_ALLOWED.findall(cleaned))
    return cleaned


@dataclass
class CompClassConfig:
    """Configuration for an individual class within a scheduled composition."""

    name: str
    required: Optional[int] = None
    emoji_id: Optional[int] = None


@dataclass
class CompConfig:
    """Composition scheduling and signup configuration."""

    channel_id: Optional[int] = None
    ping_role_id: Optional[int] = None
    post_days: List[int] = field(default_factory=list)
    post_time: Optional[str] = None
    timezone: str = "UTC"
    overview: str = ""
    classes: List[CompClassConfig] = field(default_factory=list)
    signups: Dict[str, List[int]] = field(default_factory=dict)
    message_id: Optional[int] = None
    last_post_at: Optional[str] = None

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "CompConfig":
        def _snowflake(raw: Any) -> Optional[int]:
            # API clients send snowflake ids as strings (they overflow JS
            # numbers); storage keeps them as ints.
            if isinstance(raw, bool):
                return None
            if isinstance(raw, int):
                return raw
            if isinstance(raw, str):
                try:
                    return int(raw)
                except ValueError:
                    return None
            return None

        classes_payload = payload.get("classes", []) or []
        classes: List[CompClassConfig] = []
        for item in classes_payload:
            if not isinstance(item, dict):
                continue
            if "emoji_id" in item:
                item = {**item, "emoji_id": _snowflake(item.get("emoji_id"))}
            try:
                classes.append(CompClassConfig(**item))
            except TypeError:
                continue

        signups_payload = payload.get("signups", {}) or {}
        signups: Dict[str, List[int]] = {}
        for class_name, values in signups_payload.items():
            if not isinstance(class_name, str) or not isinstance(values, list):
                continue
            valid: List[int] = []
            for raw in values:
                if isinstance(raw, int):
                    valid.append(raw)
                elif isinstance(raw, str):
                    try:
                        valid.append(int(raw))
                    except ValueError:
                        continue
            signups[class_name] = valid

        post_days_payload = payload.get("post_days")
        post_days: List[int] = []
        if isinstance(post_days_payload, list):
            for raw in post_days_payload:
                candidate: Optional[int] = None
                if isinstance(raw, int):
                    candidate = raw
                elif isinstance(raw, str):
                    try:
                        candidate = int(raw)
                    except ValueError:
                        candidate = None
                if candidate is None:
                    continue
                if 0 <= candidate <= 6 and candidate not in post_days:
                    post_days.append(candidate)

        post_day = payload.get("post_day")
        if post_days:
            post_day = None
        elif isinstance(post_day, str):
            try:
                post_day = int(post_day)
            except ValueError:
                post_day = None
        if isinstance(post_day, int) and 0 <= post_day <= 6:
            post_days.append(post_day)

        timezone_value = payload.get("timezone", "UTC")
        timezone_value = normalise_timezone(timezone_value)
        return cls(
            channel_id=_snowflake(payload.get("channel_id")),
            ping_role_id=_snowflake(payload.get("ping_role_id")),
            post_days=post_days,
            post_time=payload.get("post_time"),
            timezone=timezone_value,
            overview=payload.get("overview", ""),
            classes=classes,
            signups=signups,
            message_id=_snowflake(payload.get("message_id")),
            last_post_at=payload.get("last_post_at"),
        )

    def copy(self, *, include_runtime_fields: bool = True) -> "CompConfig":
        """Return a duplicate of this configuration.

        When ``include_runtime_fields`` is ``False`` transient values such as
        signups, stored message identifiers, and timestamps are stripped. This
        is useful when persisting reusable presets.
        """

        payload = asdict(self)
        if not include_runtime_fields:
            payload["signups"] = {}
            payload["message_id"] = None
            payload["last_post_at"] = None
        return CompConfig.from_dict(payload)


@dataclass
class GuildConfig:
    """Server-specific configuration."""

    moderator_role_ids: List[int]
    guild_role_ids: Dict[str, int] = field(default_factory=dict)
    preferred_guild_role_allowlist: List[int] = field(default_factory=list)
    build_channel_id: Optional[int] = None
    arcdps_channel_id: Optional[int] = None
    update_notes_channel_id: Optional[int] = None
    game_news_channel_id: Optional[int] = None
    audit_channel_id: Optional[int] = None
    audit_gw2_admin_api_key: Optional[str] = None
    audit_gw2_guild_id: Optional[str] = None
    audit_channel_blacklist: List[int] = field(default_factory=list)
    alliance_channel_id: Optional[int] = None
    alliance_guild_id: Optional[str] = None
    alliance_guild_name: Optional[str] = None
    alliance_server_id: Optional[int] = None
    alliance_server_name: Optional[str] = None
    alliance_last_prediction_at: Optional[str] = None
    alliance_last_actual_at: Optional[str] = None
    alliance_prediction_time: Optional[str] = None
    alliance_current_time: Optional[str] = None
    alliance_prediction_day: Optional[int] = None
    alliance_current_day: Optional[int] = None
    alliance_relink_enabled: bool = False
    alliance_relink_last_server: Optional[str] = None
    wvw_lockout_enabled: bool = False
    wvw_lockout_channel_id: Optional[int] = None
    wvw_lockout_lead_minutes: int = 1440
    wvw_lockout_region: Optional[str] = None
    wvw_lockout_last_fired_for: Optional[str] = None
    comp: CompConfig = field(default_factory=CompConfig)
    comp_active_preset: Optional[str] = None
    comp_schedules: List[CompSchedule] = field(default_factory=list)

    @classmethod
    def default(cls) -> "GuildConfig":
        return cls(
            moderator_role_ids=[],
            guild_role_ids={},
            comp=CompConfig(),
            comp_schedules=[],
        )


@dataclass
class CompPreset:
    """Named reusable composition configuration."""

    name: str
    config: CompConfig

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "CompPreset":
        raw_name = payload.get("name")
        if not isinstance(raw_name, str):
            raise ValueError("Preset name must be a string")
        name = raw_name.strip()
        if not name:
            raise ValueError("Preset name cannot be empty")
        config_payload = payload.get("config")
        if not isinstance(config_payload, dict):
            config_payload = {}
        config = CompConfig.from_dict(config_payload)
        return cls(name=name, config=config)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "config": asdict(self.config.copy(include_runtime_fields=False)),
        }


@dataclass
class CompSchedule:
    """Scheduled composition posting configuration."""

    schedule_id: str
    name: str
    preset_name: Optional[str] = None
    post_days: List[int] = field(default_factory=list)
    post_time: Optional[str] = None
    timezone: str = "UTC"
    signups: Dict[str, List[int]] = field(default_factory=dict)
    message_id: Optional[int] = None
    last_post_at: Optional[str] = None

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "CompSchedule":
        raw_id = payload.get("schedule_id") or payload.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            schedule_id = raw_id.strip()
        else:
            schedule_id = uuid.uuid4().hex

        raw_name = payload.get("name")
        if not isinstance(raw_name, str):
            raise ValueError("Schedule name must be a string")
        name = raw_name.strip()
        if not name:
            raise ValueError("Schedule name cannot be empty")

        preset_name = payload.get("preset_name")
        if isinstance(preset_name, str):
            preset_name = preset_name.strip() or None
        else:
            preset_name = None

        post_days_payload = payload.get("post_days")
        post_days: List[int] = []
        if isinstance(post_days_payload, list):
            for raw in post_days_payload:
                candidate: Optional[int] = None
                if isinstance(raw, int):
                    candidate = raw
                elif isinstance(raw, str):
                    try:
                        candidate = int(raw)
                    except ValueError:
                        candidate = None
                if candidate is None:
                    continue
                if 0 <= candidate <= 6 and candidate not in post_days:
                    post_days.append(candidate)

        post_day = payload.get("post_day")
        if post_days:
            post_day = None
        elif isinstance(post_day, str):
            try:
                post_day = int(post_day)
            except ValueError:
                post_day = None
        if isinstance(post_day, int) and 0 <= post_day <= 6:
            post_days.append(post_day)

        timezone_value = payload.get("timezone", "UTC")
        timezone_value = normalise_timezone(timezone_value)

        signups_payload = payload.get("signups", {}) or {}
        signups: Dict[str, List[int]] = {}
        if isinstance(signups_payload, dict):
            for class_name, values in signups_payload.items():
                if not isinstance(class_name, str) or not isinstance(values, list):
                    continue
                valid: List[int] = []
                for raw in values:
                    if isinstance(raw, int):
                        valid.append(raw)
                    elif isinstance(raw, str):
                        try:
                            valid.append(int(raw))
                        except ValueError:
                            continue
                signups[class_name] = valid

        message_raw = payload.get("message_id")
        if isinstance(message_raw, int):
            message_id = message_raw
        elif isinstance(message_raw, str):
            try:
                message_id = int(message_raw)
            except ValueError:
                message_id = None
        else:
            message_id = None

        last_post_at = payload.get("last_post_at")
        if isinstance(last_post_at, str):
            last_post_at = last_post_at.strip() or None
        else:
            last_post_at = None

        post_time_raw = payload.get("post_time")
        if isinstance(post_time_raw, str):
            post_time = post_time_raw.strip() or None
        else:
            post_time = None

        return cls(
            schedule_id=schedule_id,
            name=name,
            preset_name=preset_name,
            post_days=post_days,
            post_time=post_time,
            timezone=timezone_value,
            signups=signups,
            message_id=message_id,
            last_post_at=last_post_at,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "name": self.name,
            "preset_name": self.preset_name,
            "post_days": list(self.post_days),
            "post_time": self.post_time,
            "timezone": self.timezone,
            "signups": self.signups,
            "message_id": self.message_id,
            "last_post_at": self.last_post_at,
        }


@dataclass
class TrackedRelease:
    """A GitHub release the bot has posted and may still edit in place."""

    entry_id: str
    message_id: Optional[int] = None
    content_hash: Optional[str] = None
    first_posted_at: Optional[str] = None  # ISO8601 UTC
    finalized: bool = False


@dataclass
class RssFeedConfig:
    """Persisted configuration for an RSS or Atom feed subscription."""

    name: str
    url: str
    channel_id: int
    last_entry_id: Optional[str] = None
    last_entry_published_at: Optional[str] = None
    seen_entry_ids: List[str] = field(default_factory=list)
    tracked_releases: Dict[str, TrackedRelease] = field(default_factory=dict)
    thumbnail_url: Optional[str] = None


@dataclass
class StreamSubscription:
    """Persisted configuration for a YouTube or Twitch stream subscription."""

    name: str
    platform: str
    channel_id: str
    channel_display_name: str
    discord_channel_id: int
    ping_role_id: Optional[int] = None
    last_vod_id: Optional[str] = None
    last_live_at: Optional[str] = None
    is_live: bool = False


@dataclass
class BuildRecord:
    """Persisted representation of a Guild Wars 2 build."""

    build_id: str
    name: str
    profession: str
    specialization: Optional[str]
    url: Optional[str]
    chat_code: str
    description: Optional[str]
    created_by: int
    created_at: str
    updated_by: int
    updated_at: str
    message_id: Optional[int] = None
    channel_id: Optional[int] = None
    thread_id: Optional[int] = None


@dataclass
class ArcDpsStatus:
    """Persisted information about the latest ArcDPS release."""

    last_checked_at: Optional[str] = None
    last_updated_at: Optional[str] = None


@dataclass
class UpdateNotesStatus:
    """Persisted information about the latest posted game update notes."""

    last_entry_id: Optional[str] = None
    last_entry_published_at: Optional[str] = None


@dataclass
class GameNewsStatus:
    """Per-source record of already-posted entries for the game news feed.

    Keys are source identifiers ("gw2", "gw3"). Each maps to a bounded list of
    recently-seen entry ids (oldest first, newest last). Dedup is membership in
    this set, NOT position relative to a single boundary id — so a source that
    reorders its index (e.g. pins an older article) cannot resurface an
    already-posted entry. Stored independently so one source never disturbs
    another.
    """

    seen_entry_ids: Dict[str, List[str]] = field(default_factory=dict)


@dataclass
class AppKeyInfo:
    """A single AxiVale desktop-app key registered to a guild (multi-key)."""

    id: int
    guild_id: int
    label: str
    created_by: int
    created_at: str
    last_used_at: Optional[str] = None


@dataclass
class BridgeKeyInfo:
    """A channel-scoped AxiBridge report key."""

    id: int
    guild_id: int
    channel_id: int
    created_by: int
    created_at: str
    last_used_at: Optional[str] = None


@dataclass
class ApiKeyRecord:
    """Persisted Guild Wars 2 API key details for a member."""

    name: str
    key: str
    account_name: str = ""
    permissions: List[str] = field(default_factory=list)
    guild_ids: List[str] = field(default_factory=list)
    guild_labels: Dict[str, str] = field(default_factory=dict)
    characters: List[str] = field(default_factory=list)
    created_at: str = field(default_factory=utcnow)
    updated_at: str = field(default_factory=utcnow)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ApiKeyRecord":
        if not isinstance(payload, dict):
            raise ValueError("API key payload must be a dictionary")

        name_raw = payload.get("name")
        if not isinstance(name_raw, str) or not name_raw.strip():
            raise ValueError("API key name must be provided")
        key_raw = payload.get("key")
        if not isinstance(key_raw, str) or not key_raw.strip():
            raise ValueError("API key value must be provided")

        permissions_payload = payload.get("permissions") or []
        permissions: List[str] = []
        if isinstance(permissions_payload, list):
            for value in permissions_payload:
                if isinstance(value, str):
                    cleaned = value.strip()
                    if cleaned:
                        permissions.append(cleaned)

        guilds_payload = payload.get("guild_ids") or []
        guild_ids: List[str] = []
        if isinstance(guilds_payload, list):
            for guild_id in guilds_payload:
                if isinstance(guild_id, str):
                    cleaned = normalise_guild_id(guild_id)
                    if cleaned:
                        guild_ids.append(cleaned)

        labels_payload = payload.get("guild_labels") or {}
        guild_labels: Dict[str, str] = {}
        if isinstance(labels_payload, dict):
            for guild_id, label in labels_payload.items():
                if not isinstance(guild_id, str) or not isinstance(label, str):
                    continue
                gid_clean = normalise_guild_id(guild_id)
                label_clean = label.strip()
                if gid_clean and label_clean:
                    guild_labels[gid_clean] = label_clean

        characters_payload = payload.get("characters") or []
        characters: List[str] = []
        if isinstance(characters_payload, list):
            for character in characters_payload:
                if isinstance(character, str):
                    cleaned = character.strip()
                    if cleaned:
                        characters.append(cleaned)

        account_name_raw = payload.get("account_name")
        account_name = account_name_raw.strip() if isinstance(account_name_raw, str) else ""

        created_at = payload.get("created_at") or utcnow()
        updated_at = payload.get("updated_at") or created_at

        return cls(
            name=name_raw.strip(),
            key=key_raw.strip(),
            account_name=account_name,
            permissions=permissions,
            guild_ids=guild_ids,
            guild_labels=guild_labels,
            characters=characters,
            created_at=created_at,
            updated_at=updated_at,
        )


class ApiKeyStore:
    """SQLite-backed persistence for API keys with query-friendly indexes."""

    def __init__(self, root: Path, key: Optional[str] = None) -> None:
        self.root = root
        self.path = root / "api_keys.sqlite"
        self._key = key or resolve_db_key()
        self._ensure_schema()
        self._migrate_json_stores()

    def _connect(self):
        return connect_encrypted(self.path, self._key, foreign_keys=True)

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    name_normalized TEXT NOT NULL,
                    key TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    permissions TEXT NOT NULL,
                    guild_ids TEXT NOT NULL,
                    guild_labels TEXT NOT NULL DEFAULT '{}',
                    characters TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(guild_id, user_id, name_normalized)
                );
                CREATE TABLE IF NOT EXISTS api_key_guilds (
                    api_key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
                    guild_id TEXT NOT NULL,
                    PRIMARY KEY(api_key_id, guild_id)
                );
                CREATE TABLE IF NOT EXISTS guild_details (
                    guild_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    tag TEXT,
                    label TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS preferred_guild_roles (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(guild_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS app_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT 'default',
                    token_hash TEXT NOT NULL UNIQUE,
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                );
                CREATE TABLE IF NOT EXISTS bridge_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_bridge_keys_guild ON bridge_keys(guild_id);
                CREATE INDEX IF NOT EXISTS idx_app_keys_guild ON app_keys(guild_id);
                CREATE INDEX IF NOT EXISTS idx_api_keys_guild_user ON api_keys(guild_id, user_id);
                CREATE INDEX IF NOT EXISTS idx_api_keys_guild ON api_keys(guild_id);
                CREATE INDEX IF NOT EXISTS idx_api_key_guilds_lookup ON api_key_guilds(guild_id, api_key_id);
                CREATE INDEX IF NOT EXISTS idx_api_key_guilds_api ON api_key_guilds(api_key_id);
                CREATE INDEX IF NOT EXISTS idx_preferred_guild_roles_role ON preferred_guild_roles(guild_id, role_id);
                """
            )

            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(api_keys)").fetchall()
            }
            if "characters" not in columns:
                connection.execute(
                    "ALTER TABLE api_keys ADD COLUMN characters TEXT NOT NULL DEFAULT '[]'"
                )
            if "guild_labels" not in columns:
                connection.execute(
                    "ALTER TABLE api_keys ADD COLUMN guild_labels TEXT NOT NULL DEFAULT '{}'"
                )

            # Migrate app_keys from one-key-per-guild (guild_id PRIMARY KEY) to
            # many-keys-per-guild. SQLite can't drop a PRIMARY KEY in place, so
            # rebuild the table, carrying each existing key over as 'default'.
            app_key_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(app_keys)").fetchall()
            }
            if app_key_columns and "label" not in app_key_columns:
                connection.executescript(
                    """
                    CREATE TABLE app_keys_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        guild_id INTEGER NOT NULL,
                        label TEXT NOT NULL DEFAULT 'default',
                        token_hash TEXT NOT NULL UNIQUE,
                        created_by INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        last_used_at TEXT
                    );
                    INSERT INTO app_keys_new (guild_id, label, token_hash, created_by, created_at)
                        SELECT guild_id, 'default', token_hash, created_by, created_at FROM app_keys;
                    DROP TABLE app_keys;
                    ALTER TABLE app_keys_new RENAME TO app_keys;
                    CREATE INDEX IF NOT EXISTS idx_app_keys_guild ON app_keys(guild_id);
                    """
                )

    def _migrate_json_stores(self) -> None:
        """Import legacy JSON API key stores into SQLite once per guild."""

        for guild_dir in self.root.glob("guild_*"):
            if not guild_dir.is_dir():
                continue
            try:
                guild_id = int(str(guild_dir.name).split("guild_", 1)[1])
            except (IndexError, ValueError):
                continue

            path = guild_dir / "api_keys.json"
            if not path.exists():
                continue

            try:
                payload = self._read_json(path, {})
            except Exception:
                logger.exception("Failed to import legacy API keys for guild %s", guild_id)
                continue

            if not isinstance(payload, dict):
                continue

            # Merge record-by-record: legacy entries fill gaps but never
            # overwrite rows already in SQLite (those are newer). Guilds with
            # some SQLite rows still get their remaining legacy keys imported —
            # an earlier version skipped the whole file in that case, silently
            # stranding pre-SQLite registrations.
            imported = 0
            for user_id_raw, records_payload in payload.items():
                try:
                    user_id = int(user_id_raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(records_payload, list):
                    continue
                existing_names = {
                    record.name.strip().lower()
                    for record in self.get_user_api_keys(guild_id, user_id)
                }
                for item in records_payload:
                    try:
                        record = ApiKeyRecord.from_dict(item)
                    except ValueError:
                        continue
                    if record.name.strip().lower() in existing_names:
                        continue
                    self.upsert_api_key(guild_id, user_id, record)
                    imported += 1
            if imported:
                logger.info(
                    "Imported %s legacy API key(s) for guild %s", imported, guild_id
                )

            # Retire the file so deletions made after this point don't
            # resurrect on the next boot.
            path.rename(path.with_suffix(".json.imported"))

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def get_preferred_guild_role(self, guild_id: int, user_id: int) -> Optional[int]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT role_id FROM preferred_guild_roles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        if not row:
            return None
        try:
            return int(row["role_id"])
        except (TypeError, ValueError):
            return None

    def set_preferred_guild_role(
        self, guild_id: int, user_id: int, role_id: Optional[int]
    ) -> None:
        with self._connect() as connection:
            if role_id is None:
                connection.execute(
                    "DELETE FROM preferred_guild_roles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
                return
            connection.execute(
                """
                INSERT INTO preferred_guild_roles (guild_id, user_id, role_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    role_id = excluded.role_id,
                    updated_at = excluded.updated_at
                """,
                (guild_id, user_id, role_id, utcnow()),
            )

    def clear_preferred_guild_role_for_role(self, guild_id: int, role_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM preferred_guild_roles WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )

    @staticmethod
    def _unique_app_key_label(connection, guild_id: int, desired: str) -> str:
        """Pick a label unique within the guild, suffixing ' 2', ' 3', … on clash."""

        base = (desired or "").strip() or "default"
        taken = {
            str(row["label"]).strip().lower()
            for row in connection.execute(
                "SELECT label FROM app_keys WHERE guild_id = ?", (guild_id,)
            ).fetchall()
        }
        if base.lower() not in taken:
            return base
        n = 2
        while f"{base} {n}".lower() in taken:
            n += 1
        return f"{base} {n}"

    def add_app_key(
        self, guild_id: int, token_hash: str, created_by: int, label: str = "default"
    ) -> AppKeyInfo:
        """Register a new AxiVale app key for a guild without disturbing existing
        ones. The label is made unique within the guild. Returns the new row."""

        created_at = utcnow()
        with self._connect() as connection:
            final_label = self._unique_app_key_label(connection, guild_id, label)
            cursor = connection.execute(
                """
                INSERT INTO app_keys (guild_id, label, token_hash, created_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, final_label, token_hash, created_by, created_at),
            )
            key_id = int(cursor.lastrowid)
        return AppKeyInfo(
            id=key_id,
            guild_id=guild_id,
            label=final_label,
            created_by=created_by,
            created_at=created_at,
        )

    def get_app_key_guild(self, token_hash: str) -> Optional[int]:
        """Return the Discord guild id bound to ``token_hash``, if any."""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT guild_id FROM app_keys WHERE token_hash = ? LIMIT 1",
                (token_hash,),
            ).fetchone()
        return int(row["guild_id"]) if row else None

    def touch_app_key(self, token_hash: str) -> None:
        """Record that a key was just used. Best-effort; never raises."""

        try:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE app_keys SET last_used_at = ? WHERE token_hash = ?",
                    (utcnow(), token_hash),
                )
        except Exception:  # logging-only path; auth must not fail on a stats write
            logger.debug("touch_app_key failed", exc_info=True)

    def list_app_keys(self, guild_id: int) -> List[AppKeyInfo]:
        """All registered app keys for a guild, oldest first."""

        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, guild_id, label, created_by, created_at, last_used_at
                FROM app_keys WHERE guild_id = ? ORDER BY id
                """,
                (guild_id,),
            ).fetchall()
        return [
            AppKeyInfo(
                id=int(row["id"]),
                guild_id=int(row["guild_id"]),
                label=str(row["label"]),
                created_by=int(row["created_by"]),
                created_at=str(row["created_at"]),
                last_used_at=row["last_used_at"],
            )
            for row in rows
        ]

    def revoke_app_key(
        self, guild_id: int, label: Optional[str] = None
    ) -> int:
        """Delete app keys for a guild. With ``label`` (case-insensitive) only that
        key is removed; without it, every key for the guild is removed. Returns the
        number of keys deleted."""

        with self._connect() as connection:
            if label is None:
                cursor = connection.execute(
                    "DELETE FROM app_keys WHERE guild_id = ?", (guild_id,)
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM app_keys WHERE guild_id = ? AND lower(label) = lower(?)",
                    (guild_id, label.strip()),
                )
            return cursor.rowcount

    def add_bridge_key(
        self, guild_id: int, channel_id: int, token_hash: str, created_by: int
    ) -> BridgeKeyInfo:
        """Register a channel-scoped AxiBridge key. Existing keys stay valid."""

        created_at = utcnow()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO bridge_keys
                    (guild_id, channel_id, token_hash, created_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, channel_id, token_hash, created_by, created_at),
            )
            key_id = int(cursor.lastrowid)
        return BridgeKeyInfo(
            id=key_id,
            guild_id=guild_id,
            channel_id=channel_id,
            created_by=created_by,
            created_at=created_at,
        )

    def get_bridge_key_scope(self, token_hash: str) -> tuple[int, int] | None:
        """Return ``(guild_id, channel_id)`` bound to ``token_hash``, if any."""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT guild_id, channel_id FROM bridge_keys WHERE token_hash = ? LIMIT 1",
                (token_hash,),
            ).fetchone()
        return (int(row["guild_id"]), int(row["channel_id"])) if row else None

    def touch_bridge_key(self, token_hash: str) -> None:
        """Record that a bridge key was just used. Best-effort; never raises."""

        try:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE bridge_keys SET last_used_at = ? WHERE token_hash = ?",
                    (utcnow(), token_hash),
                )
        except Exception:  # logging-only path; auth must not fail on a stats write
            logger.debug("touch_bridge_key failed", exc_info=True)

    def list_bridge_keys(self, guild_id: int) -> List[BridgeKeyInfo]:
        """All bridge keys for a guild, oldest first."""

        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, guild_id, channel_id, created_by, created_at, last_used_at
                FROM bridge_keys WHERE guild_id = ? ORDER BY id
                """,
                (guild_id,),
            ).fetchall()
        return [
            BridgeKeyInfo(
                id=int(row["id"]),
                guild_id=int(row["guild_id"]),
                channel_id=int(row["channel_id"]),
                created_by=int(row["created_by"]),
                created_at=str(row["created_at"]),
                last_used_at=row["last_used_at"],
            )
            for row in rows
        ]

    def revoke_bridge_key(self, guild_id: int, key_id: Optional[int] = None) -> int:
        """Delete bridge keys for a guild. With ``key_id`` only that key is removed;
        without it, every key for the guild is removed. Returns rows deleted."""

        with self._connect() as connection:
            if key_id is None:
                cursor = connection.execute(
                    "DELETE FROM bridge_keys WHERE guild_id = ?", (guild_id,)
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM bridge_keys WHERE guild_id = ? AND id = ?",
                    (guild_id, key_id),
                )
            return cursor.rowcount

    @staticmethod
    def _normalise_permissions(permissions: Iterable[str]) -> List[str]:
        seen: set[str] = set()
        cleaned: List[str] = []
        for permission in permissions or []:
            if not isinstance(permission, str):
                continue
            permission_clean = permission.strip()
            if not permission_clean:
                continue
            key = permission_clean.lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(permission_clean)
        return cleaned

    @staticmethod
    def _normalise_guild_ids(guild_ids: Iterable[str]) -> List[str]:
        seen: set[str] = set()
        cleaned: List[str] = []
        for guild_id in guild_ids or []:
            if not isinstance(guild_id, str):
                continue
            normalised = normalise_guild_id(guild_id)
            if not normalised or normalised in seen:
                continue
            seen.add(normalised)
            cleaned.append(normalised)
        return cleaned

    @staticmethod
    def _normalise_characters(characters: Iterable[str]) -> List[str]:
        seen: set[str] = set()
        cleaned: List[str] = []
        for character in characters or []:
            if not isinstance(character, str):
                continue
            name_clean = character.strip()
            if not name_clean:
                continue
            key = name_clean.lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(name_clean)
        return cleaned

    def upsert_guild_details(
        self, details: Mapping[str, Tuple[str, Optional[str]]]
    ) -> None:
        """Store or refresh Guild Wars 2 guild metadata."""

        rows: List[Tuple[str, str, Optional[str], str, str]] = []
        for guild_id, (name, tag) in details.items():
            normalized_id = normalise_guild_id(guild_id)
            name_clean = name.strip()
            tag_clean = tag.strip() if isinstance(tag, str) else None
            if not normalized_id or not name_clean:
                continue
            label = f"{name_clean} [{tag_clean}]" if tag_clean else name_clean
            rows.append((normalized_id, name_clean, tag_clean, label, utcnow()))

        if not rows:
            return

        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO guild_details (guild_id, name, tag, label, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    name=excluded.name,
                    tag=excluded.tag,
                    label=excluded.label,
                    updated_at=excluded.updated_at
                """,
                rows,
            )

    def get_guild_labels(self, guild_ids: Iterable[str]) -> Dict[str, str]:
        """Return cached guild labels for the provided guild IDs."""

        normalized = [gid for gid in (normalise_guild_id(gid) for gid in guild_ids) if gid]
        if not normalized:
            return {}

        placeholders = ",".join("?" for _ in normalized)
        query = f"SELECT guild_id, label FROM guild_details WHERE guild_id IN ({placeholders})"

        with self._connect() as connection:
            rows = connection.execute(query, normalized).fetchall()

        return {row["guild_id"]: row["label"] for row in rows}

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ApiKeyRecord:
        permissions = json.loads(row["permissions"]) if row["permissions"] else []
        guild_ids = json.loads(row["guild_ids"]) if row["guild_ids"] else []
        guild_labels = (
            json.loads(row["guild_labels"])
            if "guild_labels" in row.keys() and row["guild_labels"]
            else {}
        )
        characters = (
            json.loads(row["characters"])
            if "characters" in row.keys() and row["characters"]
            else []
        )
        return ApiKeyRecord(
            name=row["name"],
            key=row["key"],
            account_name=row["account_name"],
            permissions=permissions,
            guild_ids=guild_ids,
            guild_labels=guild_labels,
            characters=characters,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _persist_guild_links(
        self, connection: sqlite3.Connection, api_key_id: int, guild_ids: Sequence[str]
    ) -> None:
        connection.executemany(
            "INSERT OR IGNORE INTO api_key_guilds (api_key_id, guild_id) VALUES (?, ?)",
            [(api_key_id, guild_id) for guild_id in guild_ids],
        )

    def _fetch_records(self, query: str, params: Sequence[Any]) -> List[ApiKeyRecord]:
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def get_user_api_keys(self, guild_id: int, user_id: int) -> List[ApiKeyRecord]:
        return self._fetch_records(
            "SELECT * FROM api_keys WHERE guild_id = ? AND user_id = ? ORDER BY name_normalized",
            (guild_id, user_id),
        )

    def save_user_api_keys(
        self, guild_id: int, user_id: int, records: List[ApiKeyRecord]
    ) -> None:
        normalised_records = [
            ApiKeyRecord(
                name=record.name.strip(),
                key=record.key.strip(),
                account_name=record.account_name.strip(),
                permissions=self._normalise_permissions(record.permissions),
                guild_ids=self._normalise_guild_ids(record.guild_ids),
                guild_labels={
                    gid: label.strip()
                    for gid, label in (record.guild_labels or {}).items()
                    if normalise_guild_id(gid) and isinstance(label, str) and label.strip()
                },
                characters=self._normalise_characters(record.characters),
                created_at=record.created_at,
                updated_at=utcnow(),
            )
            for record in records
            if record.name.strip() and record.key.strip()
        ]

        with self._connect() as connection:
            connection.execute(
                "DELETE FROM api_keys WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
            for record in normalised_records:
                cursor = connection.execute(
                    """
                    INSERT INTO api_keys (
                        guild_id, user_id, name, name_normalized, key, account_name,
                        permissions, guild_ids, guild_labels, characters, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guild_id,
                        user_id,
                        record.name,
                        record.name.lower(),
                        record.key,
                        record.account_name,
                        json.dumps(self._normalise_permissions(record.permissions)),
                        json.dumps(self._normalise_guild_ids(record.guild_ids)),
                        json.dumps(record.guild_labels),
                        json.dumps(self._normalise_characters(record.characters)),
                        record.created_at,
                        record.updated_at,
                    ),
                )
                api_key_id = cursor.lastrowid
                self._persist_guild_links(
                    connection, api_key_id, self._normalise_guild_ids(record.guild_ids)
                )

    def find_api_key(self, guild_id: int, user_id: int, name: str) -> Optional[ApiKeyRecord]:
        results = self._fetch_records(
            """
            SELECT * FROM api_keys
            WHERE guild_id = ? AND user_id = ? AND name_normalized = ?
            LIMIT 1
            """,
            (guild_id, user_id, name.lower()),
        )
        return results[0] if results else None

    def upsert_api_key(self, guild_id: int, user_id: int, record: ApiKeyRecord) -> None:
        permissions = self._normalise_permissions(record.permissions)
        guild_ids = self._normalise_guild_ids(record.guild_ids)
        name_normalized = record.name.strip().lower()
        account_name = record.account_name.strip()
        key_value = record.key.strip()
        guild_labels = {
            gid: label.strip()
            for gid, label in (record.guild_labels or {}).items()
            if normalise_guild_id(gid) and isinstance(label, str) and label.strip()
        }
        characters = self._normalise_characters(record.characters)
        if not name_normalized or not key_value:
            return

        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT id, created_at FROM api_keys
                WHERE guild_id = ? AND user_id = ? AND name_normalized = ?
                LIMIT 1
                """,
                (guild_id, user_id, name_normalized),
            ).fetchone()

            if existing:
                created_at = existing["created_at"] or record.created_at
                connection.execute(
                    """
                    UPDATE api_keys
                    SET name = ?, key = ?, account_name = ?, permissions = ?, guild_ids = ?,
                        guild_labels = ?, characters = ?, updated_at = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (
                        record.name.strip(),
                        key_value,
                        account_name,
                        json.dumps(permissions),
                        json.dumps(guild_ids),
                        json.dumps(guild_labels),
                        json.dumps(characters),
                        utcnow(),
                        created_at,
                        existing["id"],
                    ),
                )
                connection.execute(
                    "DELETE FROM api_key_guilds WHERE api_key_id = ?", (existing["id"],)
                )
                self._persist_guild_links(connection, existing["id"], guild_ids)
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO api_keys (
                        guild_id, user_id, name, name_normalized, key, account_name,
                        permissions, guild_ids, guild_labels, characters, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guild_id,
                        user_id,
                        record.name.strip(),
                        name_normalized,
                        key_value,
                        account_name,
                        json.dumps(permissions),
                        json.dumps(guild_ids),
                        json.dumps(guild_labels),
                        json.dumps(characters),
                        record.created_at,
                        utcnow(),
                    ),
                )
                api_key_id = cursor.lastrowid
                self._persist_guild_links(connection, api_key_id, guild_ids)

    def delete_api_key(self, guild_id: int, user_id: int, name: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM api_keys WHERE guild_id = ? AND user_id = ? AND name_normalized = ?",
                (guild_id, user_id, name.lower()),
            )
            return cursor.rowcount > 0

    def query_api_keys(
        self,
        *,
        guild_id: Optional[int] = None,
        user_id: Optional[int] = None,
        gw2_guild_id: Optional[str] = None,
    ) -> List[Tuple[int, int, ApiKeyRecord]]:
        """Return API keys matching the provided filters for reporting."""

        if guild_id is None:
            raise ValueError("A Discord guild_id is required to query API keys safely")

        clauses: List[str] = ["ak.guild_id = ?"]
        params: List[Any] = [guild_id]
        joins: List[str] = []

        if user_id is not None:
            clauses.append("ak.user_id = ?")
            params.append(user_id)
        if gw2_guild_id:
            joins.append("INNER JOIN api_key_guilds g ON g.api_key_id = ak.id")
            clauses.append("g.guild_id = ?")
            params.append(normalise_guild_id(gw2_guild_id))

        where_clause = f"WHERE {' AND '.join(clauses)}"
        join_clause = " ".join(joins)
        query = (
            "SELECT ak.* FROM api_keys ak "
            f"{join_clause} "
            f"{where_clause} "
            "ORDER BY ak.guild_id, ak.user_id, ak.name_normalized"
        )

        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()

        return [
            (row["guild_id"], row["user_id"], self._row_to_record(row))
            for row in rows
        ]

    def all_api_keys(self) -> List[Tuple[int, int, ApiKeyRecord]]:
        """Return every stored API key across all guilds."""

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM api_keys ORDER BY guild_id, user_id, name_normalized"
            ).fetchall()

        return [
            (row["guild_id"], row["user_id"], self._row_to_record(row))
            for row in rows
        ]

    def match_key_holders(self, account_names: Iterable[str]) -> Dict[str, bool]:
        """Map each account name to whether ANY stored key (any Discord guild)
        belongs to it. Existence only — never returns key rows or which guild
        the registration lives in."""

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT lower(account_name) AS n FROM api_keys"
            ).fetchall()
        known = {row["n"] for row in rows}
        return {name: name.lower() in known for name in account_names}

    def all_gw2_guild_ids(self) -> List[str]:
        """Return all distinct Guild Wars 2 guild IDs referenced by stored keys."""

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT guild_id FROM api_key_guilds ORDER BY guild_id"
            ).fetchall()

        return [row["guild_id"] for row in rows if row["guild_id"]]

    def count_api_keys(self, guild_id: int) -> int:
        """Return the number of API keys registered for the given guild."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM api_keys WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            return row[0] if row else 0

    def clear_guild_details(self) -> None:
        """Remove all cached guild details."""

        with self._connect() as connection:
            connection.execute("DELETE FROM guild_details")


class AuditStore:
    """SQLite-backed audit log storage per Discord guild."""

    def __init__(self, root: Path, key: Optional[str] = None) -> None:
        self.root = root
        self.path = root / "audit.sqlite"
        self._key = key or resolve_db_key()
        self._ensure_schema()

    def _connect(self):
        return connect_encrypted(self.path, self._key)

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS discord_audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id INTEGER,
                    actor_name TEXT,
                    actor_name_normalized TEXT,
                    target_id INTEGER,
                    target_name TEXT,
                    target_name_normalized TEXT,
                    details TEXT,
                    channel_id TEXT,
                    channel_name TEXT,
                    actor_is_bot INTEGER,
                    target_type TEXT
                );
                CREATE TABLE IF NOT EXISTS gw2_audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    log_id INTEGER,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    user TEXT,
                    user_normalized TEXT,
                    details TEXT
                );
                CREATE TABLE IF NOT EXISTS gw2_sync_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_log_id INTEGER,
                    last_checked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_discord_audit_actor_id ON discord_audit_events(actor_id);
                CREATE INDEX IF NOT EXISTS idx_discord_audit_target_id ON discord_audit_events(target_id);
                CREATE INDEX IF NOT EXISTS idx_discord_audit_actor_name ON discord_audit_events(actor_name_normalized);
                CREATE INDEX IF NOT EXISTS idx_discord_audit_target_name ON discord_audit_events(target_name_normalized);
                CREATE INDEX IF NOT EXISTS idx_gw2_audit_user ON gw2_audit_events(user_normalized);
                CREATE INDEX IF NOT EXISTS idx_gw2_audit_log_id ON gw2_audit_events(log_id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_gw2_audit_log_unique ON gw2_audit_events(log_id);
                """
            )
            self._migrate_discord_columns(connection)

    @staticmethod
    def _migrate_discord_columns(connection) -> None:
        existing = {
            row["name"] for row in connection.execute("PRAGMA table_info(discord_audit_events)")
        }
        for column, ddl in (
            ("channel_id", "channel_id TEXT"),
            ("channel_name", "channel_name TEXT"),
            ("actor_is_bot", "actor_is_bot INTEGER"),
            ("target_type", "target_type TEXT"),
        ):
            if column not in existing:
                connection.execute(f"ALTER TABLE discord_audit_events ADD COLUMN {ddl}")

    @staticmethod
    def _normalise_name(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        return str(value).strip().casefold()

    def add_discord_event(
        self,
        *,
        created_at: str,
        event_type: str,
        actor_id: Optional[int],
        actor_name: Optional[str],
        target_id: Optional[int],
        target_name: Optional[str],
        details: Optional[str],
        channel_id: Optional[str] = None,
        channel_name: Optional[str] = None,
        actor_is_bot: Optional[bool] = None,
        target_type: Optional[str] = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO discord_audit_events (
                    created_at,
                    event_type,
                    actor_id,
                    actor_name,
                    actor_name_normalized,
                    target_id,
                    target_name,
                    target_name_normalized,
                    details,
                    channel_id,
                    channel_name,
                    actor_is_bot,
                    target_type
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    event_type,
                    actor_id,
                    actor_name,
                    self._normalise_name(actor_name),
                    target_id,
                    target_name,
                    self._normalise_name(target_name),
                    details,
                    channel_id,
                    channel_name,
                    None if actor_is_bot is None else int(actor_is_bot),
                    target_type,
                ),
            )

    def query_discord_events(
        self,
        *,
        user_id: Optional[int] = None,
        user_query: Optional[str] = None,
        limit: int = 25,
    ) -> List[sqlite3.Row]:
        limit = max(1, min(limit, 100))
        with self._connect() as connection:
            if user_id is not None:
                rows = connection.execute(
                    """
                    SELECT * FROM discord_audit_events
                    WHERE actor_id = ? OR target_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (user_id, user_id, limit),
                ).fetchall()
            else:
                query = self._normalise_name(user_query) or ""
                like = f"%{query}%"
                rows = connection.execute(
                    """
                    SELECT * FROM discord_audit_events
                    WHERE actor_name_normalized LIKE ? OR target_name_normalized LIKE ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (like, like, limit),
                ).fetchall()
        return rows

    def query_discord_events_filtered(
        self,
        *,
        event_type: Optional[str] = None,
        actor: Optional[str] = None,
        target: Optional[str] = None,
        limit: int = 50,
        since_id: Optional[int] = None,
    ) -> List[sqlite3.Row]:
        """Query Discord audit events with optional API-style filters.

        ``actor``/``target`` match by exact id when numeric, otherwise by
        case-insensitive name substring (mirrors ``query_discord_events``).
        """
        limit = max(1, min(limit, 200))
        clauses: List[str] = []
        params: List[Any] = []
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        for id_column, name_column, value in (
            ("actor_id", "actor_name_normalized", actor),
            ("target_id", "target_name_normalized", target),
        ):
            if not value:
                continue
            if value.isdigit():
                clauses.append(f"{id_column} = ?")
                params.append(int(value))
            else:
                clauses.append(f"{name_column} LIKE ?")
                params.append(f"%{self._normalise_name(value)}%")
        if since_id is not None:
            clauses.append("id > ?")
            params.append(since_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY id ASC" if since_id is not None else "ORDER BY created_at DESC, id DESC"
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM discord_audit_events
                {where}
                {order}
                LIMIT ?
                """,
                params,
            ).fetchall()
        return rows

    def query_gw2_events_filtered(
        self,
        *,
        event_type: Optional[str] = None,
        user: Optional[str] = None,
        limit: int = 50,
        since_log_id: Optional[int] = None,
    ) -> List[sqlite3.Row]:
        """Query GW2 audit events with optional API-style filters."""
        limit = max(1, min(limit, 200))
        clauses: List[str] = []
        params: List[Any] = []
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if user:
            clauses.append("user_normalized LIKE ?")
            params.append(f"%{self._normalise_name(user)}%")
        if since_log_id is not None:
            clauses.append("log_id > ?")
            params.append(since_log_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM gw2_audit_events
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return rows

    def add_gw2_event(
        self,
        *,
        created_at: str,
        event_type: str,
        user: Optional[str],
        details: Optional[str],
        log_id: Optional[int],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO gw2_audit_events (
                    log_id,
                    created_at,
                    event_type,
                    user,
                    user_normalized,
                    details
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    log_id,
                    created_at,
                    event_type,
                    user,
                    self._normalise_name(user),
                    details,
                ),
            )

    def purge_events_before(self, cutoff: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM discord_audit_events WHERE created_at < ?",
                (cutoff,),
            )
            connection.execute(
                "DELETE FROM gw2_audit_events WHERE created_at < ?",
                (cutoff,),
            )

    def query_gw2_events(
        self,
        *,
        user_query: Optional[str] = None,
        limit: int = 25,
    ) -> List[sqlite3.Row]:
        limit = max(1, min(limit, 100))
        query = self._normalise_name(user_query) or ""
        like = f"%{query}%"
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM gw2_audit_events
                WHERE user_normalized LIKE ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (like, limit),
            ).fetchall()
        return rows

    def get_gw2_last_log_id(self) -> Optional[int]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT last_log_id FROM gw2_sync_state WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return row["last_log_id"]

    def set_gw2_last_log_id(self, log_id: Optional[int], checked_at: Optional[str]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO gw2_sync_state (id, last_log_id, last_checked_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_log_id = excluded.last_log_id,
                    last_checked_at = excluded.last_checked_at
                """,
                (log_id, checked_at),
            )


class StorageManager:
    """Handle isolated storage per guild to respect data privacy."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._db_key = resolve_db_key()
        migrate_data_dir(self.root, self._db_key)
        self.api_key_store = ApiKeyStore(self.root, self._db_key)
        self._audit_stores: Dict[int, AuditStore] = {}

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------
    def _guild_path(self, guild_id: int) -> Path:
        guild_path = self.root / f"guild_{guild_id}"
        guild_path.mkdir(exist_ok=True)
        return guild_path

    def get_audit_store(self, guild_id: int) -> AuditStore:
        store = self._audit_stores.get(guild_id)
        if store is None:
            store = AuditStore(self._guild_path(guild_id), self._db_key)
            self._audit_stores[guild_id] = store
        return store

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def _write_json(self, path: Path, data: Any) -> None:
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmp, path)

    @staticmethod
    def _normalise_channel_ids(channel_ids: Iterable[object]) -> List[int]:
        seen: set[int] = set()
        cleaned: List[int] = []
        for entry in channel_ids or []:
            if isinstance(entry, bool):
                continue
            if isinstance(entry, int):
                value = entry
            elif isinstance(entry, str):
                try:
                    value = int(entry)
                except ValueError:
                    continue
            else:
                continue
            if value in seen:
                continue
            seen.add(value)
            cleaned.append(value)
        return cleaned

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def get_config(self, guild_id: int) -> GuildConfig:
        path = self._guild_path(guild_id) / "config.json"
        payload = self._read_json(path, None)
        if not payload:
            return GuildConfig.default()
        payload = dict(payload)
        guild_role_ids = payload.get("guild_role_ids")
        if isinstance(guild_role_ids, dict):
            cleaned_roles: Dict[str, int] = {}
            for guild_key, role_id in guild_role_ids.items():
                if not isinstance(guild_key, str):
                    continue
                if isinstance(role_id, bool):
                    continue
                key_clean = normalise_guild_id(guild_key)
                if not key_clean:
                    continue
                if isinstance(role_id, int):
                    cleaned_roles[key_clean] = role_id
                elif isinstance(role_id, str):
                    try:
                        cleaned_roles[key_clean] = int(role_id)
                    except ValueError:
                        continue
            payload["guild_role_ids"] = cleaned_roles
        else:
            payload["guild_role_ids"] = {}
        legacy_blacklist = payload.pop("preferred_guild_role_blacklist", None)
        preferred_allowlist = payload.get("preferred_guild_role_allowlist") or legacy_blacklist
        if isinstance(preferred_allowlist, list):
            cleaned_allowlist: List[int] = []
            seen: set[int] = set()
            for role_id in preferred_allowlist:
                if isinstance(role_id, bool):
                    continue
                if isinstance(role_id, int):
                    value = role_id
                elif isinstance(role_id, str):
                    try:
                        value = int(role_id)
                    except ValueError:
                        continue
                else:
                    continue
                if value in seen:
                    continue
                cleaned_allowlist.append(value)
                seen.add(value)
            payload["preferred_guild_role_allowlist"] = cleaned_allowlist
        else:
            payload["preferred_guild_role_allowlist"] = []
        comp_payload = payload.get("comp")
        if isinstance(comp_payload, dict):
            payload["comp"] = CompConfig.from_dict(comp_payload)
        else:
            payload["comp"] = CompConfig()
        active_preset = payload.get("comp_active_preset")
        if isinstance(active_preset, str):
            payload["comp_active_preset"] = active_preset.strip() or None
        else:
            payload["comp_active_preset"] = None
        comp_schedules_payload = payload.get("comp_schedules")
        schedules: List[CompSchedule] = []
        has_schedule_payload = isinstance(comp_schedules_payload, list)
        migrated_schedules = False
        if has_schedule_payload:
            for item in comp_schedules_payload:
                if not isinstance(item, dict):
                    continue
                try:
                    schedules.append(CompSchedule.from_dict(item))
                except ValueError:
                    continue
        if not has_schedule_payload and not schedules:
            legacy_comp = payload["comp"]
            has_legacy_schedule = bool(legacy_comp.post_days and legacy_comp.post_time)
            has_legacy_runtime = bool(legacy_comp.message_id or legacy_comp.signups)
            if has_legacy_schedule or has_legacy_runtime:
                schedules.append(
                    CompSchedule(
                        schedule_id=uuid.uuid4().hex,
                        name="Default schedule",
                        preset_name=payload.get("comp_active_preset"),
                        post_days=list(legacy_comp.post_days),
                        post_time=legacy_comp.post_time,
                        timezone=legacy_comp.timezone,
                        signups=legacy_comp.signups,
                        message_id=legacy_comp.message_id,
                        last_post_at=legacy_comp.last_post_at,
                    )
                )
                migrated_schedules = True
                legacy_comp.signups = {}
                legacy_comp.message_id = None
                legacy_comp.last_post_at = None
        payload["comp_schedules"] = schedules
        audit_channel_id = payload.get("audit_channel_id")
        if isinstance(audit_channel_id, int):
            payload["audit_channel_id"] = audit_channel_id
        elif isinstance(audit_channel_id, str):
            try:
                payload["audit_channel_id"] = int(audit_channel_id)
            except ValueError:
                payload["audit_channel_id"] = None
        else:
            payload["audit_channel_id"] = None
        audit_gw2_admin_api_key = payload.get("audit_gw2_admin_api_key")
        if isinstance(audit_gw2_admin_api_key, str):
            cleaned = audit_gw2_admin_api_key.strip()
            payload["audit_gw2_admin_api_key"] = cleaned or None
        else:
            payload["audit_gw2_admin_api_key"] = None
        audit_gw2_guild_id = payload.get("audit_gw2_guild_id")
        if isinstance(audit_gw2_guild_id, str):
            cleaned = normalise_guild_id(audit_gw2_guild_id)
            payload["audit_gw2_guild_id"] = cleaned or None
        else:
            payload["audit_gw2_guild_id"] = None
        raw_blacklist = payload.get("audit_channel_blacklist")
        if isinstance(raw_blacklist, list):
            payload["audit_channel_blacklist"] = self._normalise_channel_ids(
                raw_blacklist
            )
        else:
            payload["audit_channel_blacklist"] = []
        alliance_channel_id = payload.get("alliance_channel_id")
        if isinstance(alliance_channel_id, int):
            payload["alliance_channel_id"] = alliance_channel_id
        elif isinstance(alliance_channel_id, str):
            try:
                payload["alliance_channel_id"] = int(alliance_channel_id)
            except ValueError:
                payload["alliance_channel_id"] = None
        else:
            payload["alliance_channel_id"] = None
        alliance_server_id = payload.get("alliance_server_id")
        if isinstance(alliance_server_id, int):
            payload["alliance_server_id"] = alliance_server_id
        elif isinstance(alliance_server_id, str):
            try:
                payload["alliance_server_id"] = int(alliance_server_id)
            except ValueError:
                payload["alliance_server_id"] = None
        else:
            payload["alliance_server_id"] = None
        alliance_guild_id = payload.get("alliance_guild_id")
        if isinstance(alliance_guild_id, str):
            cleaned = normalise_guild_id(alliance_guild_id)
            payload["alliance_guild_id"] = cleaned or None
        else:
            payload["alliance_guild_id"] = None
        alliance_guild_name = payload.get("alliance_guild_name")
        if isinstance(alliance_guild_name, str):
            payload["alliance_guild_name"] = alliance_guild_name.strip() or None
        else:
            payload["alliance_guild_name"] = None
        alliance_server_name = payload.get("alliance_server_name")
        if isinstance(alliance_server_name, str):
            payload["alliance_server_name"] = alliance_server_name.strip() or None
        else:
            payload["alliance_server_name"] = None
        alliance_prediction_time = payload.get("alliance_prediction_time")
        if isinstance(alliance_prediction_time, str):
            payload["alliance_prediction_time"] = alliance_prediction_time.strip() or None
        else:
            payload["alliance_prediction_time"] = None
        alliance_current_time = payload.get("alliance_current_time")
        if isinstance(alliance_current_time, str):
            payload["alliance_current_time"] = alliance_current_time.strip() or None
        else:
            payload["alliance_current_time"] = None
        alliance_prediction_day = payload.get("alliance_prediction_day")
        if isinstance(alliance_prediction_day, int) and 0 <= alliance_prediction_day <= 6:
            payload["alliance_prediction_day"] = alliance_prediction_day
        elif isinstance(alliance_prediction_day, str):
            try:
                day_value = int(alliance_prediction_day)
            except ValueError:
                payload["alliance_prediction_day"] = None
            else:
                payload["alliance_prediction_day"] = day_value if 0 <= day_value <= 6 else None
        else:
            payload["alliance_prediction_day"] = None
        alliance_current_day = payload.get("alliance_current_day")
        if isinstance(alliance_current_day, int) and 0 <= alliance_current_day <= 6:
            payload["alliance_current_day"] = alliance_current_day
        elif isinstance(alliance_current_day, str):
            try:
                day_value = int(alliance_current_day)
            except ValueError:
                payload["alliance_current_day"] = None
            else:
                payload["alliance_current_day"] = day_value if 0 <= day_value <= 6 else None
        else:
            payload["alliance_current_day"] = None
        relink_enabled = payload.get("alliance_relink_enabled")
        payload["alliance_relink_enabled"] = bool(relink_enabled) if isinstance(relink_enabled, bool) else False
        relink_last_server = payload.get("alliance_relink_last_server")
        if isinstance(relink_last_server, str):
            payload["alliance_relink_last_server"] = relink_last_server.strip() or None
        else:
            payload["alliance_relink_last_server"] = None
        lockout_enabled = payload.get("wvw_lockout_enabled")
        payload["wvw_lockout_enabled"] = (
            bool(lockout_enabled) if isinstance(lockout_enabled, bool) else False
        )
        lockout_channel_id = payload.get("wvw_lockout_channel_id")
        if isinstance(lockout_channel_id, int):
            payload["wvw_lockout_channel_id"] = lockout_channel_id
        elif isinstance(lockout_channel_id, str):
            try:
                payload["wvw_lockout_channel_id"] = int(lockout_channel_id)
            except ValueError:
                payload["wvw_lockout_channel_id"] = None
        else:
            payload["wvw_lockout_channel_id"] = None
        lockout_lead = payload.get("wvw_lockout_lead_minutes")
        if isinstance(lockout_lead, bool):
            lockout_lead = None
        elif isinstance(lockout_lead, str):
            try:
                lockout_lead = int(lockout_lead)
            except ValueError:
                lockout_lead = None
        if isinstance(lockout_lead, int):
            payload["wvw_lockout_lead_minutes"] = max(5, lockout_lead)
        else:
            payload["wvw_lockout_lead_minutes"] = 1440
        lockout_region = payload.get("wvw_lockout_region")
        if isinstance(lockout_region, str) and lockout_region.strip().lower() in ("na", "eu"):
            payload["wvw_lockout_region"] = lockout_region.strip().lower()
        else:
            payload["wvw_lockout_region"] = None
        lockout_last = payload.get("wvw_lockout_last_fired_for")
        if isinstance(lockout_last, str) and lockout_last.strip():
            payload["wvw_lockout_last_fired_for"] = lockout_last.strip()
        else:
            payload["wvw_lockout_last_fired_for"] = None
        config = GuildConfig(**payload)
        if migrated_schedules:
            logger.info(
                "Migrated legacy comp schedule for guild %s to comp_schedules",
                guild_id,
            )
            self.save_config(guild_id, config)
        return config

    def save_config(self, guild_id: int, config: GuildConfig) -> None:
        if config.comp:
            config.comp.timezone = normalise_timezone(config.comp.timezone)
        if config.comp_active_preset:
            cleaned = str(config.comp_active_preset).strip()
            config.comp_active_preset = cleaned or None
        if config.comp_schedules:
            cleaned_schedules: List[CompSchedule] = []
            seen_ids: set[str] = set()
            for schedule in config.comp_schedules:
                if not isinstance(schedule, CompSchedule):
                    continue
                schedule_id = str(schedule.schedule_id).strip() if schedule.schedule_id else ""
                if not schedule_id or schedule_id in seen_ids:
                    schedule_id = uuid.uuid4().hex
                schedule.schedule_id = schedule_id
                seen_ids.add(schedule_id)
                name = str(schedule.name).strip() if schedule.name else ""
                if not name:
                    continue
                schedule.name = name
                if schedule.preset_name is not None:
                    preset_clean = str(schedule.preset_name).strip()
                    schedule.preset_name = preset_clean or None
                schedule.timezone = normalise_timezone(schedule.timezone)
                if schedule.post_time is not None:
                    time_clean = str(schedule.post_time).strip()
                    schedule.post_time = time_clean or None
                post_days: List[int] = []
                for raw in schedule.post_days or []:
                    candidate: Optional[int] = None
                    if isinstance(raw, int):
                        candidate = raw
                    elif isinstance(raw, str):
                        try:
                            candidate = int(raw)
                        except ValueError:
                            candidate = None
                    if candidate is None or not 0 <= candidate <= 6:
                        continue
                    if candidate not in post_days:
                        post_days.append(candidate)
                schedule.post_days = post_days
                if schedule.message_id is not None:
                    try:
                        schedule.message_id = int(schedule.message_id)
                    except (TypeError, ValueError):
                        schedule.message_id = None
                signups_clean: Dict[str, List[int]] = {}
                if schedule.signups:
                    for class_name, values in schedule.signups.items():
                        if not isinstance(class_name, str) or not isinstance(values, list):
                            continue
                        valid: List[int] = []
                        for raw in values:
                            if isinstance(raw, int):
                                valid.append(raw)
                            elif isinstance(raw, str):
                                try:
                                    valid.append(int(raw))
                                except ValueError:
                                    continue
                        signups_clean[class_name] = valid
                schedule.signups = signups_clean
                if schedule.last_post_at is not None:
                    cleaned_last = str(schedule.last_post_at).strip()
                    schedule.last_post_at = cleaned_last or None
                cleaned_schedules.append(schedule)
            config.comp_schedules = cleaned_schedules
        if config.guild_role_ids:
            cleaned_roles: Dict[str, int] = {}
            for guild_key, role_id in config.guild_role_ids.items():
                if not isinstance(guild_key, str):
                    continue
                guild_key = normalise_guild_id(guild_key)
                if not guild_key:
                    continue
                if isinstance(role_id, bool):
                    continue
                if isinstance(role_id, int):
                    cleaned_roles[guild_key] = role_id
                elif isinstance(role_id, str):
                    try:
                        cleaned_roles[guild_key] = int(role_id)
                    except ValueError:
                        continue
            config.guild_role_ids = cleaned_roles
        if config.preferred_guild_role_allowlist:
            cleaned_allowlist: List[int] = []
            seen: set[int] = set()
            for role_id in config.preferred_guild_role_allowlist:
                if isinstance(role_id, bool):
                    continue
                if isinstance(role_id, int):
                    value = role_id
                elif isinstance(role_id, str):
                    try:
                        value = int(role_id)
                    except ValueError:
                        continue
                else:
                    continue
                if value in seen:
                    continue
                cleaned_allowlist.append(value)
                seen.add(value)
            config.preferred_guild_role_allowlist = cleaned_allowlist
        if config.alliance_guild_id:
            cleaned_guild_id = normalise_guild_id(config.alliance_guild_id)
            config.alliance_guild_id = cleaned_guild_id or None
        if config.alliance_guild_name:
            cleaned_name = str(config.alliance_guild_name).strip()
            config.alliance_guild_name = cleaned_name or None
        if config.alliance_server_name:
            cleaned_server = str(config.alliance_server_name).strip()
            config.alliance_server_name = cleaned_server or None
        if config.alliance_prediction_time:
            cleaned_time = str(config.alliance_prediction_time).strip()
            config.alliance_prediction_time = cleaned_time or None
        if config.alliance_current_time:
            cleaned_time = str(config.alliance_current_time).strip()
            config.alliance_current_time = cleaned_time or None
        if config.alliance_prediction_day is not None:
            if isinstance(config.alliance_prediction_day, int) and 0 <= config.alliance_prediction_day <= 6:
                config.alliance_prediction_day = int(config.alliance_prediction_day)
            else:
                config.alliance_prediction_day = None
        if config.alliance_current_day is not None:
            if isinstance(config.alliance_current_day, int) and 0 <= config.alliance_current_day <= 6:
                config.alliance_current_day = int(config.alliance_current_day)
            else:
                config.alliance_current_day = None
        if config.audit_channel_id is not None:
            try:
                config.audit_channel_id = int(config.audit_channel_id)
            except (TypeError, ValueError):
                config.audit_channel_id = None
        if config.audit_gw2_admin_api_key is not None:
            cleaned = str(config.audit_gw2_admin_api_key).strip()
            config.audit_gw2_admin_api_key = cleaned or None
        if config.audit_gw2_guild_id is not None:
            cleaned = normalise_guild_id(str(config.audit_gw2_guild_id))
            config.audit_gw2_guild_id = cleaned or None
        if isinstance(config.audit_channel_blacklist, list):
            config.audit_channel_blacklist = self._normalise_channel_ids(
                config.audit_channel_blacklist
            )
        else:
            config.audit_channel_blacklist = []
        if config.alliance_channel_id is not None:
            try:
                config.alliance_channel_id = int(config.alliance_channel_id)
            except (TypeError, ValueError):
                config.alliance_channel_id = None
        if config.alliance_server_id is not None:
            try:
                config.alliance_server_id = int(config.alliance_server_id)
            except (TypeError, ValueError):
                config.alliance_server_id = None
        path = self._guild_path(guild_id) / "config.json"
        self._write_json(path, asdict(config))

    # ------------------------------------------------------------------
    # Guild audit cache
    # ------------------------------------------------------------------
    def get_audit_key_cache(self, guild_id: int) -> Dict[str, str]:
        path = self._guild_path(guild_id) / "audit_key_cache.json"
        payload = self._read_json(path, {})
        if not isinstance(payload, dict):
            return {}
        cleaned: Dict[str, str] = {}
        for raw_guild_id, raw_key in payload.items():
            if not isinstance(raw_guild_id, str) or not isinstance(raw_key, str):
                continue
            guild_key = normalise_guild_id(raw_guild_id)
            if not guild_key:
                continue
            key_value = raw_key.strip()
            if not key_value:
                continue
            cleaned[guild_key] = key_value
        return cleaned

    def save_audit_key_cache(self, guild_id: int, cache: Mapping[str, str]) -> None:
        path = self._guild_path(guild_id) / "audit_key_cache.json"
        payload: Dict[str, str] = {}
        for raw_guild_id, raw_key in cache.items():
            if not isinstance(raw_guild_id, str) or not isinstance(raw_key, str):
                continue
            guild_key = normalise_guild_id(raw_guild_id)
            if not guild_key:
                continue
            key_value = raw_key.strip()
            if not key_value:
                continue
            payload[guild_key] = key_value
        self._write_json(path, payload)

    def get_audit_gw2_api_keys(self, guild_id: int) -> Dict[str, str]:
        path = self._guild_path(guild_id) / "audit_gw2_api_keys.json"
        payload = self._read_json(path, {})
        if not isinstance(payload, dict):
            return {}
        cleaned: Dict[str, str] = {}
        for raw_name, raw_key in payload.items():
            if not isinstance(raw_name, str) or not isinstance(raw_key, str):
                continue
            name = raw_name.strip().casefold()
            key_value = raw_key.strip()
            if not name or not key_value:
                continue
            cleaned[name] = key_value
        return cleaned

    def save_audit_gw2_api_keys(self, guild_id: int, keys: Mapping[str, str]) -> None:
        path = self._guild_path(guild_id) / "audit_gw2_api_keys.json"
        payload: Dict[str, str] = {}
        for raw_name, raw_key in keys.items():
            if not isinstance(raw_name, str) or not isinstance(raw_key, str):
                continue
            name = raw_name.strip().casefold()
            key_value = raw_key.strip()
            if not name or not key_value:
                continue
            payload[name] = key_value
        sorted_payload = {
            name: payload[name]
            for name in sorted(payload.keys(), key=lambda value: value.casefold())
        }
        self._write_json(path, sorted_payload)

    # ------------------------------------------------------------------
    # Composition presets
    # ------------------------------------------------------------------
    def get_comp_presets(self, guild_id: int) -> List[CompPreset]:
        path = self._guild_path(guild_id) / "comp_presets.json"
        payload = self._read_json(path, [])
        presets: List[CompPreset] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            try:
                presets.append(CompPreset.from_dict(item))
            except ValueError:
                continue
        presets.sort(key=lambda preset: preset.name.casefold())
        return presets

    def save_comp_presets(self, guild_id: int, presets: List[CompPreset]) -> None:
        path = self._guild_path(guild_id) / "comp_presets.json"
        serialized = [preset.to_dict() for preset in presets]
        self._write_json(path, serialized)

    # ------------------------------------------------------------------
    # Panels
    # ------------------------------------------------------------------
    def get_panels(self, guild_id: int) -> List[Dict[str, Any]]:
        path = self._guild_path(guild_id) / "panels.json"
        payload = self._read_json(path, [])
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def save_panels(self, guild_id: int, panels: List[Dict[str, Any]]) -> None:
        path = self._guild_path(guild_id) / "panels.json"
        self._write_json(path, list(panels))

    # ------------------------------------------------------------------
    # Temporary voice channels
    # ------------------------------------------------------------------
    def get_temp_voice(self, guild_id: int) -> Dict[str, Any]:
        """Return ``{"hubs": [...], "channels": {channel_id: {...}}}`` for a guild."""
        path = self._guild_path(guild_id) / "temp_voice.json"
        payload = self._read_json(path, {})
        if not isinstance(payload, dict):
            payload = {}
        hubs = payload.get("hubs")
        channels = payload.get("channels")
        return {
            "hubs": [h for h in hubs if isinstance(h, dict)] if isinstance(hubs, list) else [],
            "channels": {str(k): v for k, v in channels.items() if isinstance(v, dict)}
            if isinstance(channels, dict) else {},
        }

    def save_temp_voice(self, guild_id: int, data: Dict[str, Any]) -> None:
        path = self._guild_path(guild_id) / "temp_voice.json"
        self._write_json(path, {"hubs": list(data.get("hubs", [])),
                                "channels": dict(data.get("channels", {}))})

    def temp_voice_guild_ids(self) -> List[int]:
        """Guild ids that have a temp_voice.json file."""
        ids = []
        for path in self.root.glob("guild_*/temp_voice.json"):
            try:
                ids.append(int(path.parent.name.removeprefix("guild_")))
            except ValueError:
                continue
        return ids

    # ------------------------------------------------------------------
    # Auto-delete channels
    # ------------------------------------------------------------------
    def get_auto_delete(self, guild_id: int) -> Dict[str, Dict[str, Any]]:
        """Return ``{channel_id: {"hint": str | None}}`` for a guild."""
        path = self._guild_path(guild_id) / "auto_delete.json"
        payload = self._read_json(path, {})
        channels = payload.get("channels") if isinstance(payload, dict) else None
        if not isinstance(channels, dict):
            return {}
        return {str(k): v for k, v in channels.items() if isinstance(v, dict)}

    def save_auto_delete(self, guild_id: int, channels: Dict[str, Dict[str, Any]]) -> None:
        path = self._guild_path(guild_id) / "auto_delete.json"
        self._write_json(path, {"channels": dict(channels)})

    def panel_assets_dir(self, guild_id: int) -> Path:
        assets = self._guild_path(guild_id) / "panel_assets"
        assets.mkdir(exist_ok=True)
        return assets

    # ------------------------------------------------------------------
    # ArcDPS updates
    # ------------------------------------------------------------------
    def get_arcdps_status(self, guild_id: int) -> Optional[ArcDpsStatus]:
        path = self._guild_path(guild_id) / "arcdps.json"
        payload = self._read_json(path, None)
        if not payload:
            return None
        if "last_checked_at" not in payload and "last_updated_at" in payload:
            payload["last_checked_at"] = payload["last_updated_at"]
        return ArcDpsStatus(**payload)

    def save_arcdps_status(self, guild_id: int, status: ArcDpsStatus) -> None:
        path = self._guild_path(guild_id) / "arcdps.json"
        self._write_json(path, asdict(status))

    # ------------------------------------------------------------------
    # Game update notes
    # ------------------------------------------------------------------
    def get_update_notes_status(self, guild_id: int) -> Optional[UpdateNotesStatus]:
        path = self._guild_path(guild_id) / "update_notes.json"
        payload = self._read_json(path, None)
        if not payload:
            return None
        return UpdateNotesStatus(**payload)

    def save_update_notes_status(self, guild_id: int, status: UpdateNotesStatus) -> None:
        path = self._guild_path(guild_id) / "update_notes.json"
        self._write_json(path, asdict(status))

    def get_game_news_status(self, guild_id: int) -> Optional[GameNewsStatus]:
        path = self._guild_path(guild_id) / "game_news.json"
        payload = self._read_json(path, None)
        if not payload:
            return None
        return GameNewsStatus(
            seen_entry_ids={
                key: list(value)
                for key, value in payload.get("seen_entry_ids", {}).items()
            },
        )

    def save_game_news_status(self, guild_id: int, status: GameNewsStatus) -> None:
        path = self._guild_path(guild_id) / "game_news.json"
        self._write_json(path, asdict(status))

    # ------------------------------------------------------------------
    # API keys
    # ------------------------------------------------------------------
    def get_user_api_keys(self, guild_id: int, user_id: int) -> List[ApiKeyRecord]:
        return self.api_key_store.get_user_api_keys(guild_id, user_id)

    def save_user_api_keys(
        self, guild_id: int, user_id: int, records: List[ApiKeyRecord]
    ) -> None:
        self.api_key_store.save_user_api_keys(guild_id, user_id, records)

    def find_api_key(self, guild_id: int, user_id: int, name: str) -> Optional[ApiKeyRecord]:
        return self.api_key_store.find_api_key(guild_id, user_id, name)

    def upsert_api_key(self, guild_id: int, user_id: int, record: ApiKeyRecord) -> None:
        self.api_key_store.upsert_api_key(guild_id, user_id, record)

    def delete_api_key(self, guild_id: int, user_id: int, name: str) -> bool:
        return self.api_key_store.delete_api_key(guild_id, user_id, name)

    def query_api_keys(
        self,
        *,
        guild_id: Optional[int] = None,
        user_id: Optional[int] = None,
        gw2_guild_id: Optional[str] = None,
    ) -> List[Tuple[int, int, ApiKeyRecord]]:
        return self.api_key_store.query_api_keys(
            guild_id=guild_id, user_id=user_id, gw2_guild_id=gw2_guild_id
        )

    def upsert_guild_details(self, details: Mapping[str, Tuple[str, Optional[str]]]) -> None:
        self.api_key_store.upsert_guild_details(details)

    def get_guild_labels(self, guild_ids: Iterable[str]) -> Dict[str, str]:
        return self.api_key_store.get_guild_labels(guild_ids)

    def all_api_keys(self) -> List[Tuple[int, int, ApiKeyRecord]]:
        return self.api_key_store.all_api_keys()

    def match_key_holders(self, account_names: Iterable[str]) -> Dict[str, bool]:
        return self.api_key_store.match_key_holders(account_names)

    def get_preferred_guild_role(self, guild_id: int, user_id: int) -> Optional[int]:
        return self.api_key_store.get_preferred_guild_role(guild_id, user_id)

    def set_preferred_guild_role(
        self, guild_id: int, user_id: int, role_id: Optional[int]
    ) -> None:
        self.api_key_store.set_preferred_guild_role(guild_id, user_id, role_id)

    def clear_preferred_guild_role_for_role(self, guild_id: int, role_id: int) -> None:
        self.api_key_store.clear_preferred_guild_role_for_role(guild_id, role_id)

    def add_app_key(
        self, guild_id: int, token_hash: str, created_by: int, label: str = "default"
    ) -> AppKeyInfo:
        return self.api_key_store.add_app_key(guild_id, token_hash, created_by, label)

    def get_app_key_guild(self, token_hash: str) -> Optional[int]:
        return self.api_key_store.get_app_key_guild(token_hash)

    def touch_app_key(self, token_hash: str) -> None:
        self.api_key_store.touch_app_key(token_hash)

    def list_app_keys(self, guild_id: int) -> List[AppKeyInfo]:
        return self.api_key_store.list_app_keys(guild_id)

    def revoke_app_key(self, guild_id: int, label: Optional[str] = None) -> int:
        return self.api_key_store.revoke_app_key(guild_id, label)

    def add_bridge_key(
        self, guild_id: int, channel_id: int, token_hash: str, created_by: int
    ) -> BridgeKeyInfo:
        return self.api_key_store.add_bridge_key(guild_id, channel_id, token_hash, created_by)

    def get_bridge_key_scope(self, token_hash: str) -> tuple[int, int] | None:
        return self.api_key_store.get_bridge_key_scope(token_hash)

    def touch_bridge_key(self, token_hash: str) -> None:
        self.api_key_store.touch_bridge_key(token_hash)

    def list_bridge_keys(self, guild_id: int) -> List[BridgeKeyInfo]:
        return self.api_key_store.list_bridge_keys(guild_id)

    def revoke_bridge_key(self, guild_id: int, key_id: Optional[int] = None) -> int:
        return self.api_key_store.revoke_bridge_key(guild_id, key_id)

    def all_gw2_guild_ids(self) -> List[str]:
        return self.api_key_store.all_gw2_guild_ids()

    def count_api_keys(self, guild_id: int) -> int:
        return self.api_key_store.count_api_keys(guild_id)

    def clear_guild_details(self) -> None:
        self.api_key_store.clear_guild_details()

    # ------------------------------------------------------------------
    # RSS feed subscriptions
    # ------------------------------------------------------------------
    def get_rss_feeds(self, guild_id: int) -> List[RssFeedConfig]:
        path = self._guild_path(guild_id) / "rss_feeds.json"
        payload = self._read_json(path, [])
        rf_fields = {f.name for f in fields(RssFeedConfig)}
        tr_fields = {f.name for f in fields(TrackedRelease)}
        feeds: List[RssFeedConfig] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            try:
                data = {k: v for k, v in item.items() if k in rf_fields}
                tracked_raw = item.get("tracked_releases") or {}
                data["tracked_releases"] = {
                    key: TrackedRelease(**{k: v for k, v in value.items() if k in tr_fields})
                    for key, value in tracked_raw.items()
                    if isinstance(value, dict)
                }
                feeds.append(RssFeedConfig(**data))
            except (TypeError, ValueError):
                continue
        return feeds

    def save_rss_feeds(self, guild_id: int, feeds: List[RssFeedConfig]) -> None:
        path = self._guild_path(guild_id) / "rss_feeds.json"
        self._write_json(path, [asdict(feed) for feed in feeds])

    def find_rss_feed(self, guild_id: int, name: str) -> Optional[RssFeedConfig]:
        name_lower = name.lower()
        for feed in self.get_rss_feeds(guild_id):
            if feed.name.lower() == name_lower:
                return feed
        return None

    def upsert_rss_feed(self, guild_id: int, feed: RssFeedConfig) -> None:
        feeds = self.get_rss_feeds(guild_id)
        updated: List[RssFeedConfig] = []
        replaced = False
        for existing in feeds:
            if existing.name.lower() == feed.name.lower():
                updated.append(feed)
                replaced = True
            else:
                updated.append(existing)
        if not replaced:
            updated.append(feed)
        self.save_rss_feeds(guild_id, updated)

    def delete_rss_feed(self, guild_id: int, name: str) -> bool:
        feeds = self.get_rss_feeds(guild_id)
        remaining = [feed for feed in feeds if feed.name.lower() != name.lower()]
        if len(remaining) == len(feeds):
            return False
        self.save_rss_feeds(guild_id, remaining)
        return True

    # ------------------------------------------------------------------
    # Stream subscriptions
    # ------------------------------------------------------------------
    def get_stream_subscriptions(self, guild_id: int) -> List[StreamSubscription]:
        path = self._guild_path(guild_id) / "stream_subscriptions.json"
        payload = self._read_json(path, [])
        subs: List[StreamSubscription] = []
        for item in payload:
            try:
                subs.append(StreamSubscription(**item))
            except TypeError:
                continue
        return subs

    def save_stream_subscriptions(self, guild_id: int, subs: List[StreamSubscription]) -> None:
        path = self._guild_path(guild_id) / "stream_subscriptions.json"
        self._write_json(path, [asdict(sub) for sub in subs])

    def upsert_stream_subscription(self, guild_id: int, sub: StreamSubscription) -> None:
        subs = self.get_stream_subscriptions(guild_id)
        updated: List[StreamSubscription] = []
        replaced = False
        for existing in subs:
            if existing.name.lower() == sub.name.lower():
                updated.append(sub)
                replaced = True
            else:
                updated.append(existing)
        if not replaced:
            updated.append(sub)
        self.save_stream_subscriptions(guild_id, updated)

    def find_stream_subscription(self, guild_id: int, name: str) -> Optional[StreamSubscription]:
        name_lower = name.lower()
        for sub in self.get_stream_subscriptions(guild_id):
            if sub.name.lower() == name_lower:
                return sub
        return None

    def delete_stream_subscription(self, guild_id: int, name: str) -> bool:
        subs = self.get_stream_subscriptions(guild_id)
        remaining = [s for s in subs if s.name.lower() != name.lower()]
        if len(remaining) == len(subs):
            return False
        self.save_stream_subscriptions(guild_id, remaining)
        return True

    # ------------------------------------------------------------------
    # Builds
    # ------------------------------------------------------------------
    def get_builds(self, guild_id: int) -> List[BuildRecord]:
        path = self._guild_path(guild_id) / "builds.json"
        payload = self._read_json(path, [])
        return [BuildRecord(**item) for item in payload]

    def save_builds(self, guild_id: int, builds: List[BuildRecord]) -> None:
        path = self._guild_path(guild_id) / "builds.json"
        self._write_json(path, [asdict(build) for build in builds])

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------
    def find_build(self, guild_id: int, build_id: str) -> Optional[BuildRecord]:
        for build in self.get_builds(guild_id):
            if build.build_id == build_id:
                return build
        return None

    def upsert_build(self, guild_id: int, record: BuildRecord) -> None:
        builds = self.get_builds(guild_id)
        updated: List[BuildRecord] = []
        replaced = False
        for build in builds:
            if build.build_id == record.build_id:
                updated.append(record)
                replaced = True
            else:
                updated.append(build)
        if not replaced:
            updated.append(record)
        self.save_builds(guild_id, updated)

    def delete_build(self, guild_id: int, build_id: str) -> bool:
        builds = self.get_builds(guild_id)
        remaining = [build for build in builds if build.build_id != build_id]
        if len(remaining) == len(builds):
            return False
        self.save_builds(guild_id, remaining)
        return True


# Runtime state must live OUTSIDE the repository so it is not reset to a stale
# committed snapshot on each deploy. Set AXITOOLS_DATA_DIR to a persistent path
# in production; the relative fallback is for local development only.
def resolve_storage_root() -> Path:
    data_dir = os.getenv("AXITOOLS_DATA_DIR")
    return Path(data_dir) if data_dir else Path("axitools") / "data"


DEFAULT_STORAGE_ROOT = resolve_storage_root()
