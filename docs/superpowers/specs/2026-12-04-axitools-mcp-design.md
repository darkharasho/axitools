# AxiTools MCP server — design

## Intent

Let an AI assistant (Claude Code, claude.ai, any MCP client) manage AxiTools on behalf of a person, across every Discord server they can manage, without typing slash commands. Mostly for darkharasho's own servers at first. You sign in with Discord, so any AxiTools admin can connect later with no extra setup.

## Goals

- A remote MCP server (Streamable HTTP) that MCP clients can add by URL, including claude.ai custom connectors.
- Sign-in with Discord. No per-server keys to make or paste.
- The signed-in person can act in a server only when the bot is in it **and** they have **Manage Server** there. Same bar as `/config apikey generate`. Checked live on every tool call, so losing the permission (or leaving the server) cuts access immediately.
- Covers what the REST API covers today: builds, comp config/presets/schedules, server config, RSS, streams, alliance, guild roles, audit (Discord + GW2), linked members / key holders, Discord snapshot and messages, and the Discord actions registry (channels, roles, members, messages, threads, events, forum tags, emoji).

## Non-goals

- Personal, user-level features (linking your own GW2 API key, `/apikey add`). The MCP acts as a server admin only.
- Matching every slash command one-for-one beyond what the REST API offers. New tools can come later.
- Running more than one bot instance or scaling out.
- A web dashboard.

## Anti-goals (a failure even if it works)

- Any new credential that can act in every server (the reason approach B was rejected). An MCP token is always tied to one Discord user and gated by that user's live permissions.
- Access from an OAuth snapshot: a token that still works after the person loses Manage Server.
- Tools that let one server's data or actions reach another server.
- darkharasho's real name anywhere: code, docs, audit reasons, commits.

## Constraints

- Python bot (discord.py ≥ 2.5, aiohttp < 3.14) on venus under systemd `--user`; deploy = `git pull` + `systemctl --user restart axitools`.
- The REST API is already public at `https://axitools.axi.link` through a remotely managed cloudflared tunnel (`cloudflared.service` on venus) pointing at `127.0.0.1:8642`.
- SQLite is SQLCipher-encrypted (`AXITOOLS_DB_KEY`); new persistent state goes through `axitools/storage.py`.
- The Axi access denylist (`policy_for(bot)`) must apply: refuse denylisted Discord users and servers with the neutral "Unavailable." Fail open as today.
- Tests: `PYTHONPATH=. pytest tests`. Existing tests use `MagicMock()` bots; `policy_for` already handles them.

## Approaches considered

