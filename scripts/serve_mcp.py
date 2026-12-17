"""Serve one of the MCP servers over streamable HTTP (for the Foundry-hosted agent or other MCP clients).
  python scripts/serve_mcp.py billing --port 8110     -> http://localhost:8110/mcp
Calls into services use a short-lived agent identity token."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agents.mcp_servers import CALLER_TOKEN, SERVERS  # noqa: E402
from common.auth import issue_token  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("server", choices=list(SERVERS))
ap.add_argument("--port", type=int, default=8110)
a = ap.parse_args()
CALLER_TOKEN.set(issue_token(f"agent:mcp-{a.server}", "agent", minutes=60 * 24))
srv = SERVERS[a.server]
srv.settings.port, srv.settings.host = a.port, "0.0.0.0"
srv.run(transport="streamable-http")
