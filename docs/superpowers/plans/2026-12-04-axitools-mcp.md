# AxiTools MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A remote MCP server inside the bot process. People sign in with Discord, and it lets an AI client manage AxiTools in every server where the person has Manage Server and the bot is present.

**Architecture:** New package `axitools/mcp/`. The official `mcp` SDK's `MCPServer` builds a Starlette app, and we serve it with uvicorn on `127.0.0.1:8643` inside the bot's event loop. Sign-in goes through an `OAuthAuthorizationServerProvider` that proxies to Discord (`identify` scope). Its state lives in a new SQLCipher-encrypted DB file. Server-scoped tools run one live access check, then call the **existing aiohttp REST handlers in-process** through a small duck-typed request adapter. The adapter is how the spec's "reuse the REST logic, don't duplicate it" gets met: the handlers only touch `request.app`, `request.match_info`, `request.query` and `request.json()`, so nothing in the handlers has to be split out.

**Tech Stack:** Python, discord.py ≥ 2.5, aiohttp < 3.14 (REST + outbound Discord OAuth calls), `mcp` 2.3.x (`mcp.server.mcpserver.MCPServer`, `mcp.server.auth.*`), uvicorn, SQLCipher via `axitools.storage.connect_encrypted`, pytest + pytest-asyncio + aioresponses.

**Spec:** `docs/superpowers/specs/2026-12-04-axitools-mcp-design.md`

## Global Constraints

- The MCP is enabled only when `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and `AXITOOLS_MCP_URL` are all set. Otherwise log one line and skip.
- Bind to `127.0.0.1:${AXITOOLS_MCP_PORT:-8643}`. The public URL is `https://mcp.axi.link`, so `AXITOOLS_MCP_URL=https://mcp.axi.link`. The MCP endpoint path is `/mcp`.
- The Discord OAuth scope is `identify` only. The callback path is `/oauth/discord/callback`. The Discord token is never stored.
- Access tokens last 1 h. Refresh tokens last 30 days and rotate on every use. Both are stored only as sha256 hex hashes.
- Every refusal (denylisted user or server, bot not in the server, not a member, no `manage_guild`) returns exactly `"Unavailable."` and never says which check failed.
- Tools act with the bot's permissions. No per-action check of the user's own permissions, and no owner override.
- Audit-log reason for MCP actions: `"<reason or action> (via AxiTools MCP for <discord username> <user id>)"`, truncated to 512 chars. REST keeps `"AxiVale: <reason or action>"`.
- MCP writes run under the same `_write_lock` as REST writes. The REST handlers already take it.
- Never put darkharasho's real name in code, docs, commits or audit text.
- Tests: `PYTHONPATH=. pytest tests/<file> -q`. Run single files. Run the whole suite once at the end, never in parallel.
- New deps: `mcp>=2.3,<3` and `uvicorn>=0.31`. The `mcp` floor is the version this plan was written against.

## Review Focus

1. **A user loses Manage Server mid-session.** Their very next tool call must return "Unavailable." No permission caching anywhere. Test it in Task 3.
2. **A tool is given a `guild_id` for a server the bot isn't in, or a non-numeric one.** It returns "Unavailable." (not a 404 and not an exception), so whether the server exists stays hidden. Test it in Tasks 3 and 6.
3. **The same refresh token is reused.** The second use fails, because rotation deletes the old hash. Test it in Task 2.
4. **The bot restarts.** Clients stay signed in because tokens live in the DB. Test it in Task 2 by reopening the store on the same path.
5. **uvicorn hijacks SIGINT/SIGTERM from the bot.** It must not: systemd stops have to keep shutting the bot down cleanly. Test it in Task 7.

---

## File Structure

