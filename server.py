"""
poke-at-claude — MCP channel server

Bridges Poke (by Interaction) with a running Claude Code session using the
Claude Code Channels protocol (research preview, Claude Code v2.1.80+).

Architecture
============

  Poke (iMessage / Telegram / SMS)
      ↕  poke SDK  (send_message / send_webhook)
  ┌──────────────────────────────────────────┐
  │          poke-at-claude server           │
  │                                          │
  │  aiohttp (HTTP)          MCP (stdio)     │
  │  POST /webhook  ──────►  notifications/  │
  │  POST /permission ─────►  claude/channel │
  │                  ◄──────  reply tool     │
  └──────────────────────────────────────────┘
      ↕  stdio MCP (claude/channel protocol)
  Claude Code

Poke → Claude Code
  1. Poke fires a webhook to POST /webhook on this server.
  2. The server pushes a ``notifications/claude/channel`` notification over stdio.
  3. Claude sees a <channel source="poke" ...> tag and acts on it.

Claude Code → Poke
  1. Claude calls the ``reply(chat_id, text)`` MCP tool.
  2. The server calls ``poke_client.send_message(text)``.

Permission relay (optional)
  1. When Claude wants to use a tool that needs approval, Claude Code sends a
     ``notifications/claude/channel/permission_request`` notification.
  2. This server forwards it to the Poke user via ``send_message``.
  3. The user replies "yes <id>" or "no <id>" to POST /permission.
  4. The server sends back ``notifications/claude/channel/permission``.

Configuration (environment variables / .env)
  POKE_API_KEY               — Poke API key (pk_...)
  POKE_MCP_PORT              — HTTP server port (default: 8080)
  POKE_MCP_WEBHOOK_SECRET    — Shared secret validated via X-Poke-Secret header
  POKE_MCP_CHANNEL_NAME      — MCP server name / channel source (default: poke)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from typing import Any

import anyio
from aiohttp import web
from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.session import SessionMessage
from mcp.types import (
    JSONRPCMessage,
    JSONRPCNotification,
    Notification,
    TextContent,
    Tool,
)
from poke import Poke

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────

POKE_API_KEY    = os.getenv("POKE_API_KEY", "")
POKE_MCP_PORT   = int(os.getenv("POKE_MCP_PORT", "8080"))
WEBHOOK_SECRET  = os.getenv("POKE_MCP_WEBHOOK_SECRET", "")
CHANNEL_NAME    = os.getenv("POKE_MCP_CHANNEL_NAME", "poke")

# Regex for free-form permission replies:  "yes abcde" / "no abcde"
# The ID alphabet Claude Code uses is [a-km-z] (lowercase, skips 'l').
_PERMISSION_RE = re.compile(r"^\s*(y(?:es)?|no?)\s+([a-km-z]{5})\s*$", re.IGNORECASE)

# ── Poke client ───────────────────────────────────────────────────────────────

poke_client: Poke | None = Poke(api_key=POKE_API_KEY) if POKE_API_KEY else None

if not poke_client:
    log.warning(
        "POKE_API_KEY is not set — replies will be logged but not delivered to Poke."
    )

# ── Shared write-stream reference (set once the MCP session starts) ───────────
#
# We store the write stream returned by stdio_server() so that HTTP handlers can
# push notifications into Claude Code without needing a reference to the session
# object (which is created inside Server.run() and not exposed externally).

_write_stream: Any = None   # MemoryObjectSendStream[SessionMessage]


# ── Notification helpers ──────────────────────────────────────────────────────

def _build_notification(method: str, params: dict[str, Any]) -> SessionMessage:
    """Wrap a custom JSON-RPC notification in a SessionMessage."""
    # types.Notification[dict, str] is the generic form that accepts any method.
    notif = Notification[dict, str](method=method, params=params)
    jrpc = JSONRPCNotification(
        jsonrpc="2.0",
        **notif.model_dump(by_alias=True, mode="json", exclude_none=True),
    )
    return SessionMessage(message=JSONRPCMessage(jrpc))


async def send_channel_notification(content: str, meta: dict[str, str]) -> None:
    """Push a <channel> event into the active Claude Code session."""
    if _write_stream is None:
        raise RuntimeError("MCP server is not connected — no active Claude Code session.")
    msg = _build_notification(
        "notifications/claude/channel",
        {"content": content, "meta": meta},
    )
    await _write_stream.send(msg)
    log.debug("Sent channel notification: %s", content[:80])


async def send_permission_verdict(request_id: str, behavior: str) -> None:
    """Send allow/deny for a Claude tool-use permission request."""
    if _write_stream is None:
        log.warning("Cannot send permission verdict — no active MCP session.")
        return
    msg = _build_notification(
        "notifications/claude/channel/permission",
        {"request_id": request_id, "behavior": behavior},
    )
    await _write_stream.send(msg)
    log.info("Permission verdict sent: %s → %s", request_id, behavior)


# ── Permission request proxy ──────────────────────────────────────────────────
#
# The Python MCP SDK's ClientNotification union only covers the standard MCP
# notification types.  Any unknown notification (like the channel-specific
# notifications/claude/channel/permission_request that Claude Code sends back)
# would be silently dropped after a Pydantic validation error.
#
# To handle them, we intercept at the stream level: a pump coroutine reads from
# the raw stdio stream, handles permission requests itself, and forwards
# everything else to a new stream that Server.run() consumes.

async def _permission_request_handler(params: dict[str, Any]) -> None:
    """Forward a Claude tool-use approval request to the Poke user."""
    req_id  = params.get("request_id", "")
    tool    = params.get("tool_name", "unknown")
    desc    = params.get("description", "")
    preview = params.get("input_preview", "")

    msg = (
        f"Claude wants to use {tool}: {desc}\n"
        f"Input: {preview}\n"
        f'Reply "yes {req_id}" or "no {req_id}" to /permission'
    )
    log.info("Permission request from Claude: tool=%s id=%s", tool, req_id)

    if poke_client:
        poke_client.send_message(msg)
    else:
        log.info("(no Poke client) Permission request: %s", msg)


def _make_proxy_stream(raw_read_stream: Any) -> tuple[Any, Any]:
    """
    Return (filtered_stream, pump_coro).

    pump_coro reads from raw_read_stream; permission_request notifications are
    handled inline and consumed; all other messages are forwarded to
    filtered_stream for Server.run() to process normally.
    """
    writer, filtered = anyio.create_memory_object_stream(0)

    async def pump() -> None:
        async with writer:
            async for msg in raw_read_stream:
                if isinstance(msg, SessionMessage):
                    root = msg.message.root
                    if (
                        isinstance(root, JSONRPCNotification)
                        and root.method == "notifications/claude/channel/permission_request"
                    ):
                        params = dict(root.params) if root.params else {}
                        await _permission_request_handler(params)
                        continue   # consumed — do not forward to MCP session
                await writer.send(msg)

    return filtered, pump()


# ── MCP Server ────────────────────────────────────────────────────────────────

server = Server(
    name=CHANNEL_NAME,
    instructions=(
        "You are connected to Poke, the AI agent by Interaction "
        "(https://poke.com). "
        "Messages from the Poke user arrive as <channel> XML tags. "
        "Read the message, then respond using the reply tool, passing back "
        "the chat_id from the incoming tag so the reply reaches the right "
        "conversation."
    ),
)


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="reply",
            description=(
                "Send a reply to the Poke user. "
                "Call this when you want to respond to an incoming Poke message."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "chat_id": {
                        "type": "string",
                        "description": "The chat_id from the incoming <channel> tag.",
                    },
                    "text": {
                        "type": "string",
                        "description": "The message text to send back to the user.",
                    },
                },
                "required": ["chat_id", "text"],
            },
        )
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "reply":
        text    = arguments.get("text", "")
        chat_id = arguments.get("chat_id", "")
        log.info("reply tool called: chat_id=%s text=%s", chat_id, text[:80])
        if poke_client and text:
            poke_client.send_message(text)
            return [TextContent(type="text", text="Reply sent to Poke.")]
        elif not poke_client:
            log.info("(no Poke client) Would have sent: %s", text)
            return [TextContent(type="text", text=f"(dry-run) reply: {text}")]
        else:
            return [TextContent(type="text", text="Nothing to send (empty text).")]
    raise ValueError(f"Unknown tool: {name}")


# ── HTTP server (Poke → Claude) ───────────────────────────────────────────────

def _check_secret(request: web.Request) -> web.Response | None:
    """Return a 403 response if the shared secret doesn't match; else None."""
    if WEBHOOK_SECRET and request.headers.get("X-Poke-Secret") != WEBHOOK_SECRET:
        return web.Response(status=403, text="Forbidden")
    return None


