# AxiTools Discord Bot

AxiTools is a multi-guild Discord bot that helps Guild Wars 2 communities organise and share build information while respecting each server's privacy requirements. The bot is composed of modular cogs so you can easily extend or maintain specific slash-command behaviours.

## Features

- **Per-guild configuration** – `/config setup` lets server administrators choose which roles can interact with the bot and which channel or forum should receive build posts. Settings can be delivered in a DM or as an ephemeral popup and persist independently for every guild.
- **Build management workflows** – `/builds` supports adding, editing, and deleting Guild Wars 2 builds. Each record stores the profession or elite specialisation, URLs, chat codes, optional descriptions, and audit metadata about who made the latest changes.
- **RSS announcements** – `/rss set` subscribes the guild to an RSS or Atom feed and posts new entries into the channel you specify. `/rss list` shows paginated embeds of the configured feeds, and `/rss delete` opens a dropdown so you can pick which subscription to remove without touching other guilds.
- **Game update notes notifications** – Subscribe a channel to the official forum's dev tracker so the latest Guild Wars 2 patch notes appear automatically, complete with timestamps and summaries.
- **Scheduled compositions** – `/comp manage` lets moderators schedule recurring composition posts, choose the destination channel, maintain dropdown signups that keep headcounts per profession in sync with reactions, and swap between saved presets for different activities.
- **Rich embeds and forum integration** – Build posts automatically use the profession's colour palette and icon from `media/gw2classicons`, include the chat code in a code block, and update or create forum threads when the configured channel is a forum.
- **Isolated storage** – Configuration and build data are written to `axitools/data/guild_<guild_id>/` so that each Discord server's information is kept separate.

## Development setup