- `axitools/api/discord_actions.py` (modify): an audit-source context var and an attributed `audit_reason`.
- `axitools/mcp/__init__.py`: empty.
- `axitools/mcp/store.py`: `McpAuthStore`, the encrypted persistence for OAuth clients, pending authorizations, codes and tokens.
- `axitools/mcp/access.py`: the live per-call access check and `manageable_guilds`.
- `axitools/mcp/rest_bridge.py`: `InternalRequest` and `call_route`, which run a REST handler in-process.
- `axitools/mcp/auth.py`: `DiscordOAuthProvider` (the SDK provider protocol) plus the Discord callback handler.
- `axitools/mcp/tools.py`: tool registration.
- `axitools/mcp/server.py`: `build_mcp_server`, the rate-limit middleware, the uvicorn runner without signal handlers, and `start_mcp`.
- `axitools/mcp/__main__.py`: the owner CLI `python -m axitools.mcp revoke-user <discord_user_id>`.
- `axitools/bot.py` (modify): start and stop the MCP next to the API.
- `requirements.txt`, `README.md` (modify).
- Tests: `tests/test_mcp_audit_reason.py`, `tests/test_mcp_store.py`, `tests/test_mcp_access.py`, `tests/test_mcp_rest_bridge.py`, `tests/test_mcp_auth.py`, `tests/test_mcp_tools.py`, `tests/test_mcp_server.py`.

---

### Task 1: Dependencies + audit attribution

**Files:**
- Modify: `requirements.txt`, `axitools/api/discord_actions.py:43-45`
- Test: `tests/test_mcp_audit_reason.py`

**Interfaces:**
- Produces: `discord_actions.audit_source: contextvars.ContextVar[str | None]` (default `None`), and `discord_actions.audit_reason(reason: str | None, action: str) -> str`, same signature, now source-aware.

- [ ] **Step 1: Add the deps** `mcp>=2.3,<3` and `uvicorn>=0.31` to `requirements.txt`, under the runtime block. Run `pip install -r requirements.txt` and check that `python -c "import mcp.server.mcpserver, uvicorn"` succeeds.

- [ ] **Step 2: Write the failing test**

```python
from axitools.api import discord_actions as da

def test_default_is_axivale():
    assert da.audit_reason(None, "role_create") == "AxiVale: role_create"
    assert da.audit_reason("cleanup", "x") == "AxiVale: cleanup"

def test_mcp_source_attribution():
    token = da.audit_source.set("AxiTools MCP for alice 123456789012345678")
    try:
        assert da.audit_reason("cleanup", "channel_delete") == (
            "cleanup (via AxiTools MCP for alice 123456789012345678)"
        )
        assert da.audit_reason(None, "role_create") == (
            "role_create (via AxiTools MCP for alice 123456789012345678)"
        )
    finally:
        da.audit_source.reset(token)
    assert da.audit_reason(None, "a").startswith("AxiVale: ")

def test_truncated_to_discord_limit():
    token = da.audit_source.set("AxiTools MCP for bob 1")
    try:
        assert len(da.audit_reason("x" * 600, "a")) == 512
    finally:
        da.audit_source.reset(token)
```

- [ ] **Step 3:** Run `PYTHONPATH=. pytest tests/test_mcp_audit_reason.py -q`. Expected: FAIL (`audit_source` missing).

- [ ] **Step 4: Implement it.** Add the module-level `audit_source = contextvars.ContextVar("audit_source", default=None)`. In `audit_reason`, when `audit_source.get()` is set, return `f"{reason or action} (via {source})"[:512]`. Otherwise return the existing `"AxiVale: ..."` form, also capped at 512. A ContextVar (instead of a new parameter threaded through ~40 executors) is how "audit_reason gets a source" is implemented. Asyncio tasks inherit it, so `members_dm`'s paced sends keep the attribution.

- [ ] **Step 5:** Run that test plus `tests/test_discord_actions.py`. Expected: PASS.

- [ ] **Step 6: Commit:** `feat(mcp): add deps and source-aware audit reasons`.

---

### Task 2: Encrypted auth store

**Files:**
- Create: `axitools/mcp/__init__.py`, `axitools/mcp/store.py`
- Test: `tests/test_mcp_store.py`

