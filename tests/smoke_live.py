#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Live smoke test: one real search request per MCP server.

This test needs network access to the three official public sites.
It is opt-in:

    CHINASTD_LIVE=1 python tests/smoke_live.py

Without ``CHINASTD_LIVE=1`` the script exits 0 after printing a SKIP line.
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
    "openstd": ("openstd_server.py", "openstd_search", {"keyword": "GB 16809", "page_size": 2}),
    "cfsa": ("cfsa_server.py", "cfsa_search", {"keyword": "GB 2760", "limit": 2}),
    "ccsn": ("ccsn_server.py", "ccsn_search", {"keyword": "GB50003", "page_size": 2}),
    "mee": ("mee_server.py", "mee_search", {"keyword": "HJ 1494", "page_size": 2}),
}


def _frames(messages):
    return "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)


def live_check(server: str, script: str, tool: str, arguments: dict, config_dir: Path) -> dict:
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
                "clientInfo": {"name": "live-smoke", "version": "0"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    ]
    proc = subprocess.run(
        [sys.executable, str(ROOT / "servers" / script)],
        input=_frames(messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=180,
    )
    if proc.returncode != 0:
        raise AssertionError("%s exited with %s\nstderr:\n%s" % (server, proc.returncode, proc.stderr))
    responses = {json.loads(line)["id"]: json.loads(line) for line in proc.stdout.splitlines() if line.strip()}
    result = responses[2]["result"]
    if result.get("isError"):
        raise AssertionError("%s returned isError: %s" % (server, result))
    payload = json.loads(result["content"][0]["text"])
    if not payload.get("ok"):
        raise AssertionError("%s payload not ok: %r" % (server, payload))
    return payload


def main() -> int:
    if os.environ.get("CHINASTD_LIVE") != "1":
        print("SKIP live smoke: set CHINASTD_LIVE=1 to hit the official sites")
        return 0
    with tempfile.TemporaryDirectory(prefix="china-std-mcp-live-") as tmp:
        config_dir = Path(tmp)
        for server in SERVERS:
            shutil.copy(
                ROOT / "config" / ("%s.example.json" % server),
                config_dir / ("%s.json" % server),
            )
        for server, (script, tool, arguments) in SERVERS.items():
            payload = live_check(server, script, tool, arguments, config_dir)
            count = payload.get("total")
            if count is None:
                count = len(payload.get("items") or payload.get("matches") or [])
            print("PASS %-7s %s -> %s result(s)" % (server, tool, count))
    print("live smoke: all servers OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
