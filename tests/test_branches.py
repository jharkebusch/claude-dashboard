"""The By branch card: what each branch of work cost."""

import os
import tempfile
import time
import unittest

# serve.py opens its database at import time, so it has to be pointed somewhere
# disposable before it is imported — never at the real ~/.claude.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _TMP.name)
os.environ.setdefault("CLAUDE_DIR", _TMP.name)

import ingest
import serve


class BranchesTest(unittest.TestCase):
    def setUp(self):
        serve.DB = ingest.connect(":memory:", "fedora")
        self.n = 0

    def tearDown(self):
        serve.DB.close()

    def request(self, branch, tokens, session="s1", project="server", host="fedora",
                model="claude-opus-5"):
        self.n += 1
        serve.DB.execute(
            "INSERT INTO requests (request_id, host, ts, ts_epoch, model, session_id, project,"
            " branch, input) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"r{self.n}", host, "", time.time() - 3600, model, session, project, branch, tokens),
        )

    def snapshot(self, project="all", host="all"):
        return serve.build_snapshot("30d", project, host)

    def test_one_branch_worked_on_from_several_folders_is_one_row(self):
        # A worktree session is labelled by its folder, so the same branch
        # arrives under several project names.
        self.request("feat/scan", 100, session="a", project="server")
        self.request("feat/scan", 50, session="b", project="web")
        rows = self.snapshot()["branches"]
        self.assertEqual([(r["branch"], r["tokens"], r["sessions"]) for r in rows],
                         [("feat/scan", 150, 2)])

    def test_default_branches_are_totalled_rather_than_listed(self):
        self.request("feat/scan", 100)
        for branch in ("main", "master", "HEAD", "", None):
            self.request(branch, 10)
        snapshot = self.snapshot()
        self.assertEqual(([r["branch"] for r in snapshot["branches"]],
                          snapshot["default_branch_tokens"]), (["feat/scan"], 50))

    def test_the_project_filter_narrows_the_branches(self):
        self.request("feat/scan", 100, project="server")
        self.request("fix/login", 100, project="web")
        rows = self.snapshot(project="web")["branches"]
        self.assertEqual([r["branch"] for r in rows], ["fix/login"])

    def test_the_machine_filter_narrows_the_branches(self):
        self.request("feat/scan", 100, host="fedora")
        self.request("fix/login", 100, host="laptop")
        rows = self.snapshot(host="laptop")["branches"]
        self.assertEqual([r["branch"] for r in rows], ["fix/login"])

    def test_a_branch_is_priced_per_model(self):
        self.request("feat/scan", 1_000_000, model="claude-opus-5")
        self.request("feat/scan", 1_000_000, model="claude-sonnet-5")
        expected = (serve.cost_of("claude-opus-5", 1_000_000, 0, 0, 0, 0)
                    + serve.cost_of("claude-sonnet-5", 1_000_000, 0, 0, 0, 0))
        self.assertAlmostEqual(self.snapshot()["branches"][0]["cost"], expected)


if __name__ == "__main__":
    unittest.main()