**Interfaces:**
- Produces `class McpAuthStore(root: Path, key: str | None = None)` with the DB file `root / "mcp_auth.sqlite"`, opened via `axitools.storage.connect_encrypted(path, key or resolve_db_key())`. All methods are sync (callers use `asyncio.to_thread`). Times are `float` epoch seconds.
  - `save_client(client_id: str, client_json: str) -> None`, `get_client(client_id: str) -> str | None`
  - `put_pending(state: str, data_json: str, expires_at: float) -> None`, `pop_pending(state: str) -> str | None` (single use; returns None when expired)
  - `put_code(code: str, data_json: str, expires_at: float) -> None` stores `sha256(code)`; `get_code(code: str) -> str | None` returns None when expired; `delete_code(code: str) -> None`
  - `put_token(token: str, kind: Literal["access","refresh"], user_id: int, client_id: str, scopes_json: str, expires_at: float) -> None` stores `sha256(token)` only
  - `get_token(token: str, kind: str) -> TokenRow | None`: None when missing, expired or the wrong kind; updates `last_used_at`
  - `delete_token(token: str) -> None`
  - `revoke_user(user_id: int) -> int` deletes every access and refresh token for the user and returns the count
  - `purge_expired(now: float | None = None) -> None`
  - `@dataclass(frozen=True) class TokenRow: user_id: int; client_id: str; scopes: list[str]; expires_at: float`
- Tables: `mcp_clients(client_id PK, client_json, created_at)`, `mcp_pending(state PK, data_json, expires_at)`, `mcp_codes(code_hash PK, data_json, expires_at)`, `mcp_tokens(token_hash PK, kind, user_id, client_id, scopes_json, expires_at, created_at, last_used_at)` with an index on `user_id`.

- [ ] **Step 1: Write the failing tests:**
  - `test_tokens_stored_hashed`: put an access token, then read the raw DB through `connect_encrypted` and assert the plaintext token appears in no column. Also check `get_token(tok, "access").user_id == 42`.
  - `test_wrong_kind_and_expiry`: `get_token(tok, "refresh") is None` for an access token. A token with `expires_at=time.time()-1` returns None.
  - `test_pending_and_code_single_use`: the second `pop_pending` returns None. After `delete_code`, `get_code` returns None.
  - `test_survives_reopen`: put a token, build a new `McpAuthStore(tmp_path)` and get it (Review Focus 4).
  - `test_revoke_user`: two tokens for user 1 and one for user 2. `revoke_user(1) == 2`, and user 2's token still resolves.

- [ ] **Step 2:** Run `PYTHONPATH=. pytest tests/test_mcp_store.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `McpAuthStore`.** Create the schema in `__init__` with `CREATE TABLE IF NOT EXISTS`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): encrypted OAuth state store`.

---

### Task 3: Live access check

**Files:**
- Create: `axitools/mcp/access.py`
- Test: `tests/test_mcp_access.py`

**Interfaces:**
- Produces:
  - `UNAVAILABLE = "Unavailable."`
  - `class AccessDenied(Exception)`, whose `str()` is always `UNAVAILABLE`.
  - `async def require_manager(bot, user_id: int, guild_id: int | str) -> tuple[discord.Guild, discord.Member]`. It raises `AccessDenied` when: `guild_id` isn't all digits; `policy_for(bot)` blocks `("discord_user", str(user_id))` or `("discord_server", str(guild_id))`; `bot.get_guild` returns None; the member isn't in `guild.get_member` and `await guild.fetch_member` raises `discord.NotFound`/`discord.HTTPException`; or `member.guild_permissions.manage_guild` is false.
  - `async def manageable_guilds(bot, user_id: int) -> list[dict]` returns `[{"id": str, "name": str, "icon": str | None}]` for every `bot.guilds` entry where `require_manager` succeeds. It uses the cache only (`get_member`, no fetch), so listing never makes N API calls.
  - `def user_blocked(bot, user_id: int) -> bool` is shared with Task 5.

