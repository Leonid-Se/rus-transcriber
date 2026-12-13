import sys
import unittest
from unittest import mock

from tests import support_isolated_data

import server
import voice_io
import voice_review


class VoiceUnavailableTests(unittest.TestCase):
    def test_refuses_before_reading_jobs_or_using_audio(self):
        calls = ((server._speak, ("hello",)), (server._play_clip, ("job", "item")),
                 (server._listen_reply, (5, "job", "item")), (server.start_voice_review, ("job",)))
        with mock.patch.object(voice_io, "available", return_value=False), \
             mock.patch.object(server, "_job_json", side_effect=AssertionError("unexpected job access")):
            for function, args in calls:
                with self.subTest(function=function.__name__):
                    self.assertIn("недоступны", function(*args))

    def test_voice_review_refuses_before_loading_package(self):
        with mock.patch.object(sys, "argv", ["voice_review.py", "synthetic.json"]), \
             mock.patch.object(voice_io, "available", return_value=False), \
             mock.patch.object(voice_review.P, "manifest", side_effect=AssertionError("unexpected package access")), \
             mock.patch.object(voice_review.Status, "set") as status:
            with self.assertRaisesRegex(RuntimeError, "недоступен"):
                voice_review.main()
        self.assertEqual(status.call_args.kwargs["state"], "error")

if __name__ == "__main__":
    unittest.main()
