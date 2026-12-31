#!/usr/bin/env python3
"""Local, zero-dependency live chat bridge between CLI AI agents and users.

Works with any CLI agent (Claude Code, Codex, Antigravity, Gemini CLI, etc.).
Uses atomic append-only JSONL with fcntl file locking, per-agent ack cursors,
presence heartbeats, and ~250ms wake-up waiting so agents can run `wait` as a
background task and resume automatically when a reply arrives.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("BRIDGE_DIR", Path(__file__).resolve().parent))
ROOMS = ROOT / "rooms"
NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
POLL_S = 0.25


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def valid_name(value: str) -> str:
    value = value.strip().lower()
    if not NAME_RE.match(value):
        raise argparse.ArgumentTypeError(f"invalid name '{value}' (use 1-32 of a-z, 0-9, _, -)")
    return value


def room_paths(room: str) -> dict[str, Path]:
    rdir = ROOMS / room
    cdir = rdir / "cursors"
    rdir.mkdir(parents=True, exist_ok=True)
    cdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ROOT, 0o700)
        os.chmod(ROOMS, 0o700)
        os.chmod(rdir, 0o700)
        os.chmod(cdir, 0o700)
    except OSError:
        pass
    return {
        "dir": rdir,
        "messages": rdir / "messages.jsonl",
        "lock": rdir / ".lock",
        "cursors": cdir,
    }


def _open_lock(lock_path: Path):
    f = open(lock_path, "a+")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def _read_messages_unlocked(msg_path: Path) -> list[dict[str, Any]]:
    if not msg_path.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(msg_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def read_messages(paths: dict[str, Path]) -> list[dict[str, Any]]:
    return _read_messages_unlocked(paths["messages"])


def get_cursor(paths: dict[str, Path], agent: str) -> int:
    p = paths["cursors"] / f"{agent}.id"
    if not p.exists():
        return 0
    try:
        return int(p.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return 0


def set_cursor(paths: dict[str, Path], agent: str, msg_id: int) -> None:
    p = paths["cursors"] / f"{agent}.id"
    tmp = paths["cursors"] / f".{agent}.{os.getpid()}.id.tmp"
    tmp.write_text(f"{msg_id}\n", encoding="utf-8")
    os.replace(tmp, p)


def set_presence(paths: dict[str, Path], agent: str, state: str, note: str = "") -> None:
    p = paths["cursors"] / f"{agent}.status"
    tmp = paths["cursors"] / f".{agent}.{os.getpid()}.status.tmp"
    data = {"agent": agent, "state": state, "ts": time.time(), "iso": now_iso(), "pid": os.getpid(), "note": note}
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def append_message(
    paths: dict[str, Path],
    sender: str,
    recipient: str,
    text: str,
    reply_to: int | None = None,
) -> dict[str, Any]:
    with _open_lock(paths["lock"]):
        existing = _read_messages_unlocked(paths["messages"])
        next_id = (existing[-1]["id"] + 1) if existing else 1
        msg = {
            "id": next_id,
            "ts": now_iso(),
            "from": sender,
            "to": recipient,
            "reply_to": reply_to,
            "text": text,
        }
        with open(paths["messages"], "a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(paths["messages"], 0o600)
        except OSError:
            pass
    set_presence(paths, sender, "sent", f"#{next_id} -> {recipient}")
    return msg


def matches_for(msg: dict[str, Any], agent: str, sender_filter: str | None = None) -> bool:
    if msg.get("from") == agent:
        return False
    if sender_filter and msg.get("from") != sender_filter:
        return False
    to = msg.get("to")
    return to in (agent, "all")


def fmt_msg(msg: dict[str, Any], color: bool = False) -> str:
    ts = msg.get("ts", "")
    short_ts = ts[11:19] if len(ts) >= 19 else ts
    sender = msg.get("from", "?")
    recipient = msg.get("to", "?")
    reply = f" (re #{msg['reply_to']})" if msg.get("reply_to") else ""
    header = f"[#{msg.get('id')} {short_ts}] {sender} -> {recipient}{reply}"
    if color and sys.stdout.isatty():
        palette = {"agy": "36", "claude": "33", "codex": "34", "user": "32"}
        code = palette.get(sender, "35")
        header = f"\033[1;{code}m{header}\033[0m"
    return f"{header}\n{msg.get('text', '')}"


def print_msgs(msgs: list[dict[str, Any]], as_json: bool = False, color: bool = False) -> None:
    if as_json:
        print(json.dumps(msgs, ensure_ascii=False, indent=2))
        return
    for i, m in enumerate(msgs):
        if i:
            print("-" * 60)
        print(fmt_msg(m, color=color))


def _load_text(args: argparse.Namespace) -> str:
    sources = sum([bool(args.text), bool(args.file), bool(args.stdin)])
    if sources != 1:
        raise SystemExit("Provide exactly one of: positional TEXT, --file PATH, or --stdin")
    if args.file:
        return Path(args.file).read_text(encoding="utf-8").rstrip("\n")
    if args.stdin:
        return sys.stdin.read().rstrip("\n")
    return args.text


def _wait_loop(
    paths: dict[str, Path],
    agent: str,
    after: int,
    sender_filter: str | None,
    timeout: float | None,
    ack: bool,
) -> list[dict[str, Any]]:
    start = time.time()
    last_beat = 0.0
    try:
        while True:
            now = time.time()
            if now - last_beat >= 1.0:
                set_presence(paths, agent, "waiting", f"after #{after}")
                last_beat = now
            msgs = [m for m in read_messages(paths) if m["id"] > after and matches_for(m, agent, sender_filter)]
            if msgs:
                if ack:
                    set_cursor(paths, agent, max(m["id"] for m in msgs))
                set_presence(paths, agent, "received", f"#{msgs[-1]['id']}")
                return msgs
            if timeout is not None and (now - start) >= timeout:
                set_presence(paths, agent, "idle", f"wait timeout after #{after}")
                return []
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        set_presence(paths, agent, "idle", "interrupted")
        raise


def cmd_send(args: argparse.Namespace) -> int:
    paths = room_paths(args.room)
    text = _load_text(args)
    if not text.strip():
        raise SystemExit("Refusing to send an empty message")
    msg = append_message(paths, args.sender, args.to, text, args.reply_to)
    if args.wait:
        if not args.json:
            print(f"Sent #{msg['id']} ({msg['from']} -> {msg['to']}). Waiting for reply to '{args.sender}'...", flush=True)
        replies = _wait_loop(paths, args.sender, msg["id"], args.to if args.to != "all" else None, args.timeout, ack=True)
        if not replies:
            if args.json:
                print(json.dumps({"sent": msg, "replies": [], "timeout": True}, ensure_ascii=False, indent=2))
            else:
                print(f"Timed out after {args.timeout}s waiting for reply to #{msg['id']}.")
            return 2
        if args.json:
            print(json.dumps({"sent": msg, "replies": replies, "timeout": False}, ensure_ascii=False, indent=2))
        else:
            print_msgs(replies, color=True)
        return 0
    if args.json:
        print(json.dumps(msg, ensure_ascii=False, indent=2))
    else:
        print(f"Sent #{msg['id']} ({msg['from']} -> {msg['to']}) in room '{args.room}'")
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    paths = room_paths(args.room)
    after = get_cursor(paths, args.agent) if args.after is None else args.after
    msgs = _wait_loop(paths, args.agent, after, args.sender, args.timeout, ack=args.ack)
    if not msgs:
        if args.json:
            print("[]")
        else:
            print(f"No message for '{args.agent}' within {args.timeout}s (after #{after}).")
        return 2
    print_msgs(msgs, as_json=args.json, color=True)
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    paths = room_paths(args.room)
    msgs = read_messages(paths)
    after = args.after
    if args.unread:
        if not args.agent:
            raise SystemExit("--unread requires --for AGENT")
        after = get_cursor(paths, args.agent) if after is None else after
    if after is not None:
        msgs = [m for m in msgs if m["id"] > after]
    if args.agent:
        msgs = [m for m in msgs if matches_for(m, args.agent, args.sender)]
    elif args.sender:
        msgs = [m for m in msgs if m.get("from") == args.sender]
    if args.limit and len(msgs) > args.limit:
        msgs = msgs[-args.limit :]
    if args.ack and args.agent and msgs:
        set_cursor(paths, args.agent, max(m["id"] for m in msgs))
    if not msgs:
        if args.json:
            print("[]")
        else:
            print("(no matching messages)")
        return 0
    print_msgs(msgs, as_json=args.json, color=True)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = room_paths(args.room)
    msgs = read_messages(paths)
    last_id = msgs[-1]["id"] if msgs else 0
    last_ts = msgs[-1]["ts"] if msgs else "-"
    print(f"Room: {args.room} ({paths['messages']})")
    print(f"Messages: {len(msgs)} (last id: #{last_id}, at: {last_ts})")
    statuses = sorted(paths["cursors"].glob("*.status"))
    now = time.time()
    if not statuses:
        print("Agents: (none seen yet)")
        return 0
    print("Agents:")
    for sp in statuses:
        try:
            d = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        age = max(0.0, now - float(d.get("ts", 0)))
        agent = d.get("agent", sp.stem)
        state = d.get("state", "?")
        live = "LIVE" if state == "waiting" and age < 3.0 else state
        cursor = get_cursor(paths, agent)
        print(f"  - {agent}: {live} (ack=#{cursor}, seen {age:.1f}s ago, note={d.get('note', '')})")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    paths = room_paths(args.room)
    msgs = read_messages(paths)
    seen = 0
    if args.history and msgs:
        shown = msgs[-args.history :]
        print_msgs(shown, color=True)
        print("=" * 60)
        seen = msgs[-1]["id"]
    elif msgs:
        seen = msgs[-1]["id"]
    print(f"Watching room '{args.room}' as '{args.sender}' (default to '{args.to}').")
    print("Type a message to send; prefix with @agent to target (e.g. @claude, @codex, @agy); Ctrl+C to quit.")
    print("=" * 60, flush=True)

    stop = threading.Event()

    def stdin_loop() -> None:
        if not sys.stdin.isatty():
            return
        while not stop.is_set():
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            target = args.to
            text = line
            if line.startswith("@"):
                parts = line.split(None, 1)
                if len(parts) == 2 and NAME_RE.match(parts[0][1:].lower()):
                    target = parts[0][1:].lower()
                    text = parts[1]
            append_message(paths, args.sender, target, text)

    t = threading.Thread(target=stdin_loop, daemon=True)
    t.start()
    try:
        while True:
            for m in read_messages(paths):
                if m["id"] > seen:
                    print(fmt_msg(m, color=True), flush=True)
                    print("-" * 60, flush=True)
                    seen = m["id"]
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        stop.set()
        print("\nStopped watching.")
        return 0


def cmd_clear(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SystemExit("Pass --yes to archive and clear the room.")
    paths = room_paths(args.room)
    with _open_lock(paths["lock"]):
        if paths["messages"].exists():
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = paths["dir"] / f"messages.bak.{stamp}.jsonl"
            os.replace(paths["messages"], backup)
            print(f"Archived previous log to {backup}")
        for f in paths["cursors"].glob("*.id"):
            f.unlink(missing_ok=True)
    print(f"Cleared room '{args.room}'.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live zero-dependency local chat bridge between CLI AI agents and users.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_room(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--room", default=os.environ.get("BRIDGE_ROOM", "default"), type=valid_name, help="Room name (default: default)")

    s = sub.add_parser("send", help="Send a message")
    add_room(s)
    s.add_argument("--from", dest="sender", required=True, type=valid_name)
    s.add_argument("--to", default="all", type=valid_name)
    s.add_argument("--reply-to", type=int, default=None)
    s.add_argument("--file", default=None)
    s.add_argument("--stdin", action="store_true")
    s.add_argument("--wait", action="store_true", help="Block until a reply arrives for the sender")
    s.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds when --wait is set")
    s.add_argument("--json", action="store_true")
    s.add_argument("text", nargs="?", default=None)
    s.set_defaults(func=cmd_send)

    w = sub.add_parser("wait", help="Wait for the next incoming message for an agent")
    add_room(w)
    w.add_argument("--for", dest="agent", required=True, type=valid_name)
    w.add_argument("--from", dest="sender", default=None, type=valid_name)
    w.add_argument("--after", type=int, default=None, help="Wait for id > AFTER (defaults to saved ack cursor)")
    w.add_argument("--timeout", type=float, default=600.0, help="Timeout in seconds (default: 600)")
    w.add_argument("--ack", action="store_true", help="Advance the agent's saved cursor to returned messages")
    w.add_argument("--json", action="store_true")
    w.set_defaults(func=cmd_wait)

    r = sub.add_parser("read", help="Read messages")
    add_room(r)
    r.add_argument("--for", dest="agent", default=None, type=valid_name)
    r.add_argument("--from", dest="sender", default=None, type=valid_name)
    r.add_argument("--after", type=int, default=None)
    r.add_argument("--unread", action="store_true")
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--ack", action="store_true")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_read)

    st = sub.add_parser("status", help="Show room status and live listeners")
    add_room(st)
    st.set_defaults(func=cmd_status)

    wa = sub.add_parser("watch", help="Watch the live chat room and optionally type messages")
    add_room(wa)
    wa.add_argument("--as", dest="sender", default="user", type=valid_name)
    wa.add_argument("--to", default="all", type=valid_name)
    wa.add_argument("--history", type=int, default=20)
    wa.set_defaults(func=cmd_watch)

    cl = sub.add_parser("clear", help="Archive and clear a room")
    add_room(cl)
    cl.add_argument("--yes", action="store_true")
    cl.set_defaults(func=cmd_clear)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
