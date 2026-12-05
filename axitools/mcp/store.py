"""Encrypted SQLite persistence for the MCP server's OAuth state."""
from __future__ import annotations

import contextlib
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from axitools.db_key import resolve_db_key
from axitools.storage import connect_encrypted


CLIENT_RETENTION_SECONDS = 30 * 24 * 3600


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenRow:
    user_id: int
    client_id: str
    scopes: list[str]
    expires_at: float


class McpAuthStore:
    """OAuth clients, pending authorizations, auth codes and tokens.

    Codes and tokens are stored only as sha256 hex hashes.
    """

    def __init__(self, root: Path, key: Optional[str] = None) -> None:
        self.root = root
        self.path = root / "mcp_auth.sqlite"
        self._key = key or resolve_db_key()
        self._ensure_schema()

    @contextlib.contextmanager
    def _connect(self):
        connection = connect_encrypted(self.path, self._key)
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS mcp_clients (
                    client_id TEXT PRIMARY KEY,
                    client_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_pending (
                    state TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_codes (
                    code_hash TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_tokens (
                    token_hash TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_mcp_tokens_user ON mcp_tokens(user_id);
                """
            )

    # Clients -------------------------------------------------------------
    def save_client(self, client_id: str, client_json: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO mcp_clients (client_id, client_json, created_at) VALUES (?, ?, ?)",
                (client_id, client_json, time.time()),
            )

    def get_client(self, client_id: str) -> Optional[str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT client_json FROM mcp_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        return row["client_json"] if row else None

    # Pending authorizations ---------------------------------------------
    def put_pending(self, state: str, data_json: str, expires_at: float) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO mcp_pending (state, data_json, expires_at) VALUES (?, ?, ?)",
                (state, data_json, expires_at),
            )

    def get_pending(self, state: str) -> Optional[str]:
        """Read a pending authorization without consuming it; None if expired."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT data_json, expires_at FROM mcp_pending WHERE state = ?", (state,)
            ).fetchone()
        if row is None or row["expires_at"] <= time.time():
            return None
        return row["data_json"]

    def pop_pending(self, state: str) -> Optional[str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT data_json, expires_at FROM mcp_pending WHERE state = ?", (state,)
            ).fetchone()
            if row is None:
                return None
            deleted = connection.execute(
                "DELETE FROM mcp_pending WHERE state = ?", (state,)
            ).rowcount
        if not deleted or row["expires_at"] <= time.time():
            return None
        return row["data_json"]

    # Authorization codes ---------------------------------------------------
    def put_code(self, code: str, data_json: str, expires_at: float) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO mcp_codes (code_hash, data_json, expires_at) VALUES (?, ?, ?)",
                (_hash(code), data_json, expires_at),
            )

    def get_code(self, code: str) -> Optional[str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT data_json, expires_at FROM mcp_codes WHERE code_hash = ?",
                (_hash(code),),
            ).fetchone()
        if row is None or row["expires_at"] <= time.time():
            return None
        return row["data_json"]

    def delete_code(self, code: str) -> bool:
        """Delete the code; True only if a row was actually removed."""
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM mcp_codes WHERE code_hash = ?", (_hash(code),))
            return cursor.rowcount > 0

    # Tokens ---------------------------------------------------------------
    def put_token(
        self,
        token: str,
        kind: Literal["access", "refresh"],
        user_id: int,
        client_id: str,
        scopes_json: str,
        expires_at: float,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO mcp_tokens
                    (token_hash, kind, user_id, client_id, scopes_json, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (_hash(token), kind, int(user_id), client_id, scopes_json, expires_at, time.time()),
            )

    def get_token(self, token: str, kind: str) -> Optional[TokenRow]:
        token_hash = _hash(token)
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT kind, user_id, client_id, scopes_json, expires_at FROM mcp_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None or row["kind"] != kind or row["expires_at"] <= now:
                return None
            connection.execute(
                "UPDATE mcp_tokens SET last_used_at = ? WHERE token_hash = ?", (now, token_hash)
            )
        return TokenRow(
            user_id=int(row["user_id"]),
            client_id=row["client_id"],
            scopes=list(json.loads(row["scopes_json"])),
            expires_at=float(row["expires_at"]),
        )

    def delete_token(self, token: str) -> bool:
        """Delete the token; True only if a row was actually removed."""
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM mcp_tokens WHERE token_hash = ?", (_hash(token),))
            return cursor.rowcount > 0

    def revoke_user(self, user_id: int) -> int:
        """Delete the user's tokens and unused codes; returns the token count."""
        with self._connect() as connection:
            count = connection.execute(
                "DELETE FROM mcp_tokens WHERE user_id = ?", (int(user_id),)
            ).rowcount
            # Codes keep the Discord subject in their JSON payload.
            for code_hash, data_json in connection.execute(
                "SELECT code_hash, data_json FROM mcp_codes"
            ).fetchall():
                try:
                    subject = json.loads(data_json).get("subject")
                except (ValueError, AttributeError):
                    continue
                if str(subject) == str(int(user_id)):
                    connection.execute("DELETE FROM mcp_codes WHERE code_hash = ?", (code_hash,))
            return count

    def purge_expired(self, now: Optional[float] = None) -> None:
        cutoff = time.time() if now is None else now
        with self._connect() as connection:
            for table in ("mcp_pending", "mcp_codes", "mcp_tokens"):
                connection.execute(f"DELETE FROM {table} WHERE expires_at <= ?", (cutoff,))
            # Registered clients with no tokens, pending authorizations or codes
            # (those are purged above), older than 30 days.
            in_use = {row[0] for row in connection.execute("SELECT client_id FROM mcp_tokens")}
            for table in ("mcp_pending", "mcp_codes"):
                for row in connection.execute(f"SELECT data_json FROM {table}"):
                    try:
                        in_use.add(json.loads(row[0]).get("client_id"))
                    except (ValueError, AttributeError):
                        continue
            old = connection.execute(
                "SELECT client_id FROM mcp_clients WHERE created_at <= ?",
                (cutoff - CLIENT_RETENTION_SECONDS,),
            ).fetchall()
            for row in old:
                if row[0] not in in_use:
                    connection.execute("DELETE FROM mcp_clients WHERE client_id = ?", (row[0],))