- [ ] **Step 1: Write the failing tests.** Use `MagicMock` guilds and members. `guild_permissions.manage_guild` is a real bool. The policy is a real `RemoteConfig` whose denylist comes from `set_denylist([hash_identity(...)])`, using the helper `remote_config.py` already exposes (see `tests/test_api_access_policy.py` for how the existing tests build one).
  - `test_manager_passes`.
  - `test_no_manage_guild_denied`.
  - `test_permission_lost_between_calls`: the first call passes; flip `manage_guild=False`; the second call raises (Review Focus 1).
  - `test_bot_not_in_guild_denied` and `test_non_numeric_guild_denied` (Review Focus 2).
  - `test_fetch_member_fallback`: `get_member` returns None, `fetch_member` is an AsyncMock returning a manager, and the check passes.
  - `test_fetch_member_notfound_denied`.
  - `test_denylisted_user_denied` and `test_denylisted_server_denied`.
  - `test_all_denials_same_message`: `str(exc) == "Unavailable."` in every case.
  - `test_manageable_guilds_filters`: three guilds; the user manages one; one is denylisted. Expect exactly one entry, with a string `id`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `access.py`.**
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): live Manage Server access check`.

---

### Task 4: In-process REST bridge

**Files:**
- Create: `axitools/mcp/rest_bridge.py`
- Test: `tests/test_mcp_rest_bridge.py`

**Interfaces:**
- Consumes: the `_handle_*` functions in `axitools/api/server.py` (unchanged).
- Produces:
  - `class InternalRequest`: duck-types the parts of `web.Request` the handlers use.
    - `.app` is the dict `{"bot": bot}`.
    - `.match_info` is a dict of str, with `guild_id` always set.
    - `.query` is `multidict.MultiDict[str]`, with values stringified and `None` dropped.
    - `async def json()` returns the body. It raises `json.JSONDecodeError("no body", "", 0)` when the body is None, so `_parse_json_body` returns its normal 400.
    - It also supports `get(key, default=None)` and `__getitem__`/`__setitem__`.
  - `async def call_route(bot, handler, *, guild_id: int, path: dict[str, str] | None = None, query: dict | None = None, body: dict | None = None) -> tuple[int, Any]` awaits the handler and returns `(response.status, parsed_json_or_None)`. A 204 or empty body gives `None`. It parses `response.body` (bytes) with `json.loads`.

- [ ] **Step 1: Write the failing tests** against a real `StorageManager(tmp_path)` bot (copy `FakeBot` from `tests/test_api_app_keys.py`, adding `get_guild`):
  - `test_builds_roundtrip`: create via `_handle_builds_create` (201, has `build_id`); list via `_handle_builds_list` (one item); update via `_handle_builds_update` with `path={"build_id": id}`; delete (204, `None`).
  - `test_missing_body_is_400`: `_handle_builds_create` with `body=None` gives `(400, {"error": "invalid JSON body"})`.
  - `test_query_passthrough`: `_handle_audit_discord` with `query={"limit": 5, "actor": None}` gives 200. Assert that the handler saw `limit == "5"` and no `actor` key (patch storage to capture its args).
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `rest_bridge.py`.**
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): run REST handlers in-process`.

---

### Task 5: Discord OAuth proxy provider

**Files:**
- Create: `axitools/mcp/auth.py`
- Test: `tests/test_mcp_auth.py`

**Interfaces:**
- Consumes: `McpAuthStore` (Task 2), `user_blocked` (Task 3), and the SDK types from `mcp.server.auth.provider` (`AuthorizationParams`, `AuthorizationCode`, `RefreshToken`, `AccessToken`, `AuthorizeError`, `TokenError`, `construct_redirect_uri`) and `mcp.shared.auth` (`OAuthClientInformationFull`, `OAuthToken`).
- Produces `class DiscordOAuthProvider(bot, store: McpAuthStore, *, client_id: str, client_secret: str, public_url: str)`, implementing every async method of `OAuthAuthorizationServerProvider` except `exchange_identity_assertion` (leave the protocol default):
  - `register_client` / `get_client`: JSON via `client_info.model_dump_json()` / `OAuthClientInformationFull.model_validate_json`.
  - `authorize(client, params) -> str`:
    - Generate `state = secrets.token_urlsafe(32)`.
    - Store the pending record (`client_id`, `params.model_dump_json()`) for **10 minutes**.
    - Return `https://discord.com/oauth2/authorize?` with `client_id`, `redirect_uri={public_url}/oauth/discord/callback`, `response_type=code`, `scope=identify`, `state`, `prompt=none`.
  - `async def handle_discord_callback(request: starlette.requests.Request) -> starlette.responses.Response`:
    - Read `code` and `state` and `pop_pending(state)`. If missing or expired, return a 400 plain text "Sign-in expired. Start again from your MCP client."
    - POST `https://discord.com/api/oauth2/token` (form: `grant_type=authorization_code`, `code`, `redirect_uri`; HTTP basic auth with the client id and secret), then GET `https://discord.com/api/users/@me` with the Bearer token. Use `aiohttp`, 10 s timeout.
    - Drop the Discord token.
    - If `user_blocked`, redirect to the client's `redirect_uri` with `error=access_denied` and `error_description="Unavailable."`.
    - Otherwise create an MCP code: `secrets.token_urlsafe(32)`, **5 min**, `subject=str(user_id)`. Store `AuthorizationCode(...).model_dump_json()` and redirect 302 to `construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)`.
    - A Discord HTTP failure gives a 502 plain text "Discord sign-in failed. Try again."
  - `load_authorization_code` returns None unless the stored code's `client_id` matches. `exchange_authorization_code` deletes the code and issues tokens.
  - Token issuance (shared private helper):
    - The access token is `secrets.token_urlsafe(32)` with a TTL of **3600 s**. The refresh token has a TTL of **30 × 86400 s**. Both go through `put_token` with `user_id=int(subject)`.
    - Return `OAuthToken(access_token=..., token_type="Bearer", expires_in=3600, refresh_token=..., scope=" ".join(scopes))`.
  - `load_refresh_token` returns None when the user is blocked. `exchange_refresh_token` deletes the old refresh token first, then issues a new pair (rotation).
  - `load_access_token(token) -> AccessToken | None` returns `AccessToken(token, client_id, scopes, expires_at=int(...), subject=str(user_id))`.
  - `revoke_token(token)` deletes that token.

