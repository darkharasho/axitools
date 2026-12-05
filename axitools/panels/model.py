"""Panel validation and Discord limits. Pure: no Discord calls."""

from __future__ import annotations

import re

from ..emoji_registry import (
    AUTHOR_NAME_LIMIT,
    CONTENT_LIMIT,
    EMBED_CHAR_LIMIT,
    FIELD_VALUE_LIMIT,
    FIELDS_PER_EMBED,
    MAX_EMBEDS,
)

TITLE_LIMIT = 256
DESCRIPTION_LIMIT = 4096
FIELD_NAME_LIMIT = 256
FOOTER_LIMIT = 2048

_NAME_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_ASSET_RE = re.compile(r"[0-9a-f]{32}\.(png|jpg|gif|webp)")
_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_EMBED_KEYS = {"title", "url", "description", "color", "author", "thumbnail",
               "image", "fields", "footer"}


class PanelError(Exception):
    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra

    def __str__(self) -> str:
        return self.message


def validate_name(raw: str) -> str:
    name = raw.strip().lower() if isinstance(raw, str) else ""
    if not _NAME_RE.match(name):
        raise PanelError("panel name must be 1-32 characters: letters, digits and hyphens")
    return name


def parse_color(raw) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise PanelError("color must be an integer or a #rrggbb hex string")
    if isinstance(raw, int):
        if 0 <= raw <= 0xFFFFFF:
            return raw
        raise PanelError("color must be between 0 and 16777215 (0xFFFFFF)")
    if isinstance(raw, str):
        m = _COLOR_RE.match(raw.strip())
        if m:
            return int(m.group(1), 16)
    raise PanelError("color must be an integer or a #rrggbb hex string")


def _http_url(value, label: str) -> str:
    if not isinstance(value, str) or not re.match(r"^https?://\S+$", value.strip(), re.I):
        raise PanelError(f"{label} must be an http(s) URL")
    return value.strip()


def _text(value, label: str) -> str:
    if not isinstance(value, str):
        raise PanelError(f"{label} must be text")
    return value


def _image_ref(value, label: str) -> dict:
    if isinstance(value, dict) and set(value) == {"asset"}:
        asset = value["asset"]
        if not isinstance(asset, str) or not _ASSET_RE.fullmatch(asset):
            raise PanelError(
                f"{label} asset must be a stored asset name (32 hex characters plus .png, .jpg, .gif or .webp)")
        return {"asset": asset}
    if isinstance(value, dict) and set(value) == {"url"}:
        return {"url": _http_url(value["url"], f"{label} url")}
    raise PanelError(f"{label} must be {{\"url\": ...}} with an http(s) URL")


def normalise_embed(raw: dict, index: int) -> dict:
    """Return the stored form of one embed. ``index`` is zero-based."""
    where = f"embed {index + 1}"
    if not isinstance(raw, dict):
        raise PanelError(f"{where}: must be an object")
    unknown = sorted(set(raw) - _EMBED_KEYS)
    if unknown:
        raise PanelError(f"{where}: unknown key {', '.join(repr(k) for k in unknown)}")
    try:
        return _normalise_embed(raw)
    except PanelError as err:
        raise PanelError(f"{where}: {err.message}", err.status, **err.extra) from None


