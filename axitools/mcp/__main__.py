"""Owner CLI for the AxiTools MCP server.

Usage: python -m axitools.mcp revoke-user <discord_user_id>
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

USAGE = "usage: python -m axitools.mcp revoke-user <discord_user_id>"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "revoke-user" or not args[1].isdigit():
        print(USAGE)
        return 2
    load_dotenv()
    from axitools.mcp.store import McpAuthStore
    from axitools.storage import resolve_storage_root

    count = McpAuthStore(resolve_storage_root()).revoke_user(int(args[1]))
    print(f"Signed out {count} token(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