- [ ] **Step 1: Write the failing tests.** Use `mock_aioresponse` (conftest) for the Discord endpoints. Build the callback request with `starlette.requests.Request({"type": "http", "query_string": b"code=c&state=s", ...})`, or call through Starlette `TestClient` on a one-route app.
  - `test_authorize_redirects_to_discord_identify_only`: parse the URL and assert `scope == ["identify"]`, plus the state and redirect_uri.
  - `test_callback_issues_code_bound_to_user`: Discord `/users/@me` returns `{"id": "123456789012345678", "username": "alice"}`. Expect a 302 to the client redirect with `code` and the original `state`. `load_authorization_code(...).subject == "123456789012345678"`.
  - `test_callback_unknown_state_400`.
  - `test_callback_blocked_user_gets_access_denied`.
  - `test_discord_token_not_stored`: after the callback, the Discord access token string appears in no row of `mcp_auth.sqlite`.
  - `test_code_single_use`.
  - `test_refresh_rotates_and_old_token_dies`: exchange once and assert the old refresh token now gives `load_refresh_token(...) is None` (Review Focus 3).
  - `test_refresh_refused_when_blocked`.
  - `test_access_token_ttl_one_hour`: `expires_at` is within ±5 s of `now + 3600`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `auth.py`.**
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): Discord sign-in OAuth provider`.

---

### Task 6: Tools

**Files:**
- Create: `axitools/mcp/tools.py`
- Test: `tests/test_mcp_tools.py`

**Interfaces:**
- Consumes: `require_manager`, `manageable_guilds`, `AccessDenied`, `UNAVAILABLE` (Task 3); `call_route` (Task 4); `discord_actions.audit_source`, `ACTIONS`, `registry_listing` (Task 1); the `_handle_*` functions in `axitools/api/server.py`.
- Produces:
  - `def register_tools(mcp: MCPServer, bot) -> None`.
  - `def current_user_id() -> int`, which reads `mcp.server.auth.middleware.auth_context.get_access_token().subject`. Tests monkeypatch this.
  - Tool results are JSON-able: the REST JSON on 2xx, `{"ok": True}` for a 204, and `{"error": ..., "status": n}` for other 4xx. An `AccessDenied` returns the string `"Unavailable."`.

Every server-scoped tool follows the same pattern, in one wrapper:
1. `require_manager(bot, current_user_id(), guild_id)` gives the member.
2. Set `audit_source` to `f"AxiTools MCP for {member.name} {member.id}"` for the duration of the call.
3. `call_route(...)`.
4. Log one INFO line, `mcp tool=%s user=%s guild=%s status=%s`, with no arguments or content.
5. Reset `audit_source` in a `finally`.

Tool table (`guild_id: str` is the first argument on every tool except `list_servers` and `discord_actions_list`; R = `readOnlyHint=True`, D = `destructiveHint=True`, W = neither):

| Tool | Handler | Extra args → path/query/body | Hint |
|---|---|---|---|
| list_servers | `manageable_guilds` | — | R |
| builds_list | `_handle_builds_list` | — | R |
| builds_create | `_handle_builds_create` | `build: dict` → body | W |
| builds_update | `_handle_builds_update` | `build_id`, `changes: dict` → path, body | W |
| builds_delete | `_handle_builds_delete` | `build_id` | D |
| comp_config_get / comp_config_update | `_handle_comp_config_get` / `_patch` | `changes: dict` | R / W |
| comp_presets_list / _upsert / _delete | `_handle_comp_presets_*` | `name`, `preset: dict` | R / W / D |
| comp_schedules_list / _upsert / _delete | `_handle_comp_schedules_*` | `schedule_id`, `schedule: dict` | R / W / D |
| config_get / config_update | `_handle_config_get` / `_patch` | `changes: dict` | R / W |
| audit_discord | `_handle_audit_discord` | `limit, event_type, actor, target, since_id` → query | R |
| audit_gw2 | `_handle_audit_gw2` | `limit, event_type, user, since_log_id` → query | R |
| rss_list / rss_upsert / rss_delete | `_handle_rss_*` | `name`, `feed: dict` | R / W / D |
| streams_list / streams_upsert / streams_delete | `_handle_streams_*` | `name`, `stream: dict` | R / W / D |
| alliance_get / alliance_set | `_handle_alliance_get` / `_put` | `alliance: dict` | R / W |
| guild_roles_get / _set / _delete | `_handle_guild_roles_*` | `gw2_guild_id`, `mapping: dict` | R / W / D |
| guild_roles_allowlist_set | `_handle_guild_roles_allowlist_put` | `allowlist: dict` | W |
| members_linked | `_handle_members_linked` | — | R |
| key_holders | `_handle_key_holders` | `account_names: list[str]` → body `{"account_names": ...}` | R |
| discord_snapshot | `_handle_discord_snapshot` | `include_members: bool=False` → query `include=members` | R |
| discord_messages | `_handle_discord_messages` | `channel_id, thread_id, limit, before, after` → query | R |
| discord_actions_list | `registry_listing()` | — | R |
| discord_action | `_handle_discord_actions_post` | `action, params: dict` → body | W |
| discord_action_destructive | `_handle_discord_actions_post` | `action, params: dict` → body | D |

`discord_action` accepts only `ACTIONS` entries with `destructive=False`, and `discord_action_destructive` only entries with `destructive=True`. A wrong-set action returns `{"error": "use discord_action_destructive for <action>"}` (or the reverse) before any access check runs. Static annotations can't vary per action, so this split is what lets clients ask for confirmation on destructive actions only. Each tool description says what it does and that ids are strings. The `list_servers` description says to call it first.

- [ ] **Step 1: Write the failing tests.** Build a real `MCPServer("AxiTools")`, call `register_tools`, then use `await mcp.call_tool(name, args)` and `await mcp.list_tools()`. Monkeypatch `tools.current_user_id` to return the test user. The bot is the Task 4 `FakeBot` with a MagicMock guild whose `get_member` returns a manager.
  - `test_every_rest_route_has_a_tool`: the tool names exactly match the table.
  - `test_annotations`: every R tool has `readOnlyHint=True`, every D tool has `destructiveHint=True`, and `discord_action` has neither.
  - `test_list_servers_only_manageable`.
  - `test_builds_create_then_list`: a round trip through the real storage.
  - `test_non_manager_gets_unavailable`, for `builds_list` and `discord_action` alike.
  - `test_unknown_guild_unavailable` with `guild_id="999"` and `test_garbage_guild_unavailable` with `guild_id="abc"` (Review Focus 2).
  - `test_destructive_split`: `discord_action` with a destructive action name gives the redirect error. Executors are never called (patch `ACTIONS[...]["executor"]` with an AsyncMock and assert `not_awaited`).
  - `test_audit_source_set_during_action`: patch an executor so it records `audit_reason(None, "x")`. Expect `"x (via AxiTools MCP for alice <id>)"`. After the call, `audit_source.get() is None`.
  - `test_call_logged_without_content`: use `caplog`. The single INFO line contains the tool, user and guild, and doesn't contain the body text.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `tools.py`.** Write the table as data (name, handler, arg mapping, hint) and register it in a loop, so the table and the code can't drift. Use explicit typed signatures where the SDK needs them for the input schema: build each tool function from a small factory per argument shape, instead of `**kwargs`.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): AxiTools tools over the REST handlers`.

