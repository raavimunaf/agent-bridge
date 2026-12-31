import argparse
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestAgentBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.bridge_dir = Path(self.tmp.name)
        self.env = {**os.environ, "BRIDGE_DIR": str(self.bridge_dir)}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "bridge.py"), *args],
            env=self.env,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_send_read_unread_ack_and_reply(self) -> None:
        r1 = self.run_cli("send", "--from", "claude", "--to", "agy", "--json", "hello agy")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        m1 = json.loads(r1.stdout)
        self.assertEqual(m1["id"], 1)
        self.assertEqual(m1["from"], "claude")
        self.assertEqual(m1["to"], "agy")

        r2 = self.run_cli("send", "--from", "agy", "--to", "all", "--reply-to", "1", "--json", "hi all")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        m2 = json.loads(r2.stdout)
        self.assertEqual(m2["id"], 2)
        self.assertEqual(m2["reply_to"], 1)

        # Codex sees broadcast #2 but not claude->agy #1
        rc = self.run_cli("read", "--for", "codex", "--unread", "--ack", "--json")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        msgs = json.loads(rc.stdout)
        self.assertEqual([m["id"] for m in msgs], [2])

        # Second unread read is empty after --ack
        rc2 = self.run_cli("read", "--for", "codex", "--unread", "--json")
        self.assertEqual(json.loads(rc2.stdout), [])

    def test_stdin_and_file_send(self) -> None:
        rs = self.run_cli("send", "--from", "user", "--to", "claude", "--stdin", "--json", input_text="line1\nline2\n")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertEqual(json.loads(rs.stdout)["text"], "line1\nline2")

        p = self.bridge_dir / "note.txt"
        p.write_text("from file\n", encoding="utf-8")
        rf = self.run_cli("send", "--from", "user", "--to", "codex", "--file", str(p), "--json")
        self.assertEqual(rf.returncode, 0, rf.stderr)
        self.assertEqual(json.loads(rf.stdout)["text"], "from file")

    def test_wait_wakeup_and_timeout(self) -> None:
        # Timeout returns exit code 2
        rt = self.run_cli("wait", "--for", "agy", "--timeout", "0.35", "--json")
        self.assertEqual(rt.returncode, 2)
        self.assertEqual(json.loads(rt.stdout), [])

        # Wake-up arrives quickly when another thread sends
        result: dict[str, subprocess.CompletedProcess[str]] = {}

        def waiter() -> None:
            result["proc"] = self.run_cli("wait", "--for", "agy", "--ack", "--timeout", "5.0", "--json")

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.35)
        self.run_cli("send", "--from", "codex", "--to", "agy", "wake up")
        t.join(timeout=5.0)
        proc = result["proc"]
        self.assertEqual(proc.returncode, 0, proc.stderr)
        msgs = json.loads(proc.stdout)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "wake up")

    def test_room_isolation_and_clear(self) -> None:
        self.run_cli("send", "--room", "alpha", "--from", "claude", "--to", "all", "alpha msg")
        self.run_cli("send", "--room", "beta", "--from", "claude", "--to", "all", "beta msg")
        ra = json.loads(self.run_cli("read", "--room", "alpha", "--json").stdout)
        rb = json.loads(self.run_cli("read", "--room", "beta", "--json").stdout)
        self.assertEqual([m["text"] for m in ra], ["alpha msg"])
        self.assertEqual([m["text"] for m in rb], ["beta msg"])

        # Clear without --yes fails
        bad = self.run_cli("clear", "--room", "alpha")
        self.assertNotEqual(bad.returncode, 0)
        good = self.run_cli("clear", "--room", "alpha", "--yes")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(json.loads(self.run_cli("read", "--room", "alpha", "--json").stdout), [])
        backups = list((self.bridge_dir / "rooms" / "alpha").glob("messages.bak.*.jsonl"))
        self.assertEqual(len(backups), 1)

    def test_concurrent_locked_appends(self) -> None:
        n_threads = 6
        per_thread = 10
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for k in range(per_thread):
                    r = self.run_cli("send", "--from", f"a{tid}", "--to", "all", f"msg-{tid}-{k}")
                    if r.returncode != 0:
                        raise RuntimeError(r.stderr)
            except Exception as ex:
                errors.append(ex)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(errors, [])
        msgs = json.loads(self.run_cli("read", "--limit", "100", "--json").stdout)
        self.assertEqual(len(msgs), n_threads * per_thread)
        self.assertEqual([m["id"] for m in msgs], list(range(1, n_threads * per_thread + 1)))

    def test_invalid_name_rejected(self) -> None:
        sys.path.insert(0, str(ROOT))
        try:
            bridge = importlib.import_module("bridge")
            for bad in ("../evil", "a/b", "has space", ""):
                with self.assertRaises(argparse.ArgumentTypeError):
                    bridge.valid_name(bad)
        finally:
            sys.path.remove(str(ROOT))

    def test_status_and_shell_wrapper(self) -> None:
        self.run_cli("send", "--from", "claude", "--to", "all", "ping")
        st = self.run_cli("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("Messages: 1", st.stdout)
        self.assertIn("claude", st.stdout)

        sh = subprocess.run(
            [str(ROOT / "send.sh"), "--from", "user", "--to", "claude", "via wrapper"],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(sh.returncode, 0, sh.stderr)
        self.assertIn("Sent #2", sh.stdout)


if __name__ == "__main__":
    unittest.main()
