# Panels (custom embeds + raid schedule): design

## Intent

DEFI's INFO channels (rules, tenets, events, verify, schedule) are long-lived MEE6 "Duffy Bot" embeds that people edit by hand. darkharasho wants to **drop MEE6 entirely** and have **AxiTools own every panel**, so the panels can be managed through the AxiTools MCP (an AI can say "move RE's Tuesday run to 9pm" or "update the rules") and through slash commands.

A **panel** is one AxiTools-owned message with a name, kept in a channel and edited in place. There are two kinds:

- **custom:** heading text plus one or more embeds, stored as given. This covers rules, tenets, events and verify.
- **schedule:** a weekly raid schedule, stored as structured runs and drawn into an embed by the bot. It replaces the hand-maintained `<t:…:t>` timestamps.

## What exists today (recon, 2026-12-04)

- **rules:** one embed: a long markdown description plus a "Last Updated: 12/13/25" field, edited by hand.
- **tenets:** message text ("# Defiance Charter …") plus one embed.
- **events:** message text plus **two** embeds. Each has an author `[DEFI]` and its own color, and each has a "Schedule" field. One field holds `<t:…:t>` and the other links to `#schedule`.
- **verify:** one embed with a banner image hosted on `cdn-longterm.mee6.xyz`. That image goes away when MEE6 does.
- **schedule:** one embed:
  - Header: title "Raid Schedule", author "Defiance [DEFI]", color 15895592, and a thumbnail.
  - Description: the alliance guild list, one line per guild (`<:DUI:…> **[DUI]** [Legendary Drunken Masters](https://discord.gg/gw2dui)`), then intro text, then a legend ("<:open_raid:…> - Indicates the run is open to the alliance"), then a `═══` divider.
  - Fields: 7, one per weekday ("🟦 **MONDAY**" … "⬜ **SUNDAY**"). Each holds bullet lines like `• <t:UNIX:t> – <:open_raid:…> <:RE:…>  [RE]` or free text ("Community In-houses"), and ends with a divider.
- Duffy does nothing else in DEFI that we saw: we checked the last 100 messages of each public, DEFI-only, mod and log channel. MEE6's own dashboard config can't be seen from the bot, so darkharasho should check it before removing MEE6.
- AxiTools pieces this builds on:
  - The REST API (`axitools/api/server.py`, aiohttp routes under `/guilds/{guild_id}/…`).
  - MCP tools that call those handlers in-process (`axitools/mcp/tools.py` → `rest_bridge.call_route`).
  - Per-guild JSON storage in `StorageManager` (`guild_<id>/*.json`, written atomically).
  - Discord limit trimming in `emoji_registry.enforce_limits`.
- `message_send` and `message_edit` in `discord_actions.py` are plain text only. Panels don't change them.

## Goals

1. Create a panel in a channel and have it posted; update it and have the **same message edited**; delete it.
2. Custom panels support message text plus up to 10 embeds. Each embed supports title, url, description, color, author (name, url, icon), thumbnail, image, fields (name, value, inline) and footer.
3. **Import** an existing message (by link or channel+message id) as a new custom panel. AxiTools reposts it as its own message, then the old one can be deleted by hand. Images in the old message are copied, so they don't depend on MEE6.
4. **Images AxiTools hosts itself:** an image given as a URL, or found during import, is downloaded once, stored with the guild's data and attached to the message (`attachment://…`).
5. **Auto "Last Updated":** per panel, optionally keep an embed footer showing the date of the last change, so nobody edits it by hand.
6. **Schedule panels:**
   - The data is a list of guilds and a list of runs.
   - A guild has a tag, name, emoji and invite link.
   - A run has a weekday, a start time, a guild tag or free text, an optional note, and an "open to the alliance" flag.
   - The schedule also stores its timezone and header text.
   - The bot draws a schedule embed in the same shape as DEFI's today: guild list, intro, legend, then one field per weekday. Times render as `<t:…:t>`, so every viewer sees their own local time.
7. **MCP tools** for all of the above, going through new REST routes, in the existing pattern.
8. **Slash commands** for admins (Manage Server) for everyday use. Big multi-embed edits are expected to happen through the MCP.
9. **Recovery:** the stored copy is the source of truth. If someone deletes the message, AxiTools reports it on the next update and can repost the panel on request.

## Non-goals

