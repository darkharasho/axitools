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

def test_long_reason_keeps_via_suffix():
    source = "AxiTools MCP for bob 1"
    token = da.audit_source.set(source)
    try:
        out = da.audit_reason("x" * 600, "a")
    finally:
        da.audit_source.reset(token)
    assert len(out) == 512
    assert out.endswith(f" (via {source})")
