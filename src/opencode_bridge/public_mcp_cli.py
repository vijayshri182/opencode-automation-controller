"""Public-safe, read-only MCP entrypoint.

Separate from the local controller CLI. This process:
- binds loopback only on a dedicated port (default 8797)
- requires dedicated PUBLIC_MCP_AUTH_TOKEN (fail closed)
- does not load .env
- does not instantiate orchestrator, OpenCode adapter, TaskController,
  research executor, browser/project reader, observer, or DB
- exposes exactly two harmless tools: public_health, public_echo_message
"""

import argparse
import os
import sys
from pathlib import Path

# Prevent local .env loading before config is imported by any module.
# Must be unconditional: public mode cannot inherit a caller-provided false value.
os.environ["OPENCODE_SKIP_DOTENV"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opencode_bridge.config import PUBLIC_MCP_DEFAULT_PORT, public_mcp_auth_token
from opencode_bridge.mcp_server import MCPServer, MCPServerHTTP, PUBLIC_TOOL_DEFINITIONS

PUBLIC_ALLOWED_TOOLS = {t["name"] for t in PUBLIC_TOOL_DEFINITIONS}


def build_public_server(host: str = "127.0.0.1", port: int = PUBLIC_MCP_DEFAULT_PORT,
                        token: str | None = None, rate_limit_requests: int = 60,
                        rate_limit_window_seconds: float = 60.0):
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"only loopback host allowed; got {host!r}")
    resolved_token = public_mcp_auth_token() if token is None else token
    if not resolved_token:
        raise ValueError("PUBLIC_MCP_AUTH_TOKEN is required (fail closed)")
    mcp = MCPServer(
        orchestrator=None,
        token_provider=lambda: resolved_token,
        project_registry=None,
        project_reader=None,
        observer=None,
        research_executor=None,
        allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS),
        public_mode=True,
    )
    http = MCPServerHTTP(
        mcp,
        host=host,
        port=port,
        rate_limit_requests=rate_limit_requests,
        rate_limit_window_seconds=rate_limit_window_seconds,
    )
    return http, mcp


def main(argv=None):
    parser = argparse.ArgumentParser(description="Public-safe read-only MCP server (no execution)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PUBLIC_MCP_DEFAULT_PORT)
    parser.add_argument("--rate-limit-requests", type=int, default=60)
    parser.add_argument("--rate-limit-window-seconds", type=float, default=60.0)
    args = parser.parse_args(argv)

    try:
        http, mcp = build_public_server(
            host=args.host,
            port=args.port,
            rate_limit_requests=args.rate_limit_requests,
            rate_limit_window_seconds=args.rate_limit_window_seconds,
        )
    except Exception as exc:
        print(f"ERROR: failed to initialize public MCP server: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    server = http.create_http_server()
    print(f"Public-safe MCP server starting on http://{args.host}:{server.server_port}")
    print("Mode: PUBLIC_READ_ONLY")
    print(f"Allowed tools: {sorted(PUBLIC_ALLOWED_TOOLS)}")
    print("Execution components: none")
    print("Auth token configured: True")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
