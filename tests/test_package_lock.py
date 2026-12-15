"""Закреплённый набор пакетов и манифест моделей первого запуска (шаг F): статическая проверка без сети.

Lock и манифест — единственный источник версий и хэшей для чистой установки; расхождение здесь означает,
что install.ps1 поставит не то, что зафиксировано. Сеть и скачивание тесты не используют.
"""
import json
import re
import unittest
from pathlib import Path

import buildinfo

ROOT = Path(__file__).resolve().parent.parent
# В установленной копии тесты лежат в app/, а lock и манифест — в корне установки (как runtime-versions.json).
BASE = buildinfo.installation_root(ROOT)
LOCK_LINE = re.compile(r"^([A-Za-z0-9_.-]+)==(\S+) --hash=sha256:([0-9a-f]{64})$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
SDIST_MARKER = "# --- sdist-only"


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_entries():
    text = (BASE / "requirements-lock-windows.txt").read_text(encoding="utf-8")
    wheel, sdist, seen = {}, {}, {}
    section = wheel
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(SDIST_MARKER):
            section = sdist
            continue
        if line.startswith("#"):
            continue
        m = LOCK_LINE.match(line)
        assert m, f"строка lock не по формату: {line!r}"
        name = _norm(m.group(1))
        assert name not in seen, f"пакет повторяется в lock: {name}"
        seen[name] = m.group(2)
        section[name] = (m.group(2), m.group(3))
    return text, wheel, sdist, seen


def _models_lock():
    return json.loads((BASE / "models-lock.json").read_text(encoding="utf-8"))


class PackageLockTests(unittest.TestCase):
    def test_lock_is_utf8_lf_single_line_entries(self):
        raw = (BASE / "requirements-lock-windows.txt").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "lock должен быть UTF-8 без BOM")
        self.assertNotIn(b"\r", raw, "в lock только LF")
        parse = raw.decode("utf-8")  # упадёт с ошибкой, если не UTF-8
        self.assertNotIn("\\\n", parse, "строки lock однострочные: установщик делит фазы по именам")

    def test_lock_full_graph_with_hashes(self):
        _, wheel, sdist, seen = _lock_entries()
        self.assertGreaterEqual(len(seen), 140)
        for name in ("pip", "wheel", "setuptools", "torch", "torchaudio", "faster-whisper",
                     "onnxruntime-openvino", "openvino", "pytorch-metric-learning", "ctranslate2",
                     "onnx-asr", "pyannote-audio", "mcp", "pymorphy3", "numpy"):
            self.assertIn(name, seen, name)
        self.assertEqual(seen["onnxruntime-openvino"], "1.24.1")
        self.assertEqual(seen["openvino"], "2025.4.1")
        self.assertEqual(seen["pytorch-metric-learning"], "2.9.0")
        self.assertEqual(seen["ctranslate2"], "4.9.0")
        self.assertEqual(seen["faster-whisper"], "1.2.1")
        # Профиль onnxruntime — только OpenVINO: прямого и DirectML в lock нет.
        for absent in ("onnxruntime", "onnxruntime-directml", "onnxruntime-gpu"):
            self.assertNotIn(absent, seen, absent)
        # Единственный sdist-only пакет — antlr4-python3-runtime: wheel у него на индексе нет.
        self.assertEqual(set(sdist), {"antlr4-python3-runtime"})
        self.assertEqual(set(wheel) | set(sdist), set(seen))

    def test_gigaam_is_not_an_index_line_in_lock(self):
        _, _, _, seen = _lock_entries()
        self.assertNotIn("gigaam", seen, "gigaam ставится отдельным проверенным wheel по models-lock.json, не из индекса")

    def test_installer_uses_lock_and_verified_wheel_only(self):
        text = (BASE / "install.ps1").read_text(encoding="utf-8-sig")
        for gone in ("main.zip", "refs/heads/main", "--upgrade pip wheel", "GigaAM/archive"):
            self.assertNotIn(gone, text, gone)
        for needed in ("--require-hashes", "--only-binary", "--no-build-isolation",
                       "Read-PackageLock", "Test-LockComposition",
                       "RUS_TRANSCRIBER_WHEELHOUSE", "Get-InstallFileHash $wheelFile",
                       "не совпадает с закреплённым lock", "не подменяет молча"):
            self.assertIn(needed, text, needed)

    def test_lock_files_ship_at_install_root(self):
        for name in ("requirements-lock-windows.txt", "models-lock.json"):
            self.assertIn(name, buildinfo.INSTALL_ROOT_FILES)
        if (ROOT / ".git").exists():
            shipped = buildinfo.root_files(ROOT)
            self.assertIn("requirements-lock-windows.txt", shipped)
            self.assertIn("models-lock.json", shipped)


