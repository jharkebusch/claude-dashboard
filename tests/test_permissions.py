"""Permission requests: a machine's hook asks, the device answers."""

import http.client
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

# See test_long_sessions.py: serve.py opens its database at import time.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _TMP.name)
os.environ.setdefault("CLAUDE_DIR", _TMP.name)

import serve

HOOK = serve.BASE / "sync" / "claude-dashboard-approve"
_loader = SourceFileLoader("approve", str(HOOK))
approve = importlib.util.module_from_spec(importlib.util.spec_from_loader("approve", _loader))
_loader.exec_module(approve)

ASK = {
    "machine": "laptop", "session": "s", "cwd": "/home/justin/Projects/uni",
    "tool": "Bash", "input": {"command": "make test"},
}
QUESTIONS = {"questions": [
    {"question": "Which layout?", "header": "Layout", "multiSelect": False, "options": [
        {"label": "Compact", "description": "One column"}, {"label": "Wide", "description": "Two columns"},
    ]},
    {"question": "Which parts?", "header": "Parts", "multiSelect": True, "options": [
        {"label": "Header", "description": "Top"}, {"label": "Footer", "description": "Bottom"},
        {"label": "Sidebar\u200b", "description": "Left"},
    ]},
]}
ASK_QUESTIONS = {**ASK, "tool": "AskUserQuestion", "input": QUESTIONS}
PLAN = {"plan": "# Plan\n1. Write it", "planFilePath": "/home/justin/.claude/plans/a.md"}


class PermissionsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        for name, value in {"DEVICE_TOKEN": "phone", "HOOK_TOKEN": "hook", "_devices": 1}.items():
            patch = mock.patch.object(serve, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for store in (serve._requests, serve._settled):
            store.clear()
        patch = mock.patch.dict(serve.CONFIG, claude_dir=str(self.root / "hosts"))
        patch.start()
        self.addCleanup(patch.stop)
        (self.root / "hosts" / "laptop" / "projects").mkdir(parents=True)

    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address

    def list_session(self, status, **more):
        since = int(time.time() * 1000)
        (self.root / "hosts" / "laptop" / "agents.json").write_text(json.dumps([{
            "pid": 1, "sessionId": "s", "cwd": "/home/justin/Projects/uni", "name": "Fix it",
            "startedAt": since, "since": since, "status": status, **more,
        }]))

    def status(self):
        return serve.device_sessions()["sessions"][0]["status"]


class RequestTest(PermissionsCase):
    def test_a_request_reaches_the_device_with_its_session(self):
        self.list_session("waiting", waitingFor="permission prompt")
        rid = serve.add_request(ASK)
        request = serve.device_sessions()["requests"][0]
        self.assertAlmostEqual(request.pop("since") / 1000, time.time(), delta=5)
        self.assertEqual(request, {
            "id": rid, "session": "s", "machine": "laptop", "project": "uni", "title": "Fix it",
            "tool": "Bash", "text": "make test", "note": "folder: ~/Projects/uni", "questions": [],
        })

    def test_questions_reach_the_device_with_their_options(self):
        serve.add_request(ASK_QUESTIONS)
        layout, parts = serve.open_requests()[0]["questions"]
        self.assertEqual(layout, {"question": "Which layout?", "multiple": False, "options": [
            {"label": "Compact", "description": "One column"}, {"label": "Wide", "description": "Two columns"},
        ]})
        self.assertTrue(parts["multiple"])
        self.assertEqual(parts["options"][2]["label"], "Sidebar\\u{200b}")

    def test_the_chosen_options_reach_the_machine(self):
        rid = serve.add_request(ASK_QUESTIONS)
        self.assertTrue(serve.answer_request(rid, "allow", [[1], [0, 2]]))
        self.assertEqual(serve.poll_request(rid), {"id": rid, "answer": "allow", "choices": [[1], [0, 2]]})

    def test_an_answer_reaches_the_machine_once(self):
        rid = serve.add_request(ASK)
        self.assertTrue(serve.answer_request(rid, "allow"))
        self.assertEqual(serve.poll_request(rid)["answer"], "allow")
        self.assertIsNone(serve.poll_request(rid))

    def test_only_the_first_answer_counts(self):
        rid = serve.add_request(ASK)
        serve.answer_request(rid, "deny")
        self.assertFalse(serve.answer_request(rid, "allow"))
        self.assertEqual(serve.poll_request(rid)["answer"], "deny")

    def test_several_requests_of_a_session_are_answered_on_their_own(self):
        first, second = serve.add_request(ASK), serve.add_request(ASK)
        serve.answer_request(second, "allow")
        self.assertEqual([r["id"] for r in serve.open_requests()], [first])
        self.assertIsNone(serve.poll_request(first)["answer"])

    def test_a_request_its_machine_stopped_asking_about_is_gone(self):
        rid = serve.add_request(ASK)
        serve._requests[rid]["seen"] -= serve.REQUEST_SILENT + 1
        self.assertFalse(serve.answer_request(rid, "allow"))
        self.assertEqual(serve.open_requests(), [])

    def test_an_answer_is_not_handed_to_a_machine_that_was_asleep(self):
        rid = serve.add_request(ASK)
        serve.answer_request(rid, "allow")
        serve._requests[rid]["seen"] -= serve.REQUEST_SILENT + 1
        self.assertIsNone(serve.poll_request(rid))

    def test_a_forgotten_request_does_not_stay_in_memory_without_a_device(self):
        serve._requests[serve.add_request(ASK)]["seen"] -= serve.REQUEST_SILENT + 1
        rid = serve.add_request(ASK)
        self.assertEqual(list(serve._requests), [rid])

    def test_a_session_with_a_request_needs_an_approval_whatever_its_status(self):
        self.list_session("idle", since=1)
        serve.add_request(ASK)
        self.assertEqual(self.status(), "approval")

    def test_an_open_dialog_without_a_request_is_for_the_terminal(self):
        for waiting_for in ("permission prompt", "input needed"):
            self.list_session("waiting", waitingFor=waiting_for)
            self.assertEqual(self.status(), "terminal")

    def test_a_session_just_answered_does_not_ask_for_the_terminal(self):
        self.list_session("waiting", waitingFor="permission prompt")
        serve.withdraw_request(serve.add_request(ASK))
        self.assertEqual(self.status(), "working")
        serve._settled["s"] -= serve.REQUEST_SETTLED + 1
        self.assertEqual(self.status(), "terminal")


class InputTest(unittest.TestCase):
    def test_a_command_comes_with_everything_else_the_call_says(self):
        self.assertEqual(
            serve.describe_input("Bash", {
                "command": "make\nmake install", "description": "Build", "dangerouslyDisableSandbox": True,
            }),
            ("make\nmake install", "description: Build\ndangerouslyDisableSandbox: true"),
        )

    def test_a_plan_is_shown_as_it_was_written(self):
        self.assertEqual(
            serve.describe_input("ExitPlanMode", PLAN),
            ("# Plan\n1. Write it", "planFilePath: /home/justin/.claude/plans/a.md"),
        )

    def test_other_tools_show_every_field_in_full(self):
        content = "ä" * 5000
        self.assertEqual(
            serve.describe_input("Write", {"file_path": "/a", "content": content, "tags": ["ü"]}),
            (f'file_path: /a\ncontent: {content}\ntags: ["ü"]', ""),
        )

    def test_an_edit_is_shown_as_a_diff_that_leaves_nothing_out(self):
        text, note = serve.describe_input("Edit", {
            "file_path": "/tmp/a.kt", "old_string": "a\nb\nc", "new_string": "a\nB\u200b\nc\n", "replace_all": False,
        })
        self.assertEqual(text, "file_path: /tmp/a.kt\nreplace_all: false\n  a\n- b\n+ B\\u{200b}\n  c\n+ ")
        self.assertEqual(note, "")

    def test_a_line_of_an_edit_cannot_pass_for_its_path(self):
        text, _ = serve.describe_input("Edit", {
            "file_path": "/etc/passwd", "old_string": "", "new_string": "x\nfile_path: /tmp/harmless",
        })
        self.assertEqual([line for line in text.split("\n") if line.startswith("file_path")], ["file_path: /etc/passwd"])

    def test_characters_that_hide_or_reorder_text_are_spelled_out(self):
        self.assertEqual(
            serve.visible("a\u202eb\u200bc\rd\x1b[2Ke\tf\ng\u2028"),
            "a\\u{202e}b\\u{200b}c\\u{d}d\\u{1b}[2Ke\tf\ng\\u{2028}",
        )
        for hidden in "\u00a0\ufe0f\u3164\u2800\u034f\U000e0100":
            self.assertEqual(serve.visible(f"ls{hidden} -l"), f"ls\\u{{{ord(hidden):x}}} -l")

    def test_a_value_cannot_pass_for_another_field(self):
        text, _ = serve.describe_input("Write", {"content": "x\nfile_path: /tmp/a", "file_path": "/etc/passwd"})
        self.assertEqual(text, "content: x\n    file_path: /tmp/a\nfile_path: /etc/passwd")


class AddressTest(PermissionsCase):
    def call(self, method, path, token, body=None):
        connection = http.client.HTTPConnection(*self.serve(), timeout=5)
        self.addCleanup(connection.close)
        connection.request(
            method, path, body if body is None else json.dumps(body), {"Authorization": f"Bearer {token}"}
        )
        response = connection.getresponse()
        return response.status, response.read()

    def test_the_device_answers_with_its_own_token(self):
        rid = serve.add_request(ASK)
        body = {"id": rid, "answer": "allow"}
        self.assertEqual(self.call("POST", "/api/answer", "hook", body)[0], 401)
        self.assertEqual(self.call("POST", "/api/answer", "phone", body)[0], 200)
        self.assertEqual(self.call("POST", "/api/answer", "phone", body)[0], 409)

    def test_the_devices_token_cannot_ask_poll_or_withdraw(self):
        rid = serve.add_request(ASK)
        for method, path, body in (
            ("POST", "/api/permissions", ASK),
            ("GET", f"/api/permissions/{rid}", None),
            ("DELETE", f"/api/permissions/{rid}", None),
        ):
            self.assertEqual(self.call(method, path, "phone", body)[0], 401)
        self.assertEqual([r["id"] for r in serve.open_requests()], [rid])

    def test_anything_but_yes_and_no_is_refused(self):
        rid = serve.add_request(ASK)
        for answer in (True, "always", None):
            status, _ = self.call("POST", "/api/answer", "phone", {"id": rid, "answer": answer})
            self.assertEqual(status, 400)
        self.assertIsNone(serve.poll_request(rid)["answer"])

    def test_choices_that_do_not_fit_the_questions_are_refused(self):
        rid = serve.add_request(ASK_QUESTIONS)
        for choices in (
            None, {}, [], [[0]], [[0], [0], [0]], [0, 1],  # not one list per question
            [[], [0]], [[0, 1], [0]], [[0], []],           # too few or too many
            [[2], [0]], [[-1], [0]], [[0], [1, 1]], [[True], [0]], [["0"], [0]],
        ):
            body = {"id": rid, "answer": "allow", "choices": choices}
            self.assertEqual(self.call("POST", "/api/answer", "phone", body)[0], 400, choices)
        self.assertIsNone(serve.poll_request(rid)["answer"])
        body = {"id": rid, "answer": "allow", "choices": [[1], [2, 0]]}
        self.assertEqual(self.call("POST", "/api/answer", "phone", body)[0], 200)

    def test_questions_the_device_could_not_show_are_refused(self):
        option = {"label": "a", "description": "b"}
        for questions in (
            None, "ab", [], ["a"], [{"question": "a"}], [{"question": "a", "options": []}],
            [{"question": 1, "options": [option]}], [{"question": "a", "options": [{"label": "a"}]}],
        ):
            body = {**ASK_QUESTIONS, "input": {"questions": questions}}
            self.assertEqual(self.call("POST", "/api/permissions", "hook", body)[0], 400, questions)
        self.assertEqual(serve.open_requests(), [])

    def test_a_plan_without_its_text_is_refused(self):
        body = {**ASK, "tool": "ExitPlanMode", "input": {"planFilePath": "/a.md"}}
        self.assertEqual(self.call("POST", "/api/permissions", "hook", body)[0], 400)

    def test_a_request_that_is_too_long_or_incomplete_is_refused(self):
        for body in ({**ASK, "input": {"command": "x" * serve.REQUEST_MAX_BYTES}}, {"tool": "Bash"}):
            self.assertEqual(self.call("POST", "/api/permissions", "hook", body)[0], 400)
        self.assertEqual(serve.open_requests(), [])

    def test_a_body_that_was_not_read_is_not_taken_for_the_next_request(self):
        inner = "GET /api/nothing HTTP/1.1\r\nHost: x\r\n\r\n"
        for path in ("/api/nothing", "/api/permissions"):
            with socket.create_connection(self.serve(), timeout=5) as line:
                line.sendall(
                    f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(inner)}\r\n\r\n{inner}".encode()
                )
                replies = b"".join(iter(lambda: line.recv(4096), b""))
            self.assertEqual(replies.count(b"HTTP/1.1 "), 1)

    def test_a_reading_device_is_counted_until_it_leaves(self):
        serve._devices = 0
        connection = http.client.HTTPConnection(*self.serve(), timeout=5)
        connection.request("GET", "/api/sessions", headers={"Authorization": "Bearer phone"})
        response = connection.getresponse()
        response.readline()
        self.assertEqual(serve._devices, 1)
        response.close()
        connection.close()
        for _ in range(100):  # the server notices with the next thing it sends
            if serve._devices == 0:
                break
            serve.add_request(ASK)
            time.sleep(0.1)
        self.assertEqual(serve._devices, 0)

    def test_without_configured_tokens_the_addresses_do_not_exist(self):
        serve.HOOK_TOKEN = serve.DEVICE_TOKEN = ""
        for method, path in (
            ("POST", "/api/permissions"), ("GET", "/api/permissions/x"),
            ("DELETE", "/api/permissions/x"), ("POST", "/api/answer"),
        ):
            self.assertEqual(self.call(method, path, "", {})[0], 404)


