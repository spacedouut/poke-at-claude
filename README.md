# poke-at-claude

An MCP server that lets **Poke** (the AI agent by [Interaction](https://poke.com)) communicate with a running **Claude Code** session via the [Claude Code Channels](https://code.claude.com/docs/en/channels) protocol.

## How it works

```
Poke (iMessage / Telegram / SMS)
    ↕  poke SDK  (send_message / send_webhook)
┌──────────────────────────────────────────────┐
│           poke-at-claude  (this server)       │
│                                               │
│  aiohttp HTTP          stdio MCP (channel)   │
│  POST /webhook ──────► notifications/         │
│  POST /permission ───►  claude/channel        │
│                 ◄─────  reply tool            │
└──────────────────────────────────────────────┘
    ↕  stdio (MCP channel protocol)
Claude Code  (v2.1.80+)
```

**Poke → Claude Code**
1. Poke fires a webhook to `POST /webhook` on this server.
2. The server pushes a `notifications/claude/channel` notification over stdio.
3. Claude sees a `<channel source="poke" chat_id="..." sender="...">` tag and responds.

**Claude Code → Poke**
1. Claude calls the `reply(chat_id, text)` MCP tool.
2. The server calls `poke_client.send_message(text)`.

**Permission relay** (optional — requires `claude/channel/permission` capability)
1. When Claude wants to use a tool that requires approval, the server forwards the request to the Poke user.
2. The user replies `"yes <id>"` or `"no <id>"` — either via `POST /permission` directly, or forwarded by Poke.

## Requirements

- Python 3.10+
- Claude Code v2.1.80+ logged in with a claude.ai account (Channels are not supported with Console/API-key auth)
- A Poke API key from [poke.com/kitchen/api-keys](https://poke.com/kitchen/api-keys)

## Installation

```bash
pip install -e .
```

Or without cloning:

```bash
pip install git+https://github.com/spacedouut/poke-at-claude.git
```

## Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

| Variable | Default | Description |
|----------|---------|-------------|
| `POKE_API_KEY` | — | Poke API key (`pk_...`) |
| `POKE_MCP_PORT` | `8080` | Port for the HTTP webhook receiver |
| `POKE_MCP_WEBHOOK_SECRET` | — | Optional shared secret (sent as `X-Poke-Secret` header) |
| `POKE_MCP_CHANNEL_NAME` | `poke` | MCP server name / `source` attribute on channel tags |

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

During the research preview, load the server with:

```bash
claude --dangerously-load-development-channels
```

## Sending messages from Poke

### Option A — fire a webhook trigger

Create a reusable Poke webhook that points at this server:

```python
from poke import Poke

client = Poke(api_key="pk_...")

# Create once; save webhookUrl and webhookToken
webhook = client.create_webhook(
    condition="When I want to message Claude Code",
    action="Forward the payload to the poke-at-claude server",
)

# Fire it whenever you want to reach Claude
client.send_webhook(
    webhook_url=webhook["webhookUrl"],
    webhook_token=webhook["webhookToken"],
    data={
        "message": "Hey Claude, can you summarise the last 10 commits?",
        "chat_id": "my-session",
        "sender":  "alice",
    },
)
```

### Option B — direct HTTP POST

```bash
curl -X POST http://localhost:8080/webhook \
  -H "Content-Type: application/json" \
  -H "X-Poke-Secret: your-secret" \
  -d '{"message": "Hello Claude!", "chat_id": "test", "sender": "alice"}'
```

Claude will see:

```xml
<channel source="poke" chat_id="test" sender="alice">
Hello Claude!
</channel>
```

## Approving / denying tool use (permission relay)

When Claude wants to run a tool that requires approval, Poke will send you a message like:

```
Claude wants to use Bash: run 'git log --oneline -10'
Input: {"command": "git log --oneline -10"}
Reply "yes abcde" or "no abcde" to /permission
```

Reply via `POST /permission`:

```bash
# Approve
curl -X POST http://localhost:8080/permission \
  -H "Content-Type: application/json" \
  -d '{"request_id": "abcde", "behavior": "allow"}'

# Deny — also accepts free-form text
curl -X POST http://localhost:8080/permission \
  -H "Content-Type: application/json" \
  -d '{"text": "no abcde"}'
```

## Health check

```bash
curl http://localhost:8080/health
# {"ok": true, "mcp_connected": true}
```

## Running manually

```bash
POKE_API_KEY=pk_... python server.py
```

Or via the installed script:

```bash
poke-at-claude
```

## License

MIT
