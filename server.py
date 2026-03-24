"""
poke-at-claude — MCP server

Bridges Poke (by Interaction) with a running Claude Code session using the
Claude Code Channels protocol (research preview, Claude Code v2.1.80+).

Architecture — Poke as MCP client
==================================

  Poke (iMessage / Telegram / SMS)
      ↕  HTTP MCP  (X-Poke-Callback-Token / X-Poke-Callback-Url)
  ┌──────────────────────────────────────────────────┐
  │             poke-at-claude (this server)          │
  │                                                   │
  │  FastMCP HTTP server                              │
  │  • send_to_claude(message, chat_id)  ─────────►  │
  │  • approve_tool(request_id, approved) ────────►  │
  │                                 asyncio bridge    │
  │  stdio MCP server (claude/channel protocol)       │
  │  • reply tool    ◄────────────────────────────   │
  └──────────────────────────────────────────────────┘
      ↕  stdio
  Claude Code  (v2.1.80+)

Message flow — Poke → Claude Code
  1. Poke calls the send_to_claude tool on the FastMCP HTTP server.
     The first yielded value ("sent, waiting…") is returned immediately
     as the MCP tool result.
  2. The server pushes a notifications/claude/channel notification over
     stdio so Claude sees a <channel> tag.
  3. Claude processes the message and calls the reply(chat_id, text) tool.
  4. The server resolves the pending asyncio.Future; the async generator
     yields Claude's reply, which is POSTed back to Poke via the
     X-Poke-Callback-Url mechanism.

Message flow — permission relay
  1. When Claude wants to use a tool that requires approval, Claude Code
     sends notifications/claude/channel/permission_request over stdio.
  2. The server intercepts it (before the MCP SDK drops it as unknown)
     and forwards it to Poke via send_message().
  3. The Poke user calls approve_tool(request_id, approved) on the
     FastMCP server; the server sends notifications/claude/channel/permission.

Configuration (environment variables / .env)
  POKE_API_KEY               — Poke API key (pk_...)
  POKE_MCP_PORT              — HTTP server port for the FastMCP endpoint (default: 8080)
  POKE_MCP_CHANNEL_NAME      — MCP server name / channel source attribute (default: poke)
  POKE_REPLY_TIMEOUT         — Seconds to wait for Claude's reply (default: 300)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any

import anyio
import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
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
from poke.mcp import PokeCallbackMiddleware, with_callbacks

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────────

POKE_API_KEY   = os.getenv("POKE_API_KEY", "")
POKE_MCP_PORT  = int(os.getenv("POKE_MCP_PORT", "8080"))
CHANNEL_NAME   = os.getenv("POKE_MCP_CHANNEL_NAME", "poke")
REPLY_TIMEOUT  = int(os.getenv("POKE_REPLY_TIMEOUT", "300"))

# ── Poke client ────────────────────────────────────────────────────────────────

poke_client: Poke | None = Poke(api_key=POKE_API_KEY) if POKE_API_KEY else None

if not poke_client:
    log.warning(
        "POKE_API_KEY is not set — permission-request messages will be "
        "logged but not delivered to Poke."
    )

# ── Shared bridge state ────────────────────────────────────────────────────────
#
# _write_stream   — the MCP write stream to Claude Code; set once the stdio
#                   server starts so that tool handlers can push notifications.
# _pending_replies — maps chat_id → asyncio.Future that is resolved when Claude
#                   calls the reply() tool, allowing send_to_claude() to yield
#                   Claude's response back to Poke via the callback mechanism.

_write_stream: Any = None
_pending_replies: dict[str, asyncio.Future[str]] = {}


# ── Notification helpers ───────────────────────────────────────────────────────

def _build_notification(method: str, params: dict[str, Any]) -> SessionMessage:
    """Wrap a custom JSON-RPC notification in a SessionMessage for the write stream."""
    notif = Notification[dict, str](method=method, params=params)
    jrpc = JSONRPCNotification(
        jsonrpc="2.0",
        **notif.model_dump(by_alias=True, mode="json", exclude_none=True),
    )
    return SessionMessage(message=JSONRPCMessage(jrpc))


async def send_channel_notification(content: str, meta: dict[str, str]) -> None:
    """Push a <channel> event into the active Claude Code session."""
    if _write_stream is None:
        raise RuntimeError("No active Claude Code session — is Claude Code running?")
    msg = _build_notification(
        "notifications/claude/channel",
        {"content": content, "meta": meta},
    )
    await _write_stream.send(msg)
    log.debug("→ channel  %s", content[:80])


async def send_permission_verdict(request_id: str, behavior: str) -> None:
    """Send allow/deny back to Claude Code for a tool-use permission request."""
    if _write_stream is None:
        log.warning("Cannot send permission verdict — no active MCP session.")
        return
    msg = _build_notification(
        "notifications/claude/channel/permission",
        {"request_id": request_id, "behavior": behavior},
    )
    await _write_stream.send(msg)
    log.info("→ permission  %s → %s", request_id, behavior)


# ── Permission-request proxy stream ───────────────────────────────────────────
#
# The Python MCP SDK's ClientNotification union only knows the standard MCP
# notification methods.  Claude Code sends notifications/claude/channel/
# permission_request back to the server, which would be silently dropped after
# a Pydantic validation error.  We intercept these at the raw stream level by
# sitting a pump coroutine between stdio_server()'s read stream and the
# Server.run() consumer.

async def _on_permission_request(params: dict[str, Any]) -> None:
    """Received a tool-use approval request from Claude Code; forward to Poke."""
    req_id  = params.get("request_id", "")
    tool    = params.get("tool_name", "unknown")
    desc    = params.get("description", "")
    preview = params.get("input_preview", "")

    log.info("← permission_request  tool=%s  id=%s", tool, req_id)

    msg = (
        f"Claude wants to use {tool}: {desc}\n"
        f"Input: {preview}\n"
        f'Call approve_tool("{req_id}", True) to allow or approve_tool("{req_id}", False) to deny.'
    )
    if poke_client:
        poke_client.send_message(msg)
    else:
        log.info("(no Poke client) permission request: %s", msg)


def _make_proxy_stream(raw_read_stream: Any) -> tuple[Any, Any]:
    """
    Return (filtered_stream, pump_coro).

    pump_coro reads raw_read_stream; permission_request notifications are
    handled inline (consumed); everything else is forwarded to
    filtered_stream for Server.run() to process.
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
                        await _on_permission_request(params)
                        continue  # consumed — do not forward to MCP session
                await writer.send(msg)

    return filtered, pump()