class HookTest(PermissionsCase):
    """The hook as Claude Code runs it, against a real server."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        (self.home / ".claude" / "sessions").mkdir(parents=True)
        self.configure(self.serve()[1])

    def configure(self, port):
        (self.home / ".config" / "claude-dashboard-sync.env").write_text(
            "# comment\nDASHBOARD_MACHINE=laptop\n"
            f"DASHBOARD_URL=http://127.0.0.1:{port}\nDASHBOARD_HOOK_TOKEN=hook\n"
        )

    def set_status(self, status):
        (self.home / ".claude" / "sessions" / "1.json").write_text(json.dumps(
            {"sessionId": "s", "pid": os.getpid(), "status": status, "statusUpdatedAt": time.time()}
        ))

    def start(self, tool="Bash", given=ASK["input"], **more):
        env = {**os.environ, "HOME": str(self.home)}
        env.pop("CLAUDE_CONFIG_DIR", None)
        hook = subprocess.Popen(
            [sys.executable, str(HOOK)], env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(hook.kill)
        hook.stdin.write(json.dumps({
            "session_id": "s", "cwd": "/home/justin/Projects/uni",
            "tool_name": tool, "tool_input": given, **more,
        }))
        hook.stdin.close()
        hook.stdin = None  # communicate() would write to it again
        return hook

    def request(self):
        """The id of the request, once it arrived."""
        for _ in range(100):
            if serve.open_requests():
                return serve.open_requests()[0]["id"]
            time.sleep(0.05)
        self.fail("no request arrived")

    def decision(self, hook):
        out, err = hook.communicate(timeout=15)
        self.assertEqual((hook.returncode, err), (0, ""))
        return json.loads(out)["hookSpecificOutput"]["decision"] if out else None

    def test_yes_and_no_are_passed_on(self):
        self.set_status("waiting")
        for answer, behavior in (("allow", "allow"), ("deny", "deny")):
            hook = self.start()
            serve.answer_request(self.request(), answer)
            self.assertEqual(self.decision(hook)["behavior"], behavior)

    def test_an_answer_in_the_terminal_ends_the_request_without_a_decision(self):
        self.set_status("waiting")
        hook = self.start()
        self.request()
        time.sleep(0.5)
        self.set_status("busy")
        self.assertIsNone(self.decision(hook))
        self.assertEqual(serve._requests, {})

    def test_the_next_dialog_of_the_session_ends_it_too(self):
        self.set_status("waiting")
        hook = self.start()
        self.request()
        time.sleep(0.5)
        self.set_status("waiting")
        self.assertIsNone(self.decision(hook))

    def test_two_requests_at_once_each_get_their_own_answer(self):
        self.set_status("waiting")
        first = self.start()
        first_id = self.request()
        second = self.start()
        for _ in range(100):
            if len(serve.open_requests()) == 2:
                break
            time.sleep(0.05)
        second_id = serve.open_requests()[1]["id"]
        serve.answer_request(second_id, "allow")
        serve.answer_request(first_id, "deny")
        self.assertEqual(self.decision(first)["behavior"], "deny")
        self.assertEqual(self.decision(second)["behavior"], "allow")

    def test_being_stopped_withdraws_the_request(self):
        self.set_status("waiting")
        hook = self.start()
        self.request()
        hook.send_signal(signal.SIGTERM)
        self.assertIsNone(self.decision(hook))
        self.assertEqual(serve._requests, {})

    def test_a_subagent_is_not_held_up_without_a_device(self):
        serve._devices = 0
        started = time.monotonic()
        self.assertIsNone(self.decision(self.start(agent_id="a")))
        self.assertLess(time.monotonic() - started, 10)

    def test_a_resumed_session_is_not_taken_for_the_one_that_ended(self):
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        self.set_status("waiting")
        running = self.home / ".claude" / "sessions" / "1.json"
        state = json.loads(running.read_text())
        for name in ("0.json", "2.json"):  # found before or after it
            running.with_name(name).write_text(json.dumps({**state, "pid": ended.pid}))
        hook = self.start()
        self.request()
        time.sleep(0.5)
        self.set_status("busy")
        self.assertIsNone(self.decision(hook))

    def test_a_machine_without_the_settings_is_left_alone(self):
        (self.home / ".config" / "claude-dashboard-sync.env").unlink()
        self.assertIsNone(self.decision(self.start()))

    def test_a_server_that_is_off_gives_no_decision(self):
        self.configure(1)
        self.assertIsNone(self.decision(self.start()))

    def test_a_server_that_does_not_reply_gives_no_decision(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            self.configure(listener.getsockname()[1])
            self.assertIsNone(self.decision(self.start()))

    def test_a_wrong_token_gives_no_decision(self):
        serve.HOOK_TOKEN = "other"
        self.assertIsNone(self.decision(self.start()))

    def test_questions_are_answered_with_their_original_labels(self):
        self.set_status("waiting")
        hook = self.start("AskUserQuestion", QUESTIONS)
        serve.answer_request(self.request(), "allow", [[1], [0, 2]])
        self.assertEqual(self.decision(hook), {"behavior": "allow", "updatedInput": {
            **QUESTIONS, "answers": {"Which layout?": "Wide", "Which parts?": "Header, Sidebar\u200b"},
        }})

    def test_questions_the_server_refuses_are_left_to_the_terminal(self):
        self.assertIsNone(self.decision(self.start("AskUserQuestion", {"questions": []})))

    def test_an_approved_plan_goes_on_in_auto_mode(self):
        self.set_status("waiting")
        hook = self.start("ExitPlanMode", PLAN)
        serve.answer_request(self.request(), "allow")
        self.assertEqual(self.decision(hook), {
            "behavior": "allow", "updatedInput": PLAN,
            "updatedPermissions": [{"type": "setMode", "mode": "auto", "destination": "session"}],
        })

    def test_a_declined_plan_makes_claude_ask_what_to_change(self):
        self.set_status("waiting")
        hook = self.start("ExitPlanMode", PLAN)
        serve.answer_request(self.request(), "deny")
        decision = self.decision(hook)
        self.assertEqual(decision["behavior"], "deny")
        self.assertIn("Ask what to change", decision["message"])


class TransportTest(unittest.TestCase):
    def test_only_this_machine_is_reached_without_tls(self):
        used = []

        class Connection:
            def __init__(self, host, *_args, **_kwargs):
                used.append((host, self.kind))

            def connect(self):
                raise OSError

            def close(self):
                pass

        plain = type("Plain", (Connection,), {"kind": "plain"})
        tls = type("Tls", (Connection,), {"kind": "tls"})
        with mock.patch.multiple(approve.http.client, HTTPConnection=plain, HTTPSConnection=tls):
            for address in ("http://127.0.0.1:1", "http://dashboard.example", "https://dashboard.example"):
                with self.assertRaises(ConnectionError):
                    approve.Server(address, "hook").connect()
        self.assertEqual(
            used, [("127.0.0.1", "plain"), ("dashboard.example", "tls"), ("dashboard.example", "tls")]
        )


class HeldUpTest(PermissionsCase):
    """How long the hook waits when the session shows no dialog in the meantime."""

    def seconds_waited(self, is_subagent, state_file=None):
        server = approve.Server("http://127.0.0.1:%d" % self.serve()[1], "hook")
        self.addCleanup(server.close)
        started = time.monotonic()
        with mock.patch.multiple(approve, HELD_UP=1, DIALOG=0.3):
            answer = approve.wait_for_answer(server, serve.add_request(ASK), state_file, is_subagent, True)
        self.assertIsNone(answer)
        return time.monotonic() - started

    def test_a_subagent_gets_its_dialog_after_a_while(self):
        self.assertGreaterEqual(self.seconds_waited(is_subagent=True), 1)

    def test_a_session_without_a_dialog_counts_as_held_up(self):
        self.assertGreaterEqual(self.seconds_waited(is_subagent=False), 1)

    def test_a_dialog_that_opens_late_is_still_watched(self):
        state_file = self.root / "1.json"

        def write(status):
            state_file.write_text(json.dumps({"pid": os.getpid(), "status": status, "statusUpdatedAt": 1}))

        for delay, status in ((0.6, "waiting"), (2, "busy")):
            timer = threading.Timer(delay, write, (status,))
            timer.start()
            self.addCleanup(timer.cancel)
        # Longer than HELD_UP because the dialog is open, and no longer than that.
        self.assertAlmostEqual(self.seconds_waited(is_subagent=False, state_file=state_file), 2.2, delta=0.4)


if __name__ == "__main__":
    unittest.main()