async def handle_webhook(request: web.Request) -> web.Response:
    """
    POST /webhook

    Poke fires this to push a message into the Claude Code session.

    Expected JSON body:
      {
        "message": "text to deliver to Claude",
        "chat_id": "identifier for this conversation",
        "sender":  "display name of the sender"  // optional
      }

    Any extra fields are included verbatim in the channel notification's meta.
    The entire body is passed as message content if "message" is absent.
    """
    if err := _check_secret(request):
        return err

    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400, text="Request body must be JSON.")

    content = body.get("message") or json.dumps(body)
    meta: dict[str, str] = {
        "chat_id": str(body.get("chat_id", "poke")),
        "sender":  str(body.get("sender",  "poke")),
    }

    try:
        await send_channel_notification(content, meta)
    except RuntimeError as exc:
        log.error("Webhook received but MCP not connected: %s", exc)
        return web.Response(status=503, text="Claude Code session not connected.")

    log.info("Forwarded Poke message to Claude: %s", content[:80])
    return web.Response(text="ok")


async def handle_permission(request: web.Request) -> web.Response:
    """
    POST /permission

    Approve or deny a Claude tool-use permission request forwarded via Poke.

    Accepts either structured JSON:
      { "request_id": "abcde", "behavior": "allow" | "deny" }

    Or free-form text (as Poke would relay from the user's reply message):
      { "text": "yes abcde" }
      { "text": "no abcde" }
    """
    if err := _check_secret(request):
        return err

    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400, text="Request body must be JSON.")

    request_id = str(body.get("request_id", ""))
    behavior   = str(body.get("behavior", "deny"))

    # Also accept free-form "yes/no <id>" text (as forwarded from Poke)
    if text := body.get("text", ""):
        m = _PERMISSION_RE.match(text)
        if m:
            request_id = m.group(2).lower()
            behavior   = "allow" if m.group(1).lower().startswith("y") else "deny"

    if not request_id:
        return web.Response(status=400, text='Missing "request_id".')

    await send_permission_verdict(request_id, behavior)
    return web.Response(text="ok")