- **A. MCP endpoint inside the bot process — chosen.** The bot already knows every member's live permissions and holds the code the REST routes use. Deploys with the bot. Cost: the official `mcp` Python SDK is ASGI/Starlette, so it runs in its own small ASGI server (uvicorn) inside the bot's event loop, next to aiohttp.
- **B. Cloudflare Worker (McpAgent + Discord OAuth) calling the REST API with a service key.** Good off-the-shelf parts, but needs a trusted key that can act in every server (basically the global token that's deliberately off), and the permission check still has to happen in the bot. Rejected.
- **C. Separate Python process on venus calling the REST API.** Has B's service-key problem and A's hosting work. Rejected.

darkharasho picked A.

## Design

### Shape

- New package `axitools/mcp/`:
  - `server.py`: builds the `MCPServer` (official `mcp` SDK), registers tools, and starts uvicorn on `127.0.0.1:${AXITOOLS_MCP_PORT:-8643}` inside the bot's running loop (no separate thread or process). Started from the bot's startup next to `start_api`, shut down with it.
  - `auth.py`: an `OAuthAuthorizationServerProvider` that proxies sign-in to Discord (the SDK's "OAuth proxy to a 3rd-party authorization server" pattern). The MCP server is the OAuth authorization server for clients; Discord is the upstream.
  - `tools.py` (or several modules): the tools.
- Enabled only when `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and `AXITOOLS_MCP_URL` are all set. Otherwise it's skipped with one log line, the same way the access-admin cog is.
- New deps: `mcp` (brings Starlette) and `uvicorn`.

### Public URL (my call)

A separate hostname, `https://mcp.axi.link`, with a new ingress rule on the existing tunnel → `http://127.0.0.1:8643`. A dedicated hostname keeps the OAuth discovery documents (`/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource`) at the root, where clients look for them, without touching the REST API's routes. The MCP endpoint is `https://mcp.axi.link/mcp`. Configured as `AXITOOLS_MCP_URL`.

### Sign-in flow

1. The client discovers the auth server and registers itself (dynamic client registration, which claude.ai needs).
2. `/authorize` → the provider stores the client's PKCE/state params under a random state and redirects to Discord OAuth2 with scope **`identify`** only. Server membership and permissions come from the bot's own view, so the `guilds` scope isn't needed.
3. Discord → `https://mcp.axi.link/oauth/discord/callback` → exchange the code for the Discord user, read their user id, throw the Discord token away (not stored). Refuse denylisted users. Issue an MCP authorization code tied to that Discord user id and redirect to the client's `redirect_uri`.
4. Token endpoint issues an opaque access token (1 h) + refresh token (30 days, rotated on use). Refresh re-checks the denylist.

Persistent tables in the encrypted DB: registered clients, pending authorizations (short TTL), auth codes (short TTL, single use), access/refresh tokens stored as **sha256 hashes** with the Discord user id, client id, expiry and last-used time. The SDK stores nothing itself; an in-memory store would log everyone out on every restart.

Discord developer portal: add the callback as a redirect URI on the existing bot application; `DISCORD_CLIENT_SECRET` goes in venus's `.env`.

### Authorization on every tool call

A single check, used by every server-scoped tool:

- the server isn't denylisted, and the user isn't either;
- the bot is in the server;
- the user is a member (cache, falling back to `fetch_member`) with `manage_guild`.

If any check fails, the tool returns "Unavailable." and never says which check failed or whether the server exists. `list_servers` returns exactly the servers that pass.

Once the check passes, every tool acts with **the bot's permissions**, the same as the REST API (darkharasho's decision). There's no per-action check of the person's own Discord permissions or role position, and reads aren't filtered to the channels the person can see. Manage Server is the only bar. This is accepted: a Manage Server holder can already hand themselves most of those permissions.

**No owner override.** The bot owner gets the same access as any admin, only in servers where they have Manage Server. Adding an override would come close to the "credential that works in every server" anti-goal.

### Tools

- `list_servers`: servers you can manage with the bot present (id, name, icon).
- One tool per REST area, mirroring the existing routes and taking `guild_id`, e.g. `builds_list / builds_create / builds_update / builds_delete`, `comp_config_get / _update`, `comp_presets_*`, `comp_schedules_*`, `config_get / config_update`, `rss_*`, `streams_*`, `alliance_get / _set`, `guild_roles_*`, `audit_discord`, `audit_gw2`, `members_linked`, `key_holders`, `discord_snapshot`, `discord_messages`.
- `discord_actions_list` + `discord_action(guild_id, action, params)` over the existing `discord_actions.ACTIONS` registry, so new registry actions show up without new tools.
- **Destructive actions are included (my call).** Deletes, kick/ban/timeout, mass DM, and everything else the registry marks `destructive` carry the MCP `destructiveHint` annotation so clients ask before running them. Read tools get `readOnlyHint`.
- Tools reuse the same validation and logic as the REST handlers. Where that logic currently lives inside an aiohttp handler, pull it into a shared function both use rather than duplicating it.

### Attribution and logging

- Discord audit-log reasons for MCP actions: `"<reason> (via AxiTools MCP for <discord username> <user id>)"`, built on the existing `audit_reason` helper.
- The bot logs each MCP tool call locally (user id, server id, tool, ok/error). No telemetry.
- Writes go through the same `_write_lock` as API writes.

### Revoking access

- Tokens expire on their own. The OAuth revocation endpoint is enabled.
- An owner-only way to drop all of a user's MCP tokens: a `/access` subcommand in the admin cog, or a storage helper plus a CLI flag. Builder's choice; it doesn't need to be fancy.

### Other calls (made by me during review)

- **`key_holders` works like it does in REST.** It answers true/false for "has a key registered in any server" and never shows details from other servers. That's deliberate for AxiVale and doesn't count as data reaching across servers.
- **Mass DM:** `destructiveHint` plus the registry's existing limits (recipient cap, content length, pacing). No extra confirm step.
- **Sign-in is open to any Discord account**, with client registration open too (claude.ai needs that). Someone with no qualifying servers gets an empty `list_servers` and "Unavailable." on everything else. Registration, `/authorize` and the token endpoint get a simple per-IP rate limit.
- `audit_reason` gets a parameter for the source (`AxiVale` / `AxiTools MCP`) instead of a wrapper around it.

## Left to the builder

- Exact tool names and argument shapes, kept consistent with the REST JSON.
- How to split the REST handlers into shared functions.
- Token/code formats and TTLs within the bounds above.
- Uvicorn wiring details (config, lifespan, graceful shutdown) and how to test the OAuth flow (Starlette `TestClient` / httpx with Discord mocked via aioresponses or respx).
- Rate limiting per user (nice to have; simple in-memory limiter is fine).

## Rollout

1. Build + tests on a feature branch.
2. Add `mcp.axi.link` ingress to the tunnel and the Discord redirect URI. Set the env vars on venus.
3. Deploy, then connect from Claude Code (`claude mcp add --transport http axitools https://mcp.axi.link/mcp`) and from claude.ai, and run through the sign-in, `list_servers`, a read and a write.
4. README section: what it is, how to connect, what access it grants.