1. **Install Python** – Use Python 3.10 or later.
2. **Create a virtual environment (recommended):**
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows use `.venv\\Scripts\\activate`
   ```
3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```
4. **Configure environment variables:**
   - Duplicate `.env.example` to `.env` and set the values inside:
     ```bash
     cp .env.example .env
     # Edit .env and add your real token
     ```
   - `DISCORD_TOKEN` – Your Discord bot token. You can create one through the [Discord Developer Portal](https://discord.com/developers/applications).

## Running the bot locally

1. Ensure the virtual environment is activated and `DISCORD_TOKEN` is set (either exported in your shell or defined in `.env`).
2. Start the bot:
   ```bash
   python -m axitools
   ```
3. Invite the bot to your Discord server with the necessary permissions (application commands, manage messages/threads for forum posting, etc.). Once guild commands finish syncing, use `/config setup` to set moderator roles and the build posting channel.

## HTTP API (for AxiVale)

The bot serves an HTTP API on port 8642 (override with `AXITOOLS_API_PORT`),
bound to loopback by default (`AXITOOLS_API_HOST` to change). Two kinds of
credentials are accepted as `Authorization: Bearer <…>`:

- **Per-server AxiVale keys** (recommended): a member with Manage Server runs
  `/config apikey generate` in Discord and pastes the resulting `axt1.…` key
  into AxiVale. The key embeds this bot's address and only grants access to
  that Discord server's data. `/config apikey revoke` invalidates it;
  regenerating replaces it.
- **The global token** (legacy/automation, **disabled by default**): read from
  `AXITOOLS_API_TOKEN` or auto-generated at `<data root>/api_token` on first
  run. It grants unscoped, full access to all guilds, so it is ignored unless
  you opt in by setting `AXITOOLS_ALLOW_GLOBAL_TOKEN` to a truthy value
  (`1`/`true`/`yes`). When it's off (the default), presenting the global token
  is rejected with `401` exactly like any unknown bearer — only per-server
  `axt1.…` keys authenticate. Enable it only for trusted same-machine
  consumers; the bot logs a startup warning while it's on.

### Serving AxiVale users on other networks

Generated keys embed `AXITOOLS_PUBLIC_URL` (default `http://127.0.0.1:8642`,
fine when AxiVale runs on the same machine). To let guild members elsewhere
connect without a public IP, put the API behind a [Cloudflare
Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
(or Tailscale Funnel):

1. Run `cloudflared` on the bot's machine, pointing a hostname at
   `http://127.0.0.1:8642` (keep the API bound to loopback — the tunnel
   connects locally).
2. Set `AXITOOLS_PUBLIC_URL=https://<your-tunnel-hostname>` in `.env` and
   restart the bot.
3. Regenerate keys with `/config apikey generate` — they now point everyone
   at the tunnel.

## Access

Access to the Axi suite, this bot included, can be revoked for people, guilds or servers that violate the terms of use.

- The bot reads a denylist from the axi-config manifest at `AXI_CONFIG_URL` (default `https://config.axi.link`; set it to `off` to disable the check).
- The list holds only SHA-256 hashes of identifiers. The bot compares hashes, so the list names nobody.
- No telemetry is sent, and matches are not reported anywhere.
- If the config service is unreachable, the bot keeps working (it fails open) and retries every five minutes.
- A revoked user sees "Unavailable." The bot leaves revoked servers.
- To appeal, use the contact link published by the Axi apps.

## MCP server (AI assistants)

The bot can serve an MCP endpoint so an AI assistant can manage your Discord servers through AxiTools tools.

Connect with `claude mcp add --transport http axitools https://mcp.axi.link/mcp`, or add a custom connector in claude.ai with the same URL.

Panel and schedule tools: `panels_list`, `panels_get`, `panels_upsert`, `panels_import`, `panels_repost`, `panels_delete`, `schedule_set`, `schedule_run_add`, `schedule_run_update`, `schedule_run_remove`.

Access:

- You sign in with Discord. A consent page asks you to approve the specific app before the Discord redirect.
- It covers servers where you have Manage Server and the bot is present. It acts with the bot's permissions, and destructive tools are flagged.
- Tool calls are logged locally. No telemetry is sent.

Self-hosting: set `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `AXITOOLS_MCP_URL` and optionally `AXITOOLS_MCP_PORT` (default 8643, bound to 127.0.0.1). Add `<AXITOOLS_MCP_URL>/oauth/discord/callback` as a redirect URI in the Discord developer portal. A busy port, a missing variable or a malformed one only logs a warning, and the bot keeps running without the MCP.

Sign a user out (revokes all their tokens): `python -m axitools.mcp revoke-user <discord_user_id>`

Sign-out ends the user's current sessions; it is not a ban, and they can sign in again. To block someone, use the access denylist. `AXITOOLS_DATA_DIR` must match the bot's, or the command looks at the wrong database (it prints the path it uses and refuses if there is no `mcp_auth.sqlite` there).

## Project structure

```
axitools/
├── bot.py          # Bot bootstrapper and shared helpers
├── cogs/           # Slash-command implementations (config, builds, RSS, ArcDPS)
├── constants.py    # Profession/specialisation metadata and icon paths
├── storage.py      # JSON-backed storage with per-guild isolation
└── utils.py        # Utility helpers shared across cogs
media/
└── gw2classicons/  # Profession and elite spec icons used for embeds
```

Persistent data (configurations and builds) will appear under `axitools/data/` after you run the bot locally.

## Posting game update notes automatically

Keep your community informed about the latest Guild Wars 2 release notes without copying them manually. Moderators can enable automated notifications through the existing `/config setup` command:

1. Run `/config setup` and open the configuration view for your guild.
2. Use the **Game update notes** dropdown to pick the channel (text or announcement) that should receive patch notifications. Choose **Clear** if you want to disable the feature later.
3. The bot polls the official forum dev tracker every 15 minutes. When new "Game Update Notes" posts appear, it sends a rich embed containing the headline, publication timestamp, and a condensed summary, falling back to a generic message if no summary is available.

When you're developing locally or testing in staging (set the `PRODUCTION` environment variable to `false`), a helper slash command—`/dev updatenotes`—is registered to let authorised moderators trigger the most recent notification on demand. This is useful for verifying permissions or previewing the embed formatting without waiting for the scheduler.

## Managing RSS feed subscriptions

Guild moderators can use the `/rss` command group to mirror updates from community news sites, patch notes, or other feeds into a Discord channel:

1. Run `/rss set` with a unique name, the feed URL, and the channel where updates should be posted. The bot validates the feed and stores the most recent entry so it does not repost historical content.
2. Use `/rss list` to review the configured feeds for the current guild. Each subscription is isolated, so feeds configured in one server never appear in another.
3. Run `/dev rsstest` in non-production environments to open a dropdown of configured feeds and post the most recent entry into the feed's channel when you want to verify permissions or preview the announcement formatting.
4. Remove a subscription with `/rss delete`, which opens a dropdown of the configured feeds so you can select the one to delete. The bot stops polling and deletes the stored metadata for that feed.

The RSS poller wakes up every 10 minutes. When it finds new entries it posts a rich embed containing the headline, summary, publication time, and link to the original article.

## Scheduling guild compositions

Guild moderators can organise strike, raid, or WvW squad signups through the `/comp` command group. The workflow is designed so admins can configure everything in a single flow and players can register themselves without additional permissions.

1. Run `/comp manage` to open the roster configuration view. Pick the channel where future posts should appear, optionally set a ping role, and use **Edit classes** / **Edit overview** to define a roster. The timezone field accepts full IANA names such as `America/Los_Angeles` as well as common abbreviations like `PST` or `EST`.
2. Save lineups you want to reuse with **Save preset**. Presets capture the configured classes and overview (without the live signup state), letting you prepare different rosters for strikes, raids, or WvW.
3. Run `/comp schedule manage` to attach presets to recurring post times. Each schedule stores its own day(s), time, and timezone, so you can create multiple recurring posts for different activities. Use `/comp schedule list` to review all configured schedules.
4. When the scheduled time arrives the bot publishes an embed containing each configured class as an inline field. A dropdown menu appears under the message so members can select the class they want to play; the bot tracks selections, prevents users from taking multiple slots, and updates the counts instantly.
5. Use the schedule dropdown to review, edit, or delete schedules. **Post now** sends the currently selected schedule immediately.
6. If you need to adjust a roster, load the preset, update the classes/overview, and save the preset again. Edit the schedule if you need to change its timing.

Presets can be renamed, overwritten, or deleted through the same management view, and each guild's presets are stored separately under `axitools/data/guild_<guild_id>/comp_presets.json` so servers only see their own rosters.

## Panels

Panels are messages the bot posts and keeps up to date for you (rules, event lists, raid schedules), replacing MEE6's panels. Manage them with `/panel` (Manage Server required): `list`, `import`, `edit`, `repost`, `delete`. Schedule panels, a weekly table of guild runs, are changed with `/schedule add`, `/schedule edit` and `/schedule remove`. A daily check redraws schedule panels when daylight saving shifts their times. For big edits (long text, many embeds, whole schedules) use the MCP server's panel and schedule tools.

Migrating from MEE6: run `/panel import` on each MEE6 message, check the result, then delete the original MEE6 messages by hand and remove MEE6 from the server.

## Temporary voice channels

Join-to-create voice channels, replacing MEE6's temporary channels. Make a voice channel a hub with `/tempvoice add` (Manage Channels required). When someone joins a hub, the bot creates a voice channel in the same category, named from the hub's template (`{n}` becomes the lowest free number, e.g. `#{n} - defi・voice`), and moves them into it. The channel copies the hub's permissions, gives its opener View and Connect, and lets any roles added with `/tempvoice allow` connect. It is deleted as soon as it is empty. Other commands: `remove`, `disallow`, `list`. New channels default to a 99-user limit and 96 kbps (capped at the server's boost limit). Channels that empty while the bot is offline are cleaned up when it starts.

## Auto-delete channels

Keeps a channel clean, replacing MEE6's message auto-delete. `/autodelete add #channel` (Manage Messages required) makes the bot remove every message people post there as soon as it arrives, admins included, so a verify channel only holds its instructions and an API key pasted as a plain message isn't left readable. Only bot and webhook messages stay. The member is told why by DM (the note is set with `hint`, e.g. "use `/apikey add` to verify"); if their DMs are closed, the bot replies in the channel instead and removes the reply after 10 seconds. The audit log skips auto-delete channels, so deleted messages aren't copied there. Other commands: `remove`, `list`.

## Running the bot with PM2

If you want the bot to stay online after reboots, PM2 can run the same module entry point that you use in development. Two key tips:

* Point PM2 at the actual Python binary (e.g. the virtualenv's `bin/python`). Tools such as pyenv create shims under `~/.pyenv/shims` that are shell scripts; PM2 will try to parse them as JavaScript unless you bypass the shim with `pyenv which python`.
* Pass `--interpreter none` so PM2 executes the binary directly instead of wrapping it in Node.js.

From the repository root, the following command starts the bot under PM2 with your virtualenv interpreter:

```bash
pm2 start $(pyenv which python) \
  --name axitools-bot \
  --cwd $(pwd) \
  --interpreter none \
  -- -m axitools
```

The command after `--` is forwarded to Python, so the module executes exactly as `python -m axitools` would. Once you verify the process stays online you can run `pm2 save` so it restarts on boot.

If you prefer an ecosystem configuration file, copy `ecosystem.config.js.example`, update the `script`, `cwd`, and environment variables, and then start it with `pm2 start ecosystem.config.js`.