---

### Task 7: Server wiring, rate limit, bot startup

**Files:**
- Create: `axitools/mcp/server.py`
- Modify: `axitools/bot.py:57` (attribute), `:106` (start), `:193-200` (close)
- Test: `tests/test_mcp_server.py`

**Interfaces:**
- Consumes: Tasks 2, 5 and 6.
- Produces:
  - `def mcp_config_from_env() -> McpConfig | None` returns None unless all three env vars are set. `McpConfig(client_id, client_secret, public_url, host="127.0.0.1", port=int(AXITOOLS_MCP_PORT or 8643))`, with `public_url.rstrip("/")`.
  - `def build_mcp_app(bot, config: McpConfig, store: McpAuthStore) -> starlette.applications.Starlette`:
    - `MCPServer("AxiTools", auth_server_provider=provider, auth=AuthSettings(issuer_url=public_url, resource_server_url=f"{public_url}/mcp", client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=["axitools"], default_scopes=["axitools"]), revocation_options=RevocationOptions(enabled=True), required_scopes=["axitools"]))`.
    - Register the callback with `mcp.custom_route("/oauth/discord/callback", methods=["GET"])` and call `register_tools`.
    - Return `mcp.streamable_http_app(transport_security=TransportSecuritySettings(allowed_hosts=[urlsplit(public_url).netloc, "127.0.0.1:*"], ...))`, wrapped in `RateLimitMiddleware`. Check the `TransportSecuritySettings` field names in `mcp/server/transport_security.py` before writing this.
  - `class RateLimitMiddleware` (pure ASGI): for the paths `/register`, `/authorize`, `/token`, `/revoke` and `/oauth/discord/callback`, it allows **20 requests per minute, burst 10**, per client IP. The client IP is the `cf-connecting-ip` header, else `scope["client"][0]`. Reuse `axitools.api.bridge_worker.RateLimiter`. Over the limit it returns a 429 JSON `{"error": "rate_limited"}` with `Retry-After`. Other paths pass through.
  - `class _QuietServer(uvicorn.Server)` overrides `capture_signals` (a context manager in current uvicorn; check `uvicorn/server.py` for the installed version) to yield without touching signal handlers.
  - `async def start_mcp(bot) -> McpHandle | None`:
    - Returns None (with one INFO log, "AxiTools MCP disabled: set DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET and AXITOOLS_MCP_URL") when the config is None.
    - Otherwise it builds the store at `bot.storage.root`, creates the app, and starts `_QuietServer(uvicorn.Config(app, host, port, log_level="warning", lifespan="on"))` with `asyncio.create_task(server.serve())`, then waits until `server.started` (poll up to 10 s).
    - It logs "AxiTools MCP listening on http://host:port (public <url>/mcp)" and schedules an hourly `store.purge_expired`.
    - `McpHandle.stop()` sets `should_exit`, awaits the task and cancels the purge task.
  - In `bot.py`, after `start_api`, call `self._mcp = await start_mcp(self)` inside `try/except OSError` with a warning, mirroring the API. In `close()`, call `await self._mcp.stop()` when it's set, before the API cleanup.