- A web editor (Discohook-style). It could come later on top of this.
- Buttons, select menus or reaction roles on panels.
- Scheduled or recurring posting; panels are edited in place, never re-announced.
- Replacing any other MEE6 feature (levels, welcome messages, and so on).
- One schedule shared across several Discord servers. Each server has its own panels; DEFI's schedule lives in DEFI.
- Changing `message_send` or `message_edit` in the Discord actions registry.

## Anti-goals (a failure even if it works)

- The AI, or a person, ever hand-writing Unix timestamps for the schedule.
- Panels that quietly break: an edit failing without the caller hearing about it, or an image link dying.
- Repost or edit noise that pings people. Panels never mention roles or everyone (`allowed_mentions` is none).
- One server's panels being visible to, or editable from, another server's context.
- darkharasho's real name anywhere: code, docs, commits.

## Constraints

- Python bot, discord.py ≥ 2.5, aiohttp. Deploy is `git pull` plus a restart on venus.
- Access matches the MCP and REST API: the person needs **Manage Server** in that guild, and the bot needs **Send Messages, Embed Links and Attach Files** in the panel's channel. Check those up front and give a clear error.
- Discord's limits:
  - 2000 chars of message text, 10 embeds, and 6000 chars across all embeds;
  - title 256, description 4096, 25 fields, field name 256, field value 1024, footer 2048, author name 256;
  - 25 MB of attachments per message for a non-boosted server.
- **Validate and reject** over-limit panels with a message that says which limit was hit. Never silently trim stored content. This differs from `enforce_limits`, which trims reports; reuse its constants, not its trimming.
- Tests: `PYTHONPATH=. pytest tests`, focused runs, because the machine is memory-constrained.

## Approaches considered

- **A. Stored panels (chosen by darkharasho).** AxiTools stores each panel and draws the message from that copy on every change. This makes recovery, import, auto "Last Updated" and data-driven schedules possible. It is the most work.
- **B. No stored copy; edit the bot's own message directly.** Less code, but a deleted message is gone for good, and schedule changes would mean parsing embed text back into data. Rejected.
- **C. A web editor on tools.axi.link.** The nicest for hand editing, but it's a whole website and the AI doesn't need it. Rejected for now; it could sit on top of A later.

## Design

### Data model (per guild, `guild_<id>/panels.json`, written atomically like the other per-guild JSON)

```jsonc
{
  "name": "rules",                 // unique per guild, lowercase slug [a-z0-9-]{1,32}
  "kind": "custom",                // "custom" | "schedule"
  "channel_id": "…",
  "message_id": "…",               // null until posted
  "last_updated_footer": true,     // custom only; schedule always shows it
  "updated_at": "2026-12-04T…Z",
  "updated_by": "<discord user id>",
  "content": "# Defiance Charter …",       // custom only, may be empty
  "embeds": [ { /* Discord embed fields listed in Goal 2 */ } ],  // custom only
  "schedule": { /* see below */ }  // schedule only
}
```

Images: an image field stores either an external `url` or `{"asset": "<file name>"}`. Assets live in `guild_<id>/panel_assets/` and are attached when the message is posted or edited. Only png, jpg, gif and webp files are accepted, at most 8 MB each. An asset no panel refers to any more is deleted when its panel is updated or deleted.

**Every embed image URL is stored as an asset (my call).** That means images given as URLs too, not only imported ones, so no panel depends on someone else's host. This applies to image, thumbnail and author icon. Custom emoji in text stay as `<:name:id>` references, since the bot can use any emoji from the server it's in.

### Schedule data

```jsonc
"schedule": {
  "title": "Raid Schedule",
  "author": "Defiance [DEFI]",
  "color": 15895592,
  "thumbnail": {"asset": "…"},
  "timezone": "America/Los_Angeles",     // times below are wall-clock in this zone
  "intro": "Below are all start times for raids. Most runs last 2 hours.",
  "open_emoji": "<:open_raid:1454205627831291978>",
  "open_legend": "Indicates the run is open to the alliance",
  "guilds": [ {"tag": "DUI", "name": "Legendary Drunken Masters", "emoji": "<:DUI:…>", "invite": "https://discord.gg/gw2dui"} ],
  "days": {"mon": {"label": "🟦 **MONDAY**"}, …},   // optional label override per day; defaults match DEFI's squares
  "runs": [
    {"id": "r_8f2c", "day": "tue", "time": "20:00", "guild": "RE", "open": true, "note": null},
    {"id": "r_19ab", "day": "sat", "time": "18:00", "text": "Community Reset", "open": false}
  ]
}
```

