import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path
from tempfile import TemporaryDirectory

import download_hint


class DownloadHintTests(unittest.TestCase):
    def test_recognizes_common_certificate_errors(self):
        cases = (
            "CERTIFICATE_VERIFY_FAILED",
            "certificate has expired",
            "unable to get local issuer certificate",
            "SSLCertVerificationError",
            "Истек/не наступил срок действия сертификата",
        )
        for message in cases:
            with self.subTest(message=message):
                self.assertTrue(download_hint.is_certificate_error(message))

    def test_does_not_match_unrelated_errors(self):
        self.assertFalse(download_hint.is_certificate_error("HTTP Error 404: Not Found"))
        self.assertFalse(download_hint.is_certificate_error("Connection timed out"))

    def test_hint_links_documentation_only_for_certificate_errors(self):
        hint = download_hint.certificate_hint(
            "URLError: certificate verify failed: certificate has expired"
        )
        self.assertIn(download_hint.doc_path(), hint)
        self.assertIn("download_hint.py", hint)
        self.assertEqual("", download_hint.certificate_hint("HTTP 404"))

    def test_manual_commands_are_explicit_http_and_verify_hashes(self):
        script = download_hint.manual_download_script(r"C:\rus-transcriber")
        self.assertIn(
            "http://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM/$name", script
        )
        self.assertIn("Get-FileHash $part -Algorithm MD5", script)
        for digest in download_hint.HASHES.values():
            self.assertIn(digest, script)
        self.assertIn("md5 не совпал", script)
        self.assertNotIn("verify=False", script)

    @unittest.skipUnless(os.name == "nt", "команды PowerShell с путями Windows")
    def test_check_commands_use_given_installation_root(self):
        script = download_hint.check_script(r"D:\apps\rus-transcriber")
        self.assertIn(r"D:\apps\rus-transcriber\.venv\Scripts\python.exe", script)
        self.assertIn("gigaam.load_model('emo'", script)
        self.assertIn("gigaam.load_model('v3_e2e_rnnt'", script)

    def test_hints_give_absolute_paths_by_layout(self):
        # подсказку читают вне терминала и копируют в PowerShell из любой папки: пути абсолютные
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertEqual(os.fspath(root / download_hint.DOC), download_hint.doc_path(root))   # клон
            if os.name == "nt":
                self.assertEqual(f'в PowerShell: `python "{root / "download_hint.py"}"`',
                                 download_hint.hint_command(root))
            else:
                import shlex
                command = download_hint.hint_command(root).split("`")[1]
                self.assertEqual(shlex.split(command), [sys.executable, str(root / "download_hint.py")])
            _installed_layout(root)
            self.assertEqual(os.fspath(root / "app" / download_hint.DOC), download_hint.doc_path(root))
            py = root / ".venv" / "Scripts" / "python.exe"
            # T359-5: `&` работает только в PowerShell — подсказка называет терминал
            if os.name == "nt":
                self.assertEqual(f'в PowerShell: `& "{py}" "{root / "app" / "download_hint.py"}"`',
                                 download_hint.hint_command(root))
            else:
                command = download_hint.hint_command(root).split("`")[1]
                self.assertEqual(shlex.split(command), [str(root / ".venv/bin/python"),
                                                        str(root / "app/download_hint.py")])

    def test_certificate_checks_in_document_need_no_program_code(self):
        # T359-1: при сбое pip на первой установке app ещё нет; проверка сертификата не должна её требовать
        doc = (Path(download_hint.__file__).resolve().parent / download_hint.DOC).read_text(encoding="utf-8")
        section = doc.split("## 1.", 1)[1].split("## 2.", 1)[0]
        checks = [line for line in section.splitlines() if line.startswith(".\\.venv")]
        self.assertEqual(3, len(checks), section)
        for line in checks:
            self.assertNotIn("paths", line)
            self.assertNotIn("app", line)
        preamble = checks[0].split('"', 2)[1].split("import ssl", 1)[0]          # подключение truststore, без сети
        r = subprocess.run([sys.executable, "-c", preamble + "print('ok')"], capture_output=True, text=True,
                           timeout=60)
        self.assertEqual("ok", r.stdout.strip(), r.stderr)

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "команды PowerShell для Windows")
    def test_generated_model_check_runs_from_installation_with_space_in_path(self):
        # проверочная команда должна находить paths.py в app; модели не скачиваются: paths и gigaam — заглушки
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "rt prog"
            _installed_layout(root)
            (root / "app" / "paths.py").write_text(
                "from pathlib import Path\nGIGAAM_DIR = Path(__file__).resolve().parent.parent / 'cache' / 'gigaam'\n",
                encoding="utf-8")
            (root / "app" / "gigaam.py").write_text(
                "import paths\n\n\ndef load_model(name, download_root):\n"
                "    assert download_root == str(paths.GIGAAM_DIR), download_root\n", encoding="utf-8")
            manual = download_hint.manual_download_script(root)
            self.assertIn(f'$dst = "{root / "cache" / "gigaam"}"', manual)
            script = download_hint.check_script(root)
            py = str(root / ".venv" / "Scripts" / "python.exe")
            loads = [line.replace(py, sys.executable) for line in script.splitlines() if line.startswith("& ")]
            self.assertEqual(2, len(loads), script)
            (root / "app" / "download_hint.py").write_text("print('hint OK')\n", encoding="utf-8")
            command = download_hint.hint_command(root).split("`")[1]              # команда из текста подсказки
            loads.append(command.replace(py, sys.executable))                    # выполняется из чужой папки
            check = Path(tmp) / "check.ps1"
            check.write_text("\n".join(loads) + "\n", encoding="utf-8-sig")
            # не из клона: иначе настоящий paths.py нашёлся бы через текущую папку или PYTHONPATH
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(check)],
                               cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", stdin=subprocess.DEVNULL, timeout=120)
        self.assertIn("emo OK", r.stdout, r.stdout + r.stderr)
        self.assertIn("rnnt OK", r.stdout, r.stdout + r.stderr)
        self.assertIn("hint OK", r.stdout, r.stdout + r.stderr)

    def test_offline_checks_run_with_spaces_and_refuse_missing_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "папка с пробелами"
            model = root / "cache/gigaam/synthetic.ckpt"
            model.parent.mkdir(parents=True)
            model.write_bytes(b"synthetic")
            digest = hashlib.md5(b"synthetic").hexdigest()
            hashes = {"synthetic.ckpt": digest}
            if os.name == "posix":
                with mock.patch.object(download_hint, "expected_hashes", return_value=hashes):
                    command = shlex.split(download_hint.check_script(root))
            else:
                command = shlex.split(download_hint._offline_check_script(root, sys.executable, hashes))
            ok = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            model.unlink()
            missing = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(str(model), missing.stderr)

    def test_reads_model_hashes_from_installed_gigaam_source(self):
        with TemporaryDirectory() as tmp:
            if os.name == "nt":
                packages = Path(tmp) / ".venv" / "Lib" / "site-packages"
            else:
                packages = Path(tmp) / ".venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
            source = packages / "gigaam" / "__init__.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                '_MODEL_HASHES = {"emo": "' + "a" * 32
                + '", "v3_e2e_rnnt": "' + "b" * 32 + '"}\n',
                encoding="utf-8",
            )
            hashes = download_hint.expected_hashes(tmp)
        self.assertEqual("a" * 32, hashes["emo.ckpt"])
        self.assertEqual("b" * 32, hashes["v3_e2e_rnnt.ckpt"])


def _installed_layout(root):
    """Синтетическая установленная раскладка: код программы в app."""
    (root / "app").mkdir(parents=True)
    (root / "app" / "paths.py").write_text("", encoding="utf-8")
    (root / "install.ps1").write_text("", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
