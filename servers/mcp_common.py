#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared stdio MCP runtime for all China Standards MCP servers.

Design goals
------------
* One JSON-RPC 2.0 / MCP stdio implementation, reused by every server.
* One response envelope: every tool result is a JSON object with ``ok``
  (``server`` and ``tool`` are injected automatically), and every business
  failure is ``isError=true`` with ``{"ok": false, "error": "<message>"}``.
* No third-party dependencies: standard library only.

Each server module keeps only site-specific logic (search / detail / download)
and calls :func:`run_stdio_server`.
"""

from __future__ import annotations

import json
import os
import sys
import traceback

SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION_FALLBACK = "2025-06-18"


def log(server: str, message: str) -> None:
    """Log to stderr only; stdout is reserved for JSON-RPC frames."""
    print("[%s] %s" % (server, message), file=sys.stderr, flush=True)


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def tool_result(payload: dict, is_error: bool = False) -> dict:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "isError": bool(is_error),
    }


def _success_payload(server: str, tool: str, payload) -> dict:
    if not isinstance(payload, dict):
        payload = {"ok": True, "data": payload}
    payload.setdefault("ok", True)
    payload.setdefault("server", server)
    payload.setdefault("tool", tool)
    return payload


def _failure_payload(server: str, tool: str, exc: BaseException) -> dict:
    return {
        "ok": False,
        "server": server,
        "tool": tool,
        "error": "%s" % (exc,),
    }


def _send_result(msg_id, result) -> None:
    send({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _send_error(msg_id, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def _handle_message(server: str, tools: list, handlers: dict, message: dict) -> None:
    method = message.get("method")
    msg_id = message.get("id")
    if msg_id is None:  # notification: never reply
        return
    try:
        if method == "initialize":
            params = message.get("params") or {}
            _send_result(
                msg_id,
                {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION_FALLBACK,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": server, "version": SERVER_VERSION},
                },
            )
        elif method == "tools/list":
            _send_result(msg_id, {"tools": tools})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            handler = handlers.get(name)
            if handler is None:
                _send_result(
                    msg_id,
                    tool_result(
                        _failure_payload(server, name or "", ValueError("未知工具：%s" % name)),
                        is_error=True,
                    ),
                )
                return
            try:
                payload = handler(arguments)
            except Exception as exc:  # business errors are values, not crashes
                if os.environ.get("CHINASTD_DEBUG"):
                    log(server, traceback.format_exc())
                _send_result(
                    msg_id,
                    tool_result(_failure_payload(server, name, exc), is_error=True),
                )
                return
            _send_result(msg_id, tool_result(_success_payload(server, name, payload)))
        elif method == "ping":
            _send_result(msg_id, {})
        else:
            _send_error(msg_id, -32601, "method not found: %s" % method)
    except Exception as exc:
        log(server, "消息处理异常: %r" % (exc,))
        try:
            _send_error(msg_id, -32603, "internal error: %s" % exc)
        except Exception:
            pass


def run_stdio_server(server: str, tools: list, handlers: dict) -> None:
    """Run a line-based JSON-RPC 2.0 (MCP) stdio server until stdin closes."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", newline="\n")
    except Exception:
        pass

    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith(b"content-length:"):  # tolerate LSP-style frames
            continue
        try:
            message = json.loads(line.decode("utf-8-sig", "replace"))
        except Exception as exc:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error: %s" % exc},
                }
            )
            continue
        if isinstance(message, dict):
            _handle_message(server, tools, handlers, message)


def env_workspace(default_root):
    """Workspace used to resolve relative config/output paths (shim-friendly)."""
    return os.environ.get("CHINASTD_WORKSPACE") or str(default_root)


def env_config_dir(default_dir):
    """Directory that stores ``<server>.json``; override with CHINASTD_CONFIG_DIR."""
    return os.environ.get("CHINASTD_CONFIG_DIR") or str(default_dir)
