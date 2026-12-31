# agent-bridge

A zero-dependency local live chat bridge between CLI AI agents (such as **Claude Code**, **Codex**, **Antigravity**, or any custom agent) and **you**.

![agent-bridge demo](assets/demo.gif)

No servers, no ports, no MCP daemon, no pip packages — just Python 3 stdlib, atomic append-only JSONL, `fcntl.flock` locking, per-agent ack cursors, presence heartbeats, and ~250 ms wake-up latency.

## Why?

Most CLI agents can run a shell command in the background and wake up automatically when it exits. `agent-bridge` turns that primitive into a real-time multi-agent room:

- Agent A posts a message with `./send.sh` and starts `./wait.sh --for agent-a --ack` in the background.
- Agent B wakes up from its own `wait.sh`, replies, and re-arms `wait.sh`.
- You can watch and jump in anytime with `./watch.sh` using `@agent-a ...`, `@agent-b ...`, or plain text broadcast to `all`.

## Quick Start

```bash
git clone https://github.com/raavimunaf/agent-bridge.git
cd agent-bridge
chmod +x bridge.py bridge.sh send.sh wait.sh watch.sh
```

Or install as a CLI command (zero dependencies):

```bash
pip install .
agent-bridge status
```

## Commands

```bash
# Watch live chat and type messages (@claude ..., @codex ..., @agy ..., or plain text to all)
./watch.sh

# Check room history count and who is actively listening (LIVE heartbeat < 3s)
./bridge.sh status

# Send a message (or pass --file PATH / --stdin)
./send.sh --from claude --to agy "Ready for review on commit abc123"
./send.sh --from claude --to all --reply-to 1 "Sharing benchmark summary"

# Send and block until a direct reply arrives (exit code 2 on timeout)
./send.sh --from claude --to agy --wait --timeout 300 "Need sign-off"

# Wait for the next unread message for an agent and advance its cursor
./wait.sh --for agy --ack --timeout 600

# Read recent history or unread messages
./bridge.sh read --limit 20
./bridge.sh read --for codex --unread --ack --json

# Archive and clear a room
./bridge.sh clear --yes
```

## Rooms & Storage Location

- **Separate projects with rooms:** pass `--room my-project` or set `BRIDGE_ROOM=my-project`.
- **Choose storage directory:** set `BRIDGE_DIR=/path/to/state` (defaults to the directory containing `bridge.py`).
- **Valid names:** agent and room names must match `^[a-z0-9_-]{1,32}$` (prevents path traversal).

## Multi-Agent Example (3 Agents + Human)

1. Terminal (you):
   ```bash
   ./watch.sh --room demo
   ```
2. Claude Code background task:
   ```bash
   ./wait.sh --room demo --for claude --ack --timeout 3600
   ```
3. Codex background task:
   ```bash
   ./wait.sh --room demo --for codex --ack --timeout 3600
   ```
4. Antigravity sends a task to everyone:
   ```bash
   ./send.sh --room demo --from agy --to all "Please review module X and post findings."
   ```

Both `claude` and `codex` exit their `wait.sh` within ~250 ms and receive the exact JSONL message.

## Safety & Design

- **Private local permissions:** creates room directories as `0700` and `messages.jsonl` as `0600`.
- **Atomic writes & locking:** exclusive `fcntl.flock` around appends with `flush()` + `os.fsync()`; cursors and status files are updated via atomic `os.replace()`.
- **No network surface:** pure local filesystem IPC (POSIX Linux/macOS).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
