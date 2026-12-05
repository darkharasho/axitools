"""Turn a stored panel into the message Discord receives."""
import copy
from dataclasses import dataclass
from datetime import datetime, timezone

import discord

from .assets import MAX_MESSAGE_BYTES, AssetStore
from .model import PanelError, check_limits, image_refs
from .schedule import render_schedule_embed


def footer_text(updated_at: str) -> str:
    when = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return f"Last updated {when.astimezone(timezone.utc).strftime('%b %-d, %Y')}"


@dataclass
class RenderedMessage:
    content: str | None
    embeds: list[dict]
    assets: list[str]


def _attach(ref, assets: list[str]) -> dict:
    if not isinstance(ref, dict) or "asset" not in ref:
        raise ValueError(f"image ref is not a stored asset: {ref!r}")
    name = ref["asset"]
    if name not in assets:
        assets.append(name)
    return {"url": f"attachment://{name}"}


def _resolve_images(embed: dict, assets: list[str]) -> None:
    for ref in image_refs(embed):
        if "asset" not in ref:
            raise ValueError(f"image ref is not a stored asset: {ref!r}")
    for key in ("thumbnail", "image"):
        if isinstance(embed.get(key), dict):
            embed[key] = _attach(embed[key], assets)
    author = embed.get("author")
    if isinstance(author, dict) and isinstance(author.get("icon"), dict):
        author["icon_url"] = _attach(author.pop("icon"), assets)["url"]


def render_panel(panel: dict, now: datetime) -> RenderedMessage:
    if panel["kind"] == "schedule":
        content = None
        embeds = [render_schedule_embed(panel["schedule"], now)]
        footer = True
    else:
        content = panel.get("content") or None
        embeds = panel.get("embeds") or []
        footer = bool(panel.get("last_updated_footer"))
    embeds = copy.deepcopy(embeds)

    assets: list[str] = []
    for embed in embeds:
        _resolve_images(embed, assets)

    if footer and embeds:
        stamp = footer_text(panel["updated_at"])
        last = embeds[-1]
        existing = (last.get("footer") or {}).get("text")
        last["footer"] = {**(last.get("footer") or {}),
                          "text": f"{existing} · {stamp}" if existing else stamp}

    check_limits(content, embeds)
    return RenderedMessage(content, embeds, assets)


def to_discord(rendered: RenderedMessage, store: AssetStore):
    total = sum(store.size(name) for name in rendered.assets)
    if total > MAX_MESSAGE_BYTES:
        raise PanelError(f"images total {total / (1024 * 1024):.1f} MB; "
                         f"Discord allows {MAX_MESSAGE_BYTES // (1024 * 1024)} MB per message")
    embeds = [discord.Embed.from_dict(copy.deepcopy(e)) for e in rendered.embeds]
    files = [discord.File(store.path(name), filename=name) for name in rendered.assets]
    return rendered.content, embeds, files
