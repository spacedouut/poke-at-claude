# poke-at-claude

An MCP server that lets **Poke** (the AI agent by [Interaction](https://poke.com)) communicate with a running **Claude Code** session via the [Claude Code Channels](https://code.claude.com/docs/en/channels) protocol.

Poke connects to this server as an **MCP client** over HTTP.  The server bridges the call into Claude Code as a channel event, waits for Claude's reply, and streams it back to Poke via the [`poke.mcp` callback mechanism](https://pypi.org/project/poke/).

## Architecture

```
Poke (iMessage / Telegram / SMS)
    ↕  HTTP MCP  (X-Poke-Callback-* headers)
┌──────────────────────────────────────────────────┐
│           poke-at-claude (this server)            │
│                                                   │
│  FastMCP HTTP  (port 8080)                        │
│  • send_to_claude(message, chat_id) ────────────► │
│  • approve_tool(request_id, approved) ──────────► │
│                              asyncio.Future bridge│
│  stdio MCP  (claude/channel protocol)             │
│  • reply tool  ◄─────────────────────────────    │
└──────────────────────────────────────────────────┘
    ↕  stdio
Claude Code  (v2.1.80+)
```

### How messages flow

**Poke → Claude Code**
1. Poke calls the `send_to_claude` tool on the FastMCP HTTP endpoint.
2. The server immediately returns `"Message sent to Claude, waiting for reply…"` as the tool result.
3. The server pushes a `notifications/claude/channel` notification over stdio — Claude sees a `<channel source="poke" …>` tag.
4. Claude processes it and calls `reply(chat_id, text)`.
5. The server resolves the pending `asyncio.Future` and streams Claude's reply back to Poke via the `X-Poke-Callback-Url` mechanism.

**Permission relay** (optional)
1. When Claude wants to use a tool that needs approval, Claude Code sends `notifications/claude/channel/permission_request`.
2. This server intercepts it and forwards it to Poke via `send_message()`.
3. The Poke user calls `approve_tool(request_id, True/False)` to allow or deny.

## Requirements

- Python 3.10+
- Claude Code **v2.1.80+**, logged in with a **claude.ai** account
  (Channels require claude.ai login — Console/API-key auth is not supported)
- A Poke API key from [poke.com/kitchen/api-keys](https://poke.com/kitchen/api-keys)

## Installation

```bash
git clone https://github.com/spacedouut/poke-at-claude.git
cd poke-at-claude
pip install -e .
```

## Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

| Variable | Default | Description |
|----------|---------|-------------|
| `POKE_API_KEY` | — | Poke API key (`pk_...`) |
| `POKE_MCP_PORT` | `8080` | Port for the FastMCP HTTP endpoint |
| `POKE_MCP_CHANNEL_NAME` | `poke` | MCP server name / `source` attribute on channel tags |
| `POKE_REPLY_TIMEOUT` | `300` | Seconds to wait for Claude's reply before timing out |

## Claude Code setup

Add to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "poke": {
      "type": "stdio",
      "command": "python",
      "args": ["/path/to/poke-at-claude/server.py"],
      "env": {
        "POKE_API_KEY": "pk_...",
        "POKE_MCP_PORT": "8080"
      }
    }
  }
}
```

During the research preview, start Claude Code with:

```bash
claude --dangerously-load-development-channels
```

## Running the server

```bash
python server.py
# or, after pip install -e .
poke-at-claude
```

The server starts two endpoints:

- **FastMCP HTTP** on `http://0.0.0.0:8080/mcp` — Poke connects here as MCP client
- **stdio MCP channel** — Claude Code connects here when spawning the server

## Using from Poke

### Configure Poke to call this server

Point Poke at the FastMCP endpoint as an MCP server (`http://your-host:8080/mcp`).  Poke will discover the tools automatically.

### Available tools

#### `send_to_claude(message, chat_id?)`

Send a message to Claude Code and receive its reply.

```python
from poke import Poke

client = Poke(api_key="pk_...")
# Poke calls this tool automatically when configured as an MCP server.
# Or trigger it via a Poke webhook action:
webhook = client.create_webhook(
    condition="When I ask Claude to do something",
    action="Call send_to_claude with the user's message",
)
client.send_webhook(
    webhook_url=webhook["webhookUrl"],
    webhook_token=webhook["webhookToken"],
    data={"message": "Summarise the last 10 commits", "chat_id": "my-session"},
)
```

Claude will see:

```xml
<channel source="poke" chat_id="my-session" sender="poke">
Summarise the last 10 commits
</channel>
```

#### `approve_tool(request_id, approved?)`

Approve or deny a Claude tool-use permission request.

When Claude wants to run a tool (e.g. `Bash`), Poke will send you a message like:

```
Claude wants to use Bash: run 'git log --oneline -10'
Input: {"command": "git log --oneline -10"}
Call approve_tool("abcde", True) to allow or approve_tool("abcde", False) to deny.
```

Reply by calling the tool (Poke can forward your reply automatically):

```python
# Allow
await mcp_client.call_tool("approve_tool", {"request_id": "abcde", "approved": True})

# Deny
await mcp_client.call_tool("approve_tool", {"request_id": "abcde", "approved": False})
```

## How it works under the hood

The Python MCP SDK's `ClientNotification` union only knows the standard MCP notification methods, so `notifications/claude/channel/permission_request` (sent by Claude Code) would be silently dropped.  This server intercepts those messages at the raw stream level via a proxy pump coroutine that sits between `stdio_server()` and `Server.run()`, handling channel-specific notifications before the SDK sees them.

Outbound channel notifications use `mcp.types.Notification[dict, str]`, the generic form of the `Notification` base class, which accepts any method string — allowing the server to emit the `notifications/claude/channel` and `notifications/claude/channel/permission` messages that the channels protocol requires.

## License

MIT
