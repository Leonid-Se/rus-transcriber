"""П2-5 (пробная установка ПР-2, 08.12): отказ «Применить» через MCP приходит агенту текстом.

`core.apply_answers` отказывает `CoreError` (например, ответ неизвестного происхождения без подтверждения человека)
или ошибкой хранилища. Раньше `server.apply_answers` её не ловил, и агент получал только «Error executing tool
apply_answers» — причина оставалась в stderr сервера. Данные синтетические, программа и папка данных не затрагиваются.
"""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if "paths" not in sys.modules:   # папка данных — временная ДО первого импорта программы (test_data_safety)
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-mcp-apply-refusal-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core  # noqa: E402
import server  # noqa: E402
import storage  # noqa: E402

REFUSAL = "Ответ неизвестного происхождения нельзя применять как человеческий; необходимо явное подтверждение"


class ApplyAnswersRefusalTests(unittest.TestCase):
    def call(self, error):
        with mock.patch.object(server, "_job_json", return_value=("x.transcript.json", "x.md")), \
                mock.patch.object(core, "apply_answers", side_effect=error):
            return server.apply_answers("job")

    def test_core_refusal_reaches_the_agent(self):
        self.assertEqual(self.call(core.CoreError(REFUSAL)), REFUSAL)

    def test_storage_conflict_is_said_in_words(self):
        reply = self.call(storage.Conflict("recording changed while building review pack"))
        self.assertIsInstance(reply, str)
        self.assertEqual(reply, core.say_error(storage.Conflict("recording changed while building review pack")))

    def test_drop_audio_is_not_run_after_a_refusal(self):
        with mock.patch("review_pack.drop_audio") as drop, \
                mock.patch.object(server, "_job_json", return_value=("x.transcript.json", "x.md")), \
                mock.patch.object(core, "apply_answers", side_effect=core.CoreError(REFUSAL)):
            self.assertEqual(server.apply_answers("job", drop_audio=True), REFUSAL)
        drop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