class ModelsLockTests(unittest.TestCase):
    def test_manifest_shape_and_gigaam_package(self):
        data = _models_lock()
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["python"], "3.13.17")
        self.assertEqual(data["platform"], "windows-x86_64")
        self.assertEqual(data["package_lock"], "requirements-lock-windows.txt")
        pkg = data["gigaam_package"]
        self.assertRegex(pkg["commit"], COMMIT)
        self.assertRegex(pkg["archive_sha256"], SHA256)
        self.assertRegex(pkg["wheel_sha256"], SHA256)
        self.assertEqual(pkg["version"], "1.0.0")
        self.assertIn(pkg["commit"], pkg["archive_url"])
        self.assertTrue(pkg["wheelhouse_path"].endswith(pkg["commit"]))
        # Личного пути пользователя в публичном манифесте быть не должно (check_repo отклоняет): только %LOCALAPPDATA%.
        self.assertTrue(pkg["wheelhouse_path"].startswith("%LOCALAPPDATA%\\"), pkg["wheelhouse_path"])
        self.assertNotIn("Users\\", pkg["wheelhouse_path"])
        code_files = {f["path"] for f in pkg["files"]}
        self.assertEqual(len(code_files), 13)
        self.assertTrue(all(p.startswith("gigaam/") and p.endswith(".py") for p in code_files))
        for f in pkg["files"]:
            self.assertRegex(f["sha256"], SHA256)
        # Build-зависимости wheel — версии из того же lock.
        _, _, _, seen = _lock_entries()
        for dep in pkg["build_dependencies"]:
            self.assertEqual(dep["version"], seen[_norm(dep["name"])], dep["name"])
            self.assertRegex(dep["sha256"], SHA256)

    def test_first_launch_models_are_recorded_with_hashes(self):
        data = _models_lock()
        models = {m["id"]: m for m in data["models"]}
        self.assertEqual(set(models), {
            "gigaam-v3_e2e_rnnt-onnx", "gigaam-v3_e2e_ctc-onnx", "whisper-large-v3-turbo-onnx-int8",
            "pyannote-speaker-diarization-community-1", "gigaam-v3_e2e_rnnt-torch",
            "gigaam-v3_e2e_ctc-torch", "gigaam-emo-torch",
        })
        for entry in models.values():
            self.assertTrue(entry["files"], entry["id"])
            for f in entry["files"]:
                self.assertGreater(f["size"], 0, f)
                self.assertRegex(f["sha256"], SHA256, f)
        for entry in (models["gigaam-v3_e2e_rnnt-onnx"], models["gigaam-v3_e2e_ctc-onnx"],
                      models["whisper-large-v3-turbo-onnx-int8"],
                      models["pyannote-speaker-diarization-community-1"]):
            self.assertRegex(entry["revision"], COMMIT, entry["id"])
            self.assertTrue(entry["repo"], entry["id"])
        for entry in (models["gigaam-v3_e2e_rnnt-torch"], models["gigaam-v3_e2e_ctc-torch"],
                      models["gigaam-emo-torch"]):
            self.assertIsNone(entry["revision"], entry["id"])
            self.assertTrue(entry["url_pattern"].startswith("https://"), entry["id"])
        # pyannote — gated: без токена и принятых условий недоступен, манифест это называет честно.
        pyannote = models["pyannote-speaker-diarization-community-1"]
        self.assertEqual(pyannote["access"], "gated")
        self.assertEqual(pyannote["repo"], "pyannote/speaker-diarization-community-1")
        self.assertIn("HF_TOKEN", pyannote["access_note"])
        # НЕ-умолчания bench в гарантию не входят и перечислены отдельно, а не молча пропущены.
        excluded = " ".join(e["id"] for e in data["excluded_from_first_launch_guarantee"])
        self.assertIn("multilingual", excluded)
        self.assertIn("faster-whisper", excluded)

    def test_notices_name_the_lock_files(self):
        path = ROOT / "THIRD_PARTY_NOTICES.md"
        if not (ROOT / ".git").exists():
            try:
                shipped = set(json.loads((buildinfo.installation_root(ROOT) / "build-info.json")
                                         .read_text(encoding="utf-8"))["files"])
            except (OSError, ValueError, TypeError, KeyError):
                shipped = set()
            if "THIRD_PARTY_NOTICES.md" not in shipped or not path.exists():
                self.skipTest("THIRD_PARTY_NOTICES.md не входит в комплект установки")
        text = path.read_text(encoding="utf-8")
        self.assertIn("requirements-lock-windows.txt", text)
        self.assertIn("models-lock.json", text)


if __name__ == "__main__":
    unittest.main()
