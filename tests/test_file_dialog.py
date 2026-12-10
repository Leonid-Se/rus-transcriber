"""Окно выбора записи без tkinter (file_dialog.py): структура вызова, фильтр, запуск из workflow_page."""
import atexit
import ctypes
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
# как во всех модулях тестов: временная папка данных задаётся ДО первого импорта программы
_DATA_TMP = tempfile.mkdtemp(prefix="rt-data-")
os.environ["RUS_TRANSCRIBER_DATA"] = _DATA_TMP
atexit.register(shutil.rmtree, _DATA_TMP, ignore_errors=True)
sys.path.insert(0, str(ROOT))

import file_dialog  # noqa: E402
import workflow_page  # noqa: E402


class FileDialogTests(unittest.TestCase):
    def test_filter_is_pairs_ending_with_double_nul(self):
        text = file_dialog.filter_chars((("Аудио", "*.mp3;*.wav"), ("Все", "*.*")))
        self.assertEqual(text, "Аудио\0*.mp3;*.wav\0Все\0*.*\0\0")
        self.assertEqual(len(file_dialog._wide(text)), len(text))   # нули внутри не обрезаются

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_openfilename_struct_has_the_win32_size(self):
        cls, _ = file_dialog._structure()
        expected = 152 if ctypes.sizeof(ctypes.c_void_p) == 8 else 88
        self.assertEqual(ctypes.sizeof(cls), expected)

    def test_not_windows_gives_empty_answer(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(file_dialog.ask_open_filename(), "")

    def test_audio_types_cover_the_supported_extensions(self):
        patterns = file_dialog.AUDIO_TYPES[0][1]
        for ext in ("mp3", "wav", "m4a", "aac", "flac", "ogg", "opus", "wma"):
            self.assertIn("*." + ext, patterns)
        self.assertEqual(file_dialog.AUDIO_TYPES[1][1], "*.*")

    def test_pick_audio_path_runs_file_dialog_py(self):
        done = mock.Mock(stdout=" C:\audio\a.mp3\n")
        with mock.patch("subprocess.run", return_value=done) as run:
            self.assertEqual(workflow_page.pick_audio_path(), "C:\audio\a.mp3")
        command = run.call_args[0][0]
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(Path(command[1]), ROOT / "file_dialog.py")

    def test_pick_audio_path_uses_platform_creationflags(self):
        for platform, expected in (("win32", 0x08000000), ("linux", 0)):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                with mock.patch("subprocess.run", return_value=mock.Mock(stdout="")) as run:
                    self.assertIsNone(workflow_page.pick_audio_path())
                self.assertEqual(run.call_args.kwargs["creationflags"], expected)

    def test_pick_response_explains_manual_server_path_on_linux(self):
        with mock.patch.object(sys, "platform", "linux"), \
             mock.patch.object(workflow_page, "pick_audio_path") as pick:
            response = workflow_page.pick_audio_response()
        pick.assert_not_called()
        self.assertIsNone(response["path"])
        self.assertIn("путь", response["reason"])
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(workflow_page, "pick_audio_path", return_value="synthetic.wav"):
            self.assertEqual(workflow_page.pick_audio_response(), {"path": "synthetic.wav"})

    def test_pick_audio_path_cancel_and_failure_give_none(self):
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="\n")):
            self.assertIsNone(workflow_page.pick_audio_path())
        with mock.patch("subprocess.run", side_effect=OSError("нет файла")):
            self.assertIsNone(workflow_page.pick_audio_path())


if __name__ == "__main__":
    unittest.main()
