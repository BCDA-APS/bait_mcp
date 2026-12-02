"""The server must answer both MCP protocol eras over stdio.

MCP SDK 2.x clients open with a `server/discover` request. A server built on SDK 1.x
rejected it, logged ~90 lines of pydantic validation errors, and the client fell
back to the old initialize handshake. Older clients (e.g. EAA's locked fastmcp 2.x)
still use that handshake, so both paths are tested against the real stdio server.
"""

import asyncio
import os
import sys

from mcp import StdioServerParameters
from mcp.client import Client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

SERVER = StdioServerParameters(
    command=sys.executable,
    args=["-m", "bait_mcp.mcp_server", "--transport", "stdio",
          "--zmq-control-addr", "tcp://localhost:1"],  # no queueserver needed to list tools
    env=dict(os.environ),  # keep PYTHONPATH so the subprocess finds bait_mcp
)


def _connect(mode):
    async def run():
        async with Client(SERVER, mode=mode) as client:
            tools = await client.list_tools()
            return client.protocol_version, len(tools.tools)

    return asyncio.run(run())


def test_modern_client_is_answered_via_server_discover():
    version, n_tools = _connect("auto")
    # A modern version means server/discover succeeded; a fallback would give a
    # handshake-era version (what happened with the SDK 1.x server).
    assert version in MODERN_PROTOCOL_VERSIONS
    assert n_tools == 12


def test_legacy_handshake_client_still_works():
    version, n_tools = _connect("legacy")
    assert version not in MODERN_PROTOCOL_VERSIONS
    assert n_tools == 12
