"""CLI entry point for TikTok Shop MCP Server"""

import sys
from .server import main as run_server


def cli():
    """Command-line entry point for the TikTok Shop MCP server"""
    # stdout carries the MCP stdio protocol; anything else printed there corrupts it.
    try:
        run_server()
    except KeyboardInterrupt:
        print("Server shut down by user.", file=sys.stderr)
        sys.exit(0)
    except Exception as e:
        print(f"Server failed to start: {e}", file=sys.stderr)
        sys.exit(1)