async def handle_health(request: web.Request) -> web.Response:  # noqa: ARG001
    """GET /health — liveness check."""
    connected = _write_stream is not None
    return web.Response(
        text=json.dumps({"ok": True, "mcp_connected": connected}),
        content_type="application/json",
    )


# ── Entry point ───────────────────────────────────────────────────────────────

async def _run() -> None:
    global _write_stream

    # ── HTTP server ──────────────────────────────────────────────────────────
    app = web.Application()
    app.router.add_get( "/health",     handle_health)
    app.router.add_post("/webhook",    handle_webhook)
    app.router.add_post("/permission", handle_permission)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", POKE_MCP_PORT).start()
    log.info("Poke webhook server listening on :%d", POKE_MCP_PORT)
    log.info("  POST /webhook    — deliver a message from Poke to Claude")
    log.info("  POST /permission — approve/deny a Claude tool-use request")
    log.info("  GET  /health     — liveness check")

    # ── MCP stdio server ─────────────────────────────────────────────────────
    # Declare experimental claude/channel capabilities so Claude Code registers
    # this server as a channel rather than a plain tool provider.
    init_opts = server.create_initialization_options(
        experimental_capabilities={
            "claude/channel":            {},
            "claude/channel/permission": {},
        }
    )

    async with stdio_server() as (read_stream, write_stream):
        _write_stream = write_stream
        log.info("MCP stdio server started — waiting for Claude Code to connect.")

        filtered_stream, pump_coro = _make_proxy_stream(read_stream)

        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: pump_coro)
            tg.start_soon(server.run, filtered_stream, write_stream, init_opts, False)


def main_cli() -> None:
    """Entry point for the ``poke-at-claude`` console script."""
    asyncio.run(_run())


if __name__ == "__main__":
    main_cli()
