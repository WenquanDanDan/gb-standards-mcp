#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline smoke test for all MCP servers.

Launches every server over stdio and verifies:
  * the JSON-RPC handshake (initialize),
  * notification silence,
  * the tool list and server name,
  * ping.

No network access is required: only ``initialize`` / ``tools/list`` / ``ping``
are called. Run from anywhere:

    python tests/smoke_stdio.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SERVERS = {
    "openstd": "openstd_server.py",
    "cfsa": "cfsa_server.py",
    "ccsn": "ccsn_server.py",
    "mee": "mee_server.py",
}

EXPECTED_TOOLS = {
    "openstd": ["openstd_search", "openstd_check", "openstd_download"],
    "cfsa": ["cfsa_search", "cfsa_check", "cfsa_download"],
    "ccsn": ["ccsn_search", "ccsn_check", "ccsn_download"],
    "mee": ["mee_search", "mee_check", "mee_download"],
}


def _frames(messages):
    return "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)


def check_server(server: str, script: str, config_dir: Path) -> list:
    env = dict(os.environ)
    env["CHINASTD_CONFIG_DIR"] = str(config_dir)
    env["CHINASTD_WORKSPACE"] = str(ROOT)
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "offline-smoke", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ]
    proc = subprocess.run(
        [sys.executable, str(ROOT / "servers" / script)],
        input=_frames(messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError("%s exited with %s\nstderr:\n%s" % (server, proc.returncode, proc.stderr))
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) != 3:
        raise AssertionError("%s expected 3 responses (notification must be silent), got %d: %r" % (server, len(lines), lines))
    responses = {}
    for line in lines:
        message = json.loads(line)
        responses[message["id"]] = message
    init = responses[1]["result"]
    if init["serverInfo"]["name"] != server:
        raise AssertionError("%s serverInfo.name = %r" % (server, init["serverInfo"]["name"]))
    if not responses[1]["result"]["capabilities"].get("tools") == {}:
        raise AssertionError("%s capabilities.tools missing" % server)
    tools = [tool["name"] for tool in responses[2]["result"]["tools"]]
    if tools != EXPECTED_TOOLS[server]:
        raise AssertionError("%s tools = %r, expected %r" % (server, tools, EXPECTED_TOOLS[server]))
    if responses[3].get("result") != {}:
        raise AssertionError("%s ping did not return {}" % server)
    return tools


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="china-std-mcp-smoke-") as tmp:
        config_dir = Path(tmp)
        for server in SERVERS:
            shutil.copy(
                ROOT / "config" / ("%s.example.json" % server),
                config_dir / ("%s.json" % server),
            )
        for server, script in SERVERS.items():
            tools = check_server(server, script, config_dir)
            print("PASS %-7s tools: %s" % (server, ", ".join(tools)))
    print("offline smoke: all servers OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