- [ ] **Step 1: Write the failing tests:**
  - `test_disabled_without_env`: `start_mcp(MagicMock())` returns None when any one of the three vars is unset.
  - `test_discovery_metadata` (Starlette `TestClient(build_mcp_app(...))`): `GET /.well-known/oauth-authorization-server` gives 200 with `issuer == "https://mcp.example"`, a `registration_endpoint` and a `revocation_endpoint`. `GET /.well-known/oauth-protected-resource/mcp` (or the path the SDK serves; assert whichever one returns 200) lists `https://mcp.example/mcp`.
  - `test_mcp_requires_bearer`: `POST /mcp` without a token gives 401 with a `WWW-Authenticate` header.
  - `test_full_flow_reaches_tools`, end to end with Discord mocked:
    - register a client;
    - `/authorize` with PKCE gives a redirect to Discord;
    - `/oauth/discord/callback` gives a redirect with a code;
    - `/token` gives an access token;
    - `POST /mcp` `initialize`, then `tools/call list_servers` with the bearer, returns the one managed guild.
    - If driving the streamable-HTTP handshake through TestClient gets fiddly, assert `initialize` returns 200 and verify `list_servers` via `provider.load_access_token`, then call the tool directly.
  - `test_rate_limit`: the 11th rapid `POST /register` from the same `cf-connecting-ip` gives 429, while a different IP still gets through.
  - `test_signal_handlers_untouched` (Review Focus 5): record `signal.getsignal(SIGINT/SIGTERM)`, `start_mcp` on port 0 with env set, `stop()`, then assert both are unchanged and the task is done.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `server.py` and the `bot.py` wiring.**
