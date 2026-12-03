"""Model colours: new models get one, and a model keeps the one it has."""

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


class ColorsTest(unittest.TestCase):
    def setUp(self):
        serve.DB = ingest.connect(":memory:", "fedora")
        self.pins = serve.CONFIG.get("series_colors")
        serve.CONFIG["series_colors"] = {}
        self.n = 0

    def tearDown(self):
        serve.DB.close()
        serve.CONFIG["series_colors"] = self.pins

    def request(self, model, hours_ago, project="server"):
        self.n += 1
        serve.DB.execute(
            "INSERT INTO requests (request_id, host, ts, ts_epoch, model, session_id, project,"
            " input) VALUES (?,?,?,?,?,?,?,?)",
            (f"r{self.n}", "fedora", "", time.time() - hours_ago * 3600, model, "s1", project, 10),
        )

    def colors(self, project="all"):
        return {m["model"]: m["color"] for m in serve.build_snapshot("30d", project, "all")["models"]}

    def test_a_new_model_gets_a_palette_colour(self):
        self.request("claude-opus-9", 1)
        self.assertIn(self.colors()["claude-opus-9"], serve.PALETTE)

    def test_a_filter_never_repaints_a_model(self):
        # Filtered first, on a fresh database: the colour still comes from all
        # requests, where the older model took the first one.
        self.request("claude-opus-9", 5, project="server")
        self.request("claude-haiku-9", 1, project="web")
        self.assertEqual(self.colors(project="web")["claude-haiku-9"], serve.PALETTE[1])

    def test_rows_that_arrive_late_do_not_repaint_a_model(self):
        # A machine that syncs late adds rows older than the ones already seen.
        self.request("claude-opus-9", 2)
        before = self.colors()["claude-opus-9"]
        self.request("claude-haiku-9", 24)
        self.assertEqual(self.colors()["claude-opus-9"], before)

    def test_a_pin_wins_and_no_other_model_takes_its_colour(self):
        serve.CONFIG["series_colors"] = {"claude-haiku-9": serve.PALETTE[0]}
        for i, model in enumerate(["claude-opus-9", "claude-haiku-9", "a", "b", "c"]):
            self.request(model, 10 - i)
        colors = self.colors()
        self.assertEqual(colors["claude-haiku-9"], serve.PALETTE[0])
        self.assertNotIn(serve.PALETTE[0], [c for m, c in colors.items() if m != "claude-haiku-9"])

    def test_with_every_slot_held_the_least_recently_used_model_gives_up_its_colour(self):
        old = [f"claude-old-{i}" for i in range(len(serve.PALETTE))]
        for i, model in enumerate(old):
            self.request(model, 100 - i)
        before = self.colors()
        self.request("claude-new", 1)
        after = self.colors()
        self.assertEqual(
            (after[old[0]], after["claude-new"], {m: after[m] for m in old[1:]}),
            (serve.OTHER_COLOR, before[old[0]], {m: before[m] for m in old[1:]}),
        )


if __name__ == "__main__":
    unittest.main()