def _normalise_embed(raw: dict) -> dict:
    out: dict = {}
    for key in ("title", "description"):
        if raw.get(key):
            out[key] = _text(raw[key], key)
    if raw.get("url"):
        out["url"] = _http_url(raw["url"], "url")
    color = parse_color(raw.get("color"))
    if color is not None:
        out["color"] = color
    for key in ("thumbnail", "image"):
        if raw.get(key):
            out[key] = _image_ref(raw[key], key)

    author = raw.get("author")
    if author:
        if not isinstance(author, dict):
            raise PanelError("author must be an object")
        extra = set(author) - {"name", "url", "icon", "icon_url"}
        if extra:
            raise PanelError(f"unknown author key {', '.join(repr(k) for k in sorted(extra))}")
        if not author.get("name"):
            raise PanelError("author needs a name")
        a = {"name": _text(author["name"], "author name")}
        if author.get("url"):
            a["url"] = _http_url(author["url"], "author url")
        if author.get("icon"):
            a["icon"] = _image_ref(author["icon"], "author icon")
        elif author.get("icon_url"):
            a["icon"] = {"url": _http_url(author["icon_url"], "author icon_url")}
        out["author"] = a

    fields = raw.get("fields")
    if fields:
        if not isinstance(fields, list):
            raise PanelError("fields must be a list")
        out["fields"] = []
        for i, f in enumerate(fields, 1):
            if not isinstance(f, dict) or set(f) - {"name", "value", "inline"}:
                raise PanelError(f"field {i} must have only name, value and inline")
            if not f.get("name") or not f.get("value"):
                raise PanelError(f"field {i} needs a name and a value")
            out["fields"].append({
                "name": _text(f["name"], f"field {i} name"),
                "value": _text(f["value"], f"field {i} value"),
                "inline": bool(f.get("inline", False)),
            })

    footer = raw.get("footer")
    if footer:
        if isinstance(footer, str):
            footer = {"text": footer}
        if not isinstance(footer, dict) or set(footer) - {"text"}:
            raise PanelError("footer must be {\"text\": ...}")
        if footer.get("text"):
            out["footer"] = {"text": _text(footer["text"], "footer text")}

    if not any(k in out for k in ("title", "description", "fields", "author",
                                  "image", "thumbnail", "footer")):
        raise PanelError("nothing visible; add a title, description, fields, author, footer or image")
    return out


def normalise_custom(body: dict) -> dict:
    if not isinstance(body, dict):
        raise PanelError("body must be an object")
    content = body.get("content") or ""
    if not isinstance(content, str):
        raise PanelError("content must be text")
    raw_embeds = body.get("embeds") or []
    if not isinstance(raw_embeds, list):
        raise PanelError("embeds must be a list")
    embeds = [normalise_embed(e, i) for i, e in enumerate(raw_embeds)]
    if not content.strip() and not embeds:
        raise PanelError("a panel needs content or at least one embed")
    footer = body.get("last_updated_footer", True)
    return {"content": content, "embeds": embeds, "last_updated_footer": bool(footer)}


def image_refs(embed: dict) -> list[dict]:
    refs = [embed[k] for k in ("thumbnail", "image") if isinstance(embed.get(k), dict)]
    icon = (embed.get("author") or {}).get("icon")
    if isinstance(icon, dict):
        refs.append(icon)
    return refs


def check_limits(content: str | None, embeds: list[dict]) -> None:
    """Check rendered, Discord-shaped content and embeds. Rejects, never trims."""
    if content and len(content) > CONTENT_LIMIT:
        raise PanelError(
            f"message text is {len(content)} characters; Discord allows {CONTENT_LIMIT}")
    if len(embeds) > MAX_EMBEDS:
        raise PanelError(f"{len(embeds)} embeds; Discord allows {MAX_EMBEDS} embeds per message")

    def over(where: str, label: str, text, limit: int) -> None:
        if text and len(text) > limit:
            raise PanelError(
                f"{where}: {label} is {len(text)} characters; Discord allows {limit}")

    total = 0
    for i, e in enumerate(embeds, 1):
        where = f"embed {i}"
        title = e.get("title") or ""
        desc = e.get("description") or ""
        footer = (e.get("footer") or {}).get("text") or ""
        author = (e.get("author") or {}).get("name") or ""
        over(where, "title", title, TITLE_LIMIT)
        over(where, "description", desc, DESCRIPTION_LIMIT)
        over(where, "footer", footer, FOOTER_LIMIT)
        over(where, "author name", author, AUTHOR_NAME_LIMIT)
        fields = e.get("fields") or []
        if len(fields) > FIELDS_PER_EMBED:
            raise PanelError(
                f"{where}: {len(fields)} fields; Discord allows {FIELDS_PER_EMBED} fields")
        total += len(title) + len(desc) + len(footer) + len(author)
        for j, f in enumerate(fields, 1):
            name, value = f.get("name") or "", f.get("value") or ""
            over(where, f"field {j} name", name, FIELD_NAME_LIMIT)
            over(where, f"field {j} value", value, FIELD_VALUE_LIMIT)
            total += len(name) + len(value)
    if total > EMBED_CHAR_LIMIT:
        raise PanelError(
            f"embeds total {total} characters; Discord allows {EMBED_CHAR_LIMIT} across all embeds")