- [ ] **Step 4:** Run `PYTHONPATH=. pytest tests/test_mcp_server.py tests/test_bot_sanity.py -q`. Expected: PASS.
- [ ] **Step 5: Commit:** `feat(mcp): serve the MCP from the bot process`.

---

### Task 8: Owner revoke CLI, README, full suite

**Files:**
- Create: `axitools/mcp/__main__.py`
- Modify: `README.md`
- Test: `tests/test_mcp_store.py` (add)

**Interfaces:**
- Consumes: `McpAuthStore.revoke_user` (Task 2).
- Produces: `def main(argv: list[str] | None = None) -> int`. The usage is `python -m axitools.mcp revoke-user <discord_user_id>`. It loads `.env` (python-dotenv, as the bot does) and opens `McpAuthStore(data_root)`, where the data root comes from the same resolution the bot uses for `StorageManager` (`AXITOOLS_DATA_DIR`; find the helper in `axitools/storage.py` or `bot.py` and reuse it). It prints `Signed out <n> token(s).` and returns 0. A non-numeric id prints usage and returns 2.

- [ ] **Step 1: Write the failing test** `test_cli_revoke_user`: with `AXITOOLS_DATA_DIR=tmp_path` and two tokens for user 7, `main(["revoke-user", "7"]) == 0`, the stdout contains `Signed out 2 token(s).`, and `main(["revoke-user", "x"]) == 2`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3: Implement `__main__.py`.**
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5: README section "MCP server (AI assistants)"** covering:
  - What it is.
  - How to connect: `claude mcp add --transport http axitools https://mcp.axi.link/mcp`, or a claude.ai custom connector at the same URL.
  - Access: servers where you have Manage Server and the bot is present; it acts with the bot's permissions; destructive tools are flagged.
  - Self-hosting env vars: `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `AXITOOLS_MCP_URL`, `AXITOOLS_MCP_PORT`. Add the redirect URI `<AXITOOLS_MCP_URL>/oauth/discord/callback` in the Discord developer portal.
  - Signing a user out: `python -m axitools.mcp revoke-user <id>`.
- [ ] **Step 6: Full suite, once:** `PYTHONPATH=. pytest tests -q`. Expected: all pass, the same count as before plus the new tests.
- [ ] **Step 7: Name check:** run `git diff main --stat` and grep the diff for darkharasho's real name (see `~/.claude/CLAUDE.md`). Expected: no matches.
- [ ] **Step 8: Commit:** `feat(mcp): owner sign-out CLI and README`.

---

## Rollout (after merge; not part of the coding tasks)

1. Discord developer portal → the bot application → OAuth2 → add the redirect `https://mcp.axi.link/oauth/discord/callback`. Copy the client secret.
2. venus `.env`: `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `AXITOOLS_MCP_URL=https://mcp.axi.link`.
3. Cloudflare tunnel (remotely managed): add the ingress `mcp.axi.link → http://127.0.0.1:8643`.
4. Deploy (`git pull` + `systemctl --user restart axitools`). Check the log for "AxiTools MCP listening".
5. Connect from Claude Code and claude.ai. Run sign-in → `list_servers` → a read → a write. Check the Discord audit log shows "(via AxiTools MCP for …)".