- A run has either `guild` (which must match a tag in `guilds`) or `text`.
- `id` is generated by the bot and is stable, so tools can update or remove a run without retyping it.
- The bot sorts runs by time within each day. A day with no runs shows "—".

**Rendering.**
- Description: the guild list lines, a blank line, the intro, the legend line (`• <open_emoji> - <open_legend>`), then the divider.
- Fields: one per weekday, Monday first, each in the form `• <t:X:t> – [open_emoji] <guild emoji>  [TAG]` (plus ` – note` if set) or `• <t:X:t> – text`, ending with the divider.
- Footer: "Last updated <date>".

**Timestamps.** `X` is the Unix time of that run's next occurrence of that weekday and wall-clock time in the schedule's timezone. After a daylight-saving change, an old `X` would show the wrong local time to viewers whose zone doesn't shift (EU players). So a daily background check re-draws each schedule panel. It edits the message only if any run's UTC offset differs from the last drawing. In practice that means two edits a year, not daily churn.

### Operations (one service module used by REST, MCP and slash commands)

- `upsert(name, channel_id?, body)`:
  - Validate everything, including Discord's limits, and resolve images into assets.
  - Draw the message.
  - If the panel isn't posted yet, post it in `channel_id`. Otherwise edit the stored message, replacing its attachments.
  - Moving to another channel (a different `channel_id`) posts the new message first, then deletes the old one.
  - Saved only after Discord accepts it, so a failed post never leaves the stored copy and the message out of sync.
- `get(name)` and `list()`: `list` returns names, kinds, channels, message links and updated times.
- `delete(name, keep_message=false)`: removes the stored panel and deletes its message unless told to keep it. Counts as destructive.
- `import(message_ref, name, channel_id?)`:
  - Reads the message's text and embeds, copies its images into assets and saves a new custom panel.
  - Posts it in the given channel, defaulting to the same channel.
  - Does **not** delete the original. Deleting another bot's message needs Manage Messages, and leaving it lets the person compare both before removing it.
- `repost(name)`: posts a fresh message from the stored copy and points the panel at it. Used when the old message was deleted, or to move a panel to the bottom of a channel.
- Schedule-only:
  - `schedule_set(name, header and guild fields)` creates a schedule panel or updates its header and guilds;
  - `run_add`, `run_update(id, …)` and `run_remove(id)`. Each redraws and edits the panel.
- When an edit finds the message gone (Discord 404), the operation fails with an error that says so and points to `repost`. The stored change is not lost: it is kept, and the error says it was saved but not shown.

### REST routes (in `api/server.py`, same auth as the other guild routes)

- `GET /guilds/{gid}/panels` lists panels.
- `GET /guilds/{gid}/panels/{name}` returns one panel.
- `PUT /guilds/{gid}/panels/{name}` creates or updates a panel.
- `DELETE /guilds/{gid}/panels/{name}` deletes one; `?keep_message=1` keeps the message.
- `POST /guilds/{gid}/panels/{name}/import` imports a message.
- `POST /guilds/{gid}/panels/{name}/repost` reposts a panel.
- `PUT /guilds/{gid}/panels/{name}/schedule` sets a schedule's header and guilds.
- `POST /guilds/{gid}/panels/{name}/runs` adds a run.
- `PATCH /guilds/{gid}/panels/{name}/runs/{run_id}` updates a run.
- `DELETE /guilds/{gid}/panels/{name}/runs/{run_id}` removes a run.

### MCP tools (in `mcp/tools.py`, via `call_route`, logged like the others)

- `panels_list`, `panels_get`, `panels_upsert`, `panels_import`, `panels_repost`, `panels_delete` (destructive annotation)
- `schedule_set`, `schedule_run_add`, `schedule_run_update`, `schedule_run_remove`

Each tool description says that schedule times are wall-clock times in the schedule's timezone ("20:00"), never Unix timestamps. Errors explain which Discord limit was hit.

### Slash commands (new cog `panels.py`, Manage Server)

