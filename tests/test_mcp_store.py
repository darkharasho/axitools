import json
import time

from axitools.db_key import resolve_db_key
from axitools.mcp.store import McpAuthStore
from axitools.storage import connect_encrypted


def _far():
    return time.time() + 3600


def test_tokens_stored_hashed(tmp_path):
    store = McpAuthStore(tmp_path)
    tok = "plain-secret-token-123"
    store.put_token(tok, "access", 42, "client", '["identify"]', _far())
    with connect_encrypted(tmp_path / "mcp_auth.sqlite", resolve_db_key()) as conn:
        rows = conn.execute("SELECT * FROM mcp_tokens").fetchall()
    assert len(rows) == 1
    assert all(tok not in str(v) for v in tuple(rows[0]))
    row = store.get_token(tok, "access")
    assert row.user_id == 42
    assert row.client_id == "client"
    assert row.scopes == ["identify"]


def test_wrong_kind_and_expiry(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_token("a", "access", 1, "c", "[]", _far())
    assert store.get_token("a", "refresh") is None
    store.put_token("b", "access", 1, "c", "[]", time.time() - 1)
    assert store.get_token("b", "access") is None


def test_pending_and_code_single_use(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_pending("st", "{}", _far())
    assert store.pop_pending("st") == "{}"
    assert store.pop_pending("st") is None
    store.put_pending("old", "{}", time.time() - 1)
    assert store.pop_pending("old") is None
    store.put_code("cd", '{"a":1}', _far())
    assert store.get_code("cd") == '{"a":1}'
    store.delete_code("cd")
    assert store.get_code("cd") is None
    store.put_code("exp", "{}", time.time() - 1)
    assert store.get_code("exp") is None


def test_survives_reopen(tmp_path):
    McpAuthStore(tmp_path).put_token("t", "refresh", 7, "c", "[]", _far())
    store = McpAuthStore(tmp_path)
    assert store.get_token("t", "refresh").user_id == 7


def test_revoke_user(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_token("a", "access", 1, "c", "[]", _far())
    store.put_token("b", "refresh", 1, "c", "[]", _far())
    store.put_token("c", "access", 2, "c", "[]", _far())
    assert store.revoke_user(1) == 2
    assert store.get_token("a", "access") is None
    assert store.get_token("c", "access").user_id == 2


def test_clients_delete_and_purge(tmp_path):
    store = McpAuthStore(tmp_path)
    assert store.get_client("x") is None
    store.save_client("x", '{"c":1}')
    assert store.get_client("x") == '{"c":1}'
    store.put_token("a", "access", 1, "c", "[]", time.time() - 1)
    store.put_token("b", "access", 1, "c", "[]", _far())
    store.put_pending("p", "{}", time.time() - 1)
    store.put_code("c", "{}", time.time() - 1)
    store.purge_expired()
    with connect_encrypted(tmp_path / "mcp_auth.sqlite", resolve_db_key()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mcp_tokens").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM mcp_pending").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM mcp_codes").fetchone()[0] == 0
    store.delete_token("b")
    assert store.get_token("b", "access") is None


def test_delete_token_and_code_report_removal(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_token("t", "refresh", 1, "c", "[]", _far())
    assert store.delete_token("t") is True
    assert store.delete_token("t") is False
    store.put_code("cd", "{}", _far())
    assert store.delete_code("cd") is True
    assert store.delete_code("cd") is False


def test_expired_refresh_token_returns_none(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_token("r", "refresh", 1, "c", "[]", time.time() - 1)
    assert store.get_token("r", "refresh") is None


def test_get_pending_does_not_consume(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_pending("st", "{}", _far())
    assert store.get_pending("st") == "{}"
    assert store.get_pending("st") == "{}"
    assert store.pop_pending("st") == "{}"
    assert store.get_pending("st") is None
    store.put_pending("old", "{}", time.time() - 1)
    assert store.get_pending("old") is None
    assert store.get_pending("missing") is None


def test_cli_revoke_user(tmp_path, monkeypatch, capsys):
    from axitools.mcp.__main__ import main

    monkeypatch.setenv("AXITOOLS_DATA_DIR", str(tmp_path))
    store = McpAuthStore(tmp_path)
    store.put_token("t1", "access", 7, "c", "[]", _far())
    store.put_token("t2", "refresh", 7, "c", "[]", _far())
    assert main(["revoke-user", "7"]) == 0
    assert "Signed out 2 token(s)." in capsys.readouterr().out
    assert store.get_token("t1", "access") is None
    assert main(["revoke-user", "x"]) == 2


def test_cli_missing_db_refuses_and_creates_nothing(tmp_path, monkeypatch, capsys):
    from axitools.mcp.__main__ import main

    monkeypatch.setenv("AXITOOLS_DATA_DIR", str(tmp_path))
    assert main(["revoke-user", "7"]) == 1
    out = capsys.readouterr().out
    assert str(tmp_path / "mcp_auth.sqlite") in out
    assert not (tmp_path / "mcp_auth.sqlite").exists()
    assert list(tmp_path.iterdir()) == []


def test_cli_rejects_non_ascii_digits(tmp_path, monkeypatch):
    from axitools.mcp.__main__ import main

    monkeypatch.setenv("AXITOOLS_DATA_DIR", str(tmp_path))
    assert main(["revoke-user", "\u0667"]) == 2


def test_revoke_user_deletes_that_users_codes(tmp_path):
    store = McpAuthStore(tmp_path)
    store.put_code("mine", json.dumps({"subject": "7", "client_id": "c"}), _far())
    store.put_code("theirs", json.dumps({"subject": "8", "client_id": "c"}), _far())
    store.revoke_user(7)
    assert store.get_code("mine") is None
    assert store.get_code("theirs") is not None


def test_purge_removes_only_idle_old_clients(tmp_path):
    store = McpAuthStore(tmp_path)
    for cid in ("idle", "fresh", "with_token", "with_code", "with_pending"):
        store.save_client(cid, "{}")
    old = time.time() - 31 * 24 * 3600
    with connect_encrypted(tmp_path / "mcp_auth.sqlite", resolve_db_key()) as conn:
        conn.execute("UPDATE mcp_clients SET created_at = ? WHERE client_id != 'fresh'", (old,))
        conn.commit()
    store.put_token("t", "access", 1, "with_token", "[]", _far())
    store.put_code("cd", json.dumps({"client_id": "with_code"}), _far())
    store.put_pending("st", json.dumps({"client_id": "with_pending"}), _far())
    store.purge_expired()
    assert store.get_client("idle") is None
    for cid in ("fresh", "with_token", "with_code", "with_pending"):
        assert store.get_client(cid) == "{}", cid
