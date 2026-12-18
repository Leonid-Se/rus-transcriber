import atexit
import contextlib
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-grouping-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)

import settings
import worker


class GroupingCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.path = self.data / "grouping-captures" / "job-1" / "job-1.json.gz"
        self.words = [
            {"w": "secret", "s": i, "e": i + .5, "spk": label, "margin": margin,
             "sims": {"a": .9, "b": .8, "c": .7, "d": .6}}
            for i, (label, margin) in enumerate([("a", .3), ("a", .2), ("a", .01), ("b", .3)])
        ]
        self.patch = mock.patch.object(worker.paths, "DATA_DIR", self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def capture(self, mode="summary", quality=None):
        quality = {} if quality is None else quality
        worker._capture_grouping(self.words, ["c1", "c1", "c1", "c2"], {"a": "f"},
                                 [(2, 2.4)], .05, mode, "job-1", None, quality)
        return quality

    def test_summary(self):
        quality = self.capture()
        with gzip.open(self.path, "rt", encoding="utf-8") as f:
            obj = json.load(f)
        self.assertEqual([x["word_id"] for x in obj["words"]], [2, 3])
        self.assertEqual(obj["words"][0]["cluster"], "c1")
        self.assertEqual(obj["words"][0]["gender"], "f")
        self.assertTrue(obj["words"][0]["overlap"])
        self.assertEqual(len(obj["words"][0]["top3"]), 3)
        self.assertNotIn("secret", json.dumps(obj))
        self.assertEqual(quality["grouping"], obj["aggregates"])
        self.assertEqual(set(quality["grouping"]), {"words_by_label", "mean_confidence",
                                                     "min_confidence", "low_confidence"})
        self.assertEqual(quality["grouping"]["low_confidence"], 1)

    def test_full_and_channel(self):
        self.words[0]["channel"] = "left"
        self.capture("full")
        with gzip.open(self.path, "rt", encoding="utf-8") as f:
            content = f.read()
        rows = json.loads(content)["words"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["channel"], "left")
        self.assertLess(self.path.stat().st_size, len(content.encode("utf-8")))
        self.assertEqual(self.path.read_bytes()[4:8], b"\0\0\0\0")

    def test_decisions_are_saved_in_capture_not_quality(self):
        decision = [{"cluster": "c1", "decision": "insufficient_margin", "speaker": None}]
        quality = {}
        worker._capture_grouping(self.words, ["c1"] * 4, {}, [], .05, "full",
                                 "job-1", None, quality, decision_log=decision)
        with gzip.open(self.path, "rt", encoding="utf-8") as f:
            obj = json.load(f)
        self.assertEqual(obj["decisions"], decision)
        self.assertNotIn("decisions", quality["grouping"])

    def test_off(self):
        self.assertEqual(self.capture("off"), {})
        self.assertFalse(self.path.exists())

    def test_failure_is_nonfatal(self):
        with mock.patch.object(Path, "open", side_effect=OSError("test")), contextlib.redirect_stderr(io.StringIO()) as log:
            quality = self.capture()
        self.assertIn("предупреждение", log.getvalue())
        self.assertIn("grouping", quality)

    def test_recording_key_and_settings(self):
        worker._capture_grouping(self.words, [None] * 4, {}, [], .05, "summary", "job-1", "rec-1", {})
        self.assertTrue((self.data / "grouping-captures" / "rec-1" / "job-1.json.gz").is_file())
        self.assertEqual(settings.DEFAULTS["grouping_capture"], "full")
        self.assertFalse(settings._valid_config_value("grouping_capture", "other"))


if __name__ == "__main__":
    unittest.main()