- `/panel list`
- `/panel import message_link name [channel]`
- `/panel edit name`: a modal with the message text and the first embed's title, description and color. For anything bigger, it points to the MCP.
- `/panel repost name`
- `/panel delete name`
- `/schedule add panel day time guild|text [open] [note]`, with guild tags autocompleted from the panel
- `/schedule remove panel run`, with runs autocompleted as "Tue 20:00 RE"
- `/schedule edit panel run …`

### Migrating DEFI (done by darkharasho or the AI after deploy, not code)

1. Import rules, tenets, events and verify. The verify banner gets copied off MEE6.
2. Create the schedule panel and enter guilds and runs from the current embed. The AI can read the old embed through `discord_messages` and convert `<t:…:t>` values to Pacific wall-clock times.
3. Delete the Duffy messages, check MEE6's dashboard for anything else, then remove MEE6.

There is no automatic parser for the old schedule embed (my call). It's a one-time job, and the AI does it better than a brittle parser would.

## Settled after review (my calls unless noted)

- **Storage:** plain per-guild JSON (`panels.json`), like `config.json`, `rss_feeds.json` and `comp_presets.json`. It is not SQLCipher. Panel content is posted publicly anyway, so encryption adds nothing. `panel_assets/` sits next to it in `guild_<id>/`.
- **Who can use it:** the same as every other guild route. App keys reach the panel REST routes, and the MCP and slash commands need Manage Server.
  - `updated_by` is the Discord user id for MCP and slash commands, and `API_ACTOR_ID` (0) for REST keys.
  - The footer shows the date only, never who made the change.
- **Schedule timestamps:**
  - `X` is recomputed on every redraw from the current time, so it moving forward is harmless.
  - The daily check compares each run's current UTC offset with the offset stored at the last redraw, which is kept on the panel. It edits only when an offset differs.
  - "Last updated" is the last real change and is not touched by redraws.
  - A failed daily redraw is logged and retried the next day; nobody is notified.
- **Fetching images** reuses the `_fetch_image_bytes` pattern, with these limits:
  - http(s) only, and hosts that resolve to private, loopback or link-local addresses are refused;
  - png, jpg, gif or webp only, at most 8 MB per image;
  - the total of one message's attachments must stay under 25 MB, or it's rejected.
  - A failed download rejects the whole operation.
  - Assets are named by content hash, so the same image used twice is stored once.
  - The bot keeps the bytes, so Discord changing attachment URLs on edit doesn't matter.
  - Images come from URLs only. A Discord attachment link works as a source; there is no base64 upload through MCP.
- **Import:** takes `rich` embeds and message text.
  - Message text over 2000 characters is rejected.
  - Components, stickers, polls and non-rich embeds are dropped, and the result lists what was dropped.
  - Thread messages work like channel messages.
- **Failures and concurrency:** one asyncio lock per (guild, panel) covers every operation, including the daily redraw.
  - If Discord rejects a post or edit, nothing is saved.
  - The one exception is an edit that hits 404 because the message was deleted: the change is saved, and the error points to `repost`.
  - On a channel move, failing to delete the old message is a warning in the result, not an error.
- **Modals:** `/panel edit` refuses, and points to the MCP, if any field it would show is over Discord's 4000-character modal limit. It changes only the message text and the first embed's title, description and color; everything else stays as it is.
- **Schedule edge cases:**
  - Removing or renaming a guild tag that runs still use is rejected, and the error lists those runs.
  - A server can have more than one schedule panel; `/schedule` autocomplete lists schedule panels by name.
  - The timezone is checked with `normalise_timezone`.
  - `allowed_mentions` is none for every panel message, which covers anything in labels.

## Left to the builder

- Module layout (e.g. `axitools/panels/` service + render, `cogs/panels.py`), test structure and fakes.
- The exact modal layout and autocomplete wording.
- How the daily daylight-saving check is scheduled (a `discord.ext.tasks` loop is fine).
- Run id format.
- Whether to keep a short edit history. Not required; skip unless it's cheap.

## Calls I made (for darkharasho to check)

- All embed image URLs are copied and hosted by AxiTools, not just imported ones.
- Import never deletes the original message.
- Schedule timestamps use the next occurrence, with a daily daylight-saving check that edits only when an offset changes.
- There is no parser for the old schedule; the migration is done by the AI or by hand.
- Over-limit panels are rejected, never trimmed.
- Panels never ping anyone.