# ── FastMCP server (Poke as MCP client → Claude Code) ────────────────────────

fastmcp = FastMCP(
    CHANNEL_NAME,
    instructions=(
        "This server bridges Poke (the AI agent by Interaction) with a "
        "Claude Code session.  Use send_to_claude to ask Claude something "
        "and receive its reply.  Use approve_tool to handle any tool-use "
        "permission requests Claude raises."
    ),
)


@fastmcp.tool()
@with_callbacks
async def send_to_claude(message: str, chat_id: str = "poke"):  # type: ignore[return]
    """
    Send a message to Claude Code and stream the reply back.

    The first response is an immediate acknowledgement.  Claude's reply
    is delivered asynchronously via the Poke callback mechanism.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()
    _pending_replies[chat_id] = future

    yield "Message sent to Claude Code — waiting for reply…"

    await send_channel_notification(message, {"chat_id": chat_id, "sender": "poke"})

    try:
        reply = await asyncio.wait_for(asyncio.shield(future), timeout=float(REPLY_TIMEOUT))
        yield reply
    except asyncio.TimeoutError:
        yield f"No reply from Claude after {REPLY_TIMEOUT}s."
    finally:
        _pending_replies.pop(chat_id, None)


@fastmcp.tool()
async def approve_tool(request_id: str, approved: bool = True) -> str:
    """
    Approve or deny a Claude tool-use permission request.

    Call this after receiving a forwarded permission request from Poke.
    request_id is the five-letter ID included in the forwarded message.
    """
    behavior = "allow" if approved else "deny"
    await send_permission_verdict(request_id, behavior)
    return f"Permission for request '{request_id}' set to '{behavior}'."


# ── stdio MCP server (Claude Code channel) ────────────────────────────────────

stdio_mcp = Server(
    name=CHANNEL_NAME,
    instructions=(
        "You are connected to Poke, the AI agent by Interaction "
        "(https://poke.com).  Messages from the Poke user arrive as "
        "<channel> tags.  Read each message and respond using the reply "
        "tool, passing back the chat_id from the incoming tag so your "
        "reply reaches the right conversation."
    ),
)


@stdio_mcp.list_tools()
async def _list_tools() -> list[Tool]:
    return [
        Tool(
            name="reply",
            description=(
                "Send a reply to the Poke user.  Call this after receiving "
                "a <channel> message to respond to the user."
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
                        "description": "The message text to send back.",
                    },
                },
                "required": ["chat_id", "text"],
            },
        )
    ]


@stdio_mcp.call_tool()
async def _call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "reply":
        chat_id = arguments.get("chat_id", "poke")
        text    = arguments.get("text", "")
        log.info("← reply  chat_id=%s  text=%s", chat_id, text[:80])

        future = _pending_replies.get(chat_id)
        if future and not future.done():
            future.set_result(text)
        elif text and poke_client:
            # Fallback: no pending future (e.g. unsolicited message), deliver directly
            poke_client.send_message(text)

        return [TextContent(type="text", text="Reply delivered.")]

    raise ValueError(f"Unknown tool: {name!r}")


# ── Runners ────────────────────────────────────────────────────────────────────

async def _run_fastmcp() -> None:
    """Start the FastMCP HTTP server that Poke connects to as an MCP client."""
    app = PokeCallbackMiddleware(fastmcp.http_app())

    async with fastmcp._lifespan_manager():
        config = uvicorn.Config(
            app,
            host="0.0.0.0",
            port=POKE_MCP_PORT,
            lifespan="on",
            timeout_graceful_shutdown=0,
            log_level="warning",   # uvicorn's own logs; our logs go to stderr
        )
        server = uvicorn.Server(config)
        log.info(
            "FastMCP HTTP server on :%d  (Poke MCP endpoint: http://0.0.0.0:%d/mcp)",
            POKE_MCP_PORT,
            POKE_MCP_PORT,
        )
        await server.serve()


async def _run_stdio_channel() -> None:
    """Start the stdio MCP channel server that Claude Code spawns."""
    global _write_stream

    init_opts = stdio_mcp.create_initialization_options(
        experimental_capabilities={
            "claude/channel":            {},
            "claude/channel/permission": {},
        }
    )

    async with stdio_server() as (read_stream, write_stream):
        _write_stream = write_stream
        log.info("stdio MCP channel server started — waiting for Claude Code.")

        filtered_stream, pump_coro = _make_proxy_stream(read_stream)

        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: pump_coro)
            tg.start_soon(stdio_mcp.run, filtered_stream, write_stream, init_opts, False)


# ── Entry point ────────────────────────────────────────────────────────────────

async def _run() -> None:
    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_fastmcp)
        tg.start_soon(_run_stdio_channel)


def main_cli() -> None:
    """Entry point for the ``poke-at-claude`` console script."""
    asyncio.run(_run())


if __name__ == "__main__":
    main_cli()
