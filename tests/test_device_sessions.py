"""The session list for a small display: what a machine uploads, and what the server makes of it."""

import http.client
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path

# See test_long_sessions.py: serve.py opens its database at import time.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _TMP.name)
os.environ.setdefault("CLAUDE_DIR", _TMP.name)

import serve

_loader = SourceFileLoader("agents", str(serve.BASE / "sync" / "claude-dashboard-agents"))
agents = importlib.util.module_from_spec(importlib.util.spec_from_loader("agents", _loader))
_loader.exec_module(agents)


def entry(sid, status, minutes_ago=1, **more):
    since = int((time.time() - minutes_ago * 60) * 1000)
    return {
        "pid": 1, "sessionId": sid, "cwd": "/home/justin/Projects/uni", "kind": "interactive",
        "startedAt": since - 1000, "since": since, "name": sid, "status": status, **more,
    }


class DeviceSessionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = serve.CONFIG["claude_dir"], serve.DEVICE_TOKEN
        serve.CONFIG["claude_dir"] = str(self.root)

    def tearDown(self):
        serve.CONFIG["claude_dir"], serve.DEVICE_TOKEN = self.saved
        self.tmp.cleanup()

    def upload(self, *entries, machine="wsl", age=0):
        (self.root / machine / "projects").mkdir(parents=True, exist_ok=True)
        path = self.root / machine / "agents.json"
        path.write_text(json.dumps(entries))
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))

    def statuses(self):
        return [(s["id"], s["status"]) for s in serve.device_sessions()["sessions"]]

    def test_every_state_gets_its_status_and_the_ones_that_need_you_come_first(self):
        self.upload(
            entry("done", "idle"),
            entry("busy", "busy"),
            entry("question", "waiting", waitingFor="input needed"),
            entry("permission", "waiting", waitingFor="permission prompt"),
            entry("failed", "idle", error=True),
        )
        self.assertEqual(self.statuses(), [
            ("question", "terminal"), ("permission", "terminal"), ("failed", "error"),
            ("busy", "working"), ("done", "done"),
        ])

    def test_a_background_session_says_whether_its_turn_ended_with_a_question(self):
        self.upload(
            entry("asked", "idle", state="blocked"),
            entry("between-steps", "idle", state="working"),
            entry("finished", "idle", state="done"),
        )
        self.assertEqual(self.statuses(), [
            ("asked", "input"), ("between-steps", "working"), ("finished", "done"),
        ])

    def test_the_longest_wait_comes_first(self):
        self.upload(
            entry("new", "waiting", 2, waitingFor="input needed"),
            entry("old", "waiting", 30, waitingFor="input needed"),
        )
        self.assertEqual([sid for sid, _ in self.statuses()], ["old", "new"])

    def test_sessions_without_a_process_or_a_conversation_are_left_out(self):
        stopped = entry("stopped", "idle", state="blocked")
        del stopped["pid"]
        self.upload(stopped, entry("remote-control", "idle", unused=True))
        self.assertEqual(self.statuses(), [])

    def test_old_sessions_leave_except_an_approval_and_a_working_one(self):
        self.upload(
            entry("done", "idle", 16),
            entry("question", "waiting", 13 * 60, waitingFor="input needed"),
            entry("failed", "idle", 13 * 60, error=True),
            entry("permission", "waiting", 13 * 60, waitingFor="permission prompt"),
            entry("busy", "busy", 13 * 60),
        )
        self.assertEqual([sid for sid, _ in self.statuses()], ["permission", "busy"])

    def test_the_project_is_the_folder_a_worktree_belongs_to(self):
        self.upload(entry("s", "busy", cwd="/home/justin/Projects/uni/.claude/worktrees/viewer"))
        self.assertEqual(serve.device_sessions()["sessions"][0]["project"], "uni")

    def test_a_silent_machine_is_named_and_its_sessions_are_gone(self):
        self.upload(entry("here", "busy"))
        self.upload(entry("asleep", "busy"), machine="laptop", age=serve.DEVICE_STALE + 5)
        self.assertEqual(self.statuses(), [("here", "working")])
        self.assertEqual(serve.device_sessions()["silent"], ["laptop"])

    def get(self, token):
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/sessions", headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        return response.status, response.readline().decode()

    def test_the_stream_starts_with_the_whole_list(self):
        serve.DEVICE_TOKEN = "right"
        self.upload(entry("s", "busy"))
        _, line = self.get("right")
        self.assertEqual(json.loads(line.removeprefix("data: ")), serve.device_sessions())

    def test_a_wrong_token_is_refused(self):
        serve.DEVICE_TOKEN = "right"
        self.assertEqual(self.get("wrong")[0], 401)

    def test_without_a_configured_token_the_address_does_not_exist(self):
        serve.DEVICE_TOKEN = ""
        self.assertEqual(self.get("")[0], 404)


class UploadedListTest(unittest.TestCase):
    """What sync/claude-dashboard-agents adds to `claude agents --json`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = agents.CLAUDE_DIR, agents.CLAUDE_BIN
        agents.CLAUDE_DIR = self.root
        agents.CLAUDE_BIN = str(self.root / "claude")

    def tearDown(self):
        agents.CLAUDE_DIR, agents.CLAUDE_BIN = self.saved
        self.tmp.cleanup()

    def write(self, path, text):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def listed(self, status):
        """The entry for one session with this status, as it would be uploaded."""
        entry = {"pid": 7, "sessionId": "s", "status": status, "startedAt": 1}
        self.write("list.json", json.dumps([entry]))
        self.write("claude", f"#!/bin/sh\ncat '{self.root}/list.json'\n").chmod(0o755)
        return json.loads(agents.session_list())[0]

    def transcript(self, *records, folder="projects/uni"):
        self.write(f"{folder}/s.jsonl", "".join(json.dumps(r) + "\n" for r in records))

    def test_since_is_when_the_status_changed(self):
        self.write("sessions/7.json", '{"statusUpdatedAt": 99}')
        self.assertEqual(self.listed("busy")["since"], 99)

    def test_an_idle_session_nothing_was_said_in_is_unused(self):
        self.transcript(folder="projects/uni/s/remote-control")
        self.assertTrue(self.listed("idle")["unused"])

    def test_a_remote_control_session_in_use_is_not_unused(self):
        self.transcript({"type": "assistant"}, folder="projects/uni/s/remote-control")
        self.assertNotIn("unused", self.listed("idle"))

    def test_a_turn_that_ended_in_an_api_error_is_marked(self):
        self.transcript(
            {"type": "user"}, {"type": "assistant", "isApiErrorMessage": True}, {"type": "api-request"}
        )
        self.assertTrue(self.listed("idle")["error"])

    def test_an_error_the_session_got_past_is_not_marked(self):
        self.transcript(
            {"type": "assistant", "isApiErrorMessage": True}, {"type": "user"}, {"type": "assistant"}
        )
        self.assertNotIn("error", self.listed("idle"))

    def test_a_failing_claude_gives_no_list_instead_of_an_empty_one(self):
        agents.CLAUDE_BIN = str(self.root / "missing")
        self.assertIsNone(agents.session_list())


if __name__ == "__main__":
    unittest.main()
