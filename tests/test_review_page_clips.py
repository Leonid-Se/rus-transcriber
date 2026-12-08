"""Звук карточек перенесённых записей (разбор 2026-11-26, приватный репозиторий: research/2026-11-26-cards-audio).

Перенос П7 клипы не копирует (Р-3): у старых карточек ссылка clips/<id>.mp3 указывает в новую папку пакета, а файл
остался в прежней (pack_dir(legacy_job_json)). Страница отдаёт его оттуда — только чтение и только клип карточки или
её истории из текущего manifest. Range (206) — чтобы клип можно было перематывать в Chromium. Ошибка загрузки звука
показывается на карточке надписью. Данные синтетические, всё во временной папке.
"""
import atexit
import contextlib
import hashlib
import io
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parent.parent
if "paths" not in sys.modules:          # временная папка данных — до импорта программы
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-page-clips-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_record as DB  # noqa: E402
import paths  # noqa: E402
import review_page  # noqa: E402

OLD_R1, OLD_R2, NEW_R2 = b"old clip r1 " * 20, b"old clip r2", b"new clip r2 rev 2"


def item(aid, clip, history=()):
    return {"id": aid, "t": "00:00:01", "clip": clip, "text": "да", "speaker": "Участник", "t1": 1.0, "t2": 1.5,
            "question": "Как правильно?", "options": [{"label": "да", "decision": {}}],
            "history": [{"rev": 1, "clip": h} for h in history]}


def migrated(root):
    """Старая папка пакета (рядом со старой стенограммой) и manifest перенесённой записи; новое место записи —
    путь, по которому её откроет страница. Сам пакет в базе создаёт `new_pack` (нужна база папки данных)."""
    old_json = root / "Старая папка (1)" / "встреча.v2.transcript.json"
    old = old_json.with_name("встреча.v2.review")
    (old / "clips").mkdir(parents=True)
    (old / "clips" / "r1.mp3").write_bytes(OLD_R1)
    (old / "clips" / "r2.mp3").write_bytes(OLD_R2)
    (old / "clips" / "r2.r2.mp3").write_bytes(b"old folder copy must not win")
    (old / "clips" / "extra.mp3").write_bytes(b"not in manifest")
    (old / "clips" / "note.txt").write_bytes(b"not mp3")
    (old / "secret.mp3").write_bytes(b"outside clips")
    try:                                 # ссылка из clips наружу: путь без «..», но файл вне clips
        import _winapi
        _winapi.CreateJunction(str(old), str(old / "clips" / "link"))
    except (ImportError, OSError):
        pass
    new_json = root / "Новая папка" / "v4" / "встреча.v2.transcript.json"
    manifest = {"version": "v1", "audio": "встреча.mp3", "legacy_job_json": str(old_json), "clips_dir": "clips",
                "items": [item("r1", "clips/r1.mp3"), item("r2", "clips/r2.r2.mp3", ["clips/r2.mp3"]),
                          item("r3", "clips/r3.mp3"), item("r4", "clips/note.txt"),
                          item("r5", "clips/../secret.mp3"), item("r6", "clips/x/../r1.mp3"),
                          item("r7", "clips/link/secret.mp3")]}
    return new_json, manifest


def new_pack(root, manifest):
    """Запись и пакет перенесённой записи в базе (папка данных — та, с которой стартует страница): пакет — в базе,
    рядом лежит только новый клип."""
    folder = root / "Новая папка" / "v4"
    folder.mkdir(parents=True)
    review = [{"id": it["id"], "t": it["t1"], "t1": it["t1"], "t2": it["t2"], "speaker": None, "text": "да",
               "status": "open", "reasons": ["asr"]} for it in manifest["items"]]
    jp, _, _ = DB.new_record(None, dict(DB.EMPTY, review=review), folder, "встреча.v2")
    DB.set_pack(jp, manifest)
    new = review_page.P.pack_dir(jp)
    (new / "clips").mkdir(parents=True)
    (new / "clips" / "r2.r2.mp3").write_bytes(NEW_R2)
    return jp


class LegacyClipsHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="review_page_clips_")
        root = Path(cls.tmp.name)
        _, manifest = migrated(root)
        cls.status = root / "status.json"
        data, temp = root / "data", root / "temp"
        data.mkdir()
        temp.mkdir()
        cls.db_patch = mock.patch.object(paths, "STATE_DB", data / "state.sqlite3")
        cls.db_patch.start()
        cls.addClassCleanup(cls.db_patch.stop)              # снимется и при сбое подготовки ниже
        jp = new_pack(root, manifest)
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=str(temp), TMP=str(temp),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        cls.proc = subprocess.Popen([sys.executable, "-B", str(PROJECT / "review_page.py"), str(jp), "--status",
                                     str(cls.status), "--port", "19380"], cwd=str(PROJECT), env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if cls.status.exists():
                try:
                    url = json.loads(cls.status.read_text(encoding="utf-8")).get("url")
                    if url:
                        cls.url = urlsplit(url)
                        return
                except (OSError, ValueError):
                    pass
            if cls.proc.poll() is not None:
                break
            time.sleep(0.1)
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()
        raise RuntimeError("тестовая страница не запустилась")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.url.port, timeout=10)
        try:
            conn.request("GET", self.url.path + path, headers=headers or {})
            r = conn.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        finally:
            conn.close()

    def test_old_card_clip_comes_from_the_previous_pack_folder(self):
        code, body, headers = self.get("clips/r1.mp3")
        self.assertEqual((code, body), (200, OLD_R1))
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.get("clips/r2.mp3")[:2], (200, OLD_R2), "клип прежней редакции (history)")

    def test_new_pack_folder_wins(self):
        self.assertEqual(self.get("clips/r2.r2.mp3")[:2], (200, NEW_R2))

    def test_only_listed_mp3_inside_the_old_clips_folder(self):
        for path in ("clips/extra.mp3",           # файл есть, но карточки с ним нет
                     "clips/r3.mp3",              # карточка есть, файла нет нигде
                     "clips/note.txt",            # в manifest, но не mp3
                     "clips/../secret.mp3",       # в manifest, но выходит из clips
                     "clips/%2e%2e/secret.mp3",
                     "clips/x/../r1.mp3",         # в manifest, «..» внутри clips — тоже нет
                     "clips/link/secret.mp3",     # через ссылку наружу (если её удалось создать)
                     "clips%5cr1.mp3",
                     "answers.json"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)

    def test_range_gives_part_of_the_clip(self):
        n = len(OLD_R1)
        code, body, headers = self.get("clips/r1.mp3", {"Range": "bytes=2-5"})
        self.assertEqual((code, body, headers["Content-Range"]), (206, OLD_R1[2:6], f"bytes 2-5/{n}"))
        self.assertEqual(headers["Content-Length"], "4")
        code, body, headers = self.get("clips/r1.mp3", {"Range": "bytes=-3"})
        self.assertEqual((code, body, headers["Content-Range"]), (206, OLD_R1[-3:], f"bytes {n - 3}-{n - 1}/{n}"))
        code, body, headers = self.get("clips/r1.mp3", {"Range": "bytes=10-"})
        self.assertEqual((code, body), (206, OLD_R1[10:]))
        code, body, headers = self.get("clips/r2.r2.mp3", {"Range": "bytes=0-"})
        self.assertEqual((code, body, headers["Content-Range"]), (206, NEW_R2, f"bytes 0-{len(NEW_R2) - 1}/{len(NEW_R2)}"))
        code, body, headers = self.get("clips/r1.mp3", {"Range": f"bytes={n}-"})
        self.assertEqual((code, body, headers["Content-Range"]), (416, b"", f"bytes */{n}"))
        for odd in ("bytes=5-2", "bytes=0-1,4-5", "items=0-1", "bytes=-"):
            with self.subTest(range=odd):
                self.assertEqual(self.get("clips/r1.mp3", {"Range": odd})[:2], (200, OLD_R1))


class LegacyClipRules(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="review_page_clips_unit_")
        self.addCleanup(tmp.cleanup)
        self.jp, self.manifest = migrated(Path(tmp.name))

    def clip(self, rel, manifest=None):
        with mock.patch.object(review_page.P, "manifest", return_value=self.manifest if manifest is None else manifest):
            return review_page.legacy_clip(self.jp, rel)

    def test_listed_old_clip(self):
        self.assertEqual(self.clip("clips/r1.mp3").read_bytes(), OLD_R1)

    def test_no_legacy_job_json_no_fallback(self):
        """Запись базы, созданная не переносом, и файловый пакет: прежнее поведение — 404."""
        self.assertIsNone(self.clip("clips/r1.mp3", dict(self.manifest, legacy_job_json=None)))
        self.assertIsNone(self.clip("clips/r1.mp3", {k: v for k, v in self.manifest.items() if k != "legacy_job_json"}))
        self.assertIsNone(self.clip("clips/r1.mp3", {}))

    def test_old_folder_gone(self):
        shutil.rmtree(Path(self.manifest["legacy_job_json"]).with_name("встреча.v2.review"))
        self.assertIsNone(self.clip("clips/r1.mp3"))

    def test_refusals(self):
        for rel in ("clips/extra.mp3", "clips/note.txt", "clips/../secret.mp3", "clips/%2E%2E/secret.mp3",
                    "clips\\r1.mp3", "/clips/r1.mp3", "r1.mp3", "clips/r3.mp3",
                    "clips/x/../r1.mp3"):         # «..» запрещено, даже если путь остаётся внутри clips
            with self.subTest(rel=rel):
                self.assertIsNone(self.clip(rel))

    def test_link_out_of_clips_is_refused(self):
        """Путь без «..», но через ссылку (junction) ведёт из clips наружу: проверка после resolve()."""
        link = Path(self.manifest["legacy_job_json"]).with_name("встреча.v2.review") / "clips" / "link"
        if not (link / "secret.mp3").is_file():
            self.skipTest("ссылку (junction) создать не удалось")
        self.assertIsNone(self.clip("clips/link/secret.mp3"))

    def test_byte_range(self):
        cases = {None: None, "": None, "bytes=0-": (0, 9), "bytes=2-4": (2, 4), "bytes=8-100": (8, 9),
                 "bytes=-3": (7, 9), "bytes=-30": (0, 9), "bytes=10-": False, "bytes=-0": False,
                 "bytes=5-2": None, "bytes=0-1,3-4": None, "bytes=-": None, "items=0-1": None,
                 "bytes=" + "9" * 16 + "-": None}
        for header, want in cases.items():
            with self.subTest(header=header):
                self.assertEqual(review_page.byte_range(header, 10), want)
        self.assertIs(review_page.byte_range("bytes=0-", 0), False)


class RecutAfterRestore(unittest.TestCase):
    """П2-10 (пробная установка ПР-2, 08.12): после восстановления базы в новые корни у пакета нет клипов, а прежней
    папки может не быть. Клип режется заново из аудио записи по её месту аудио; нет аудио — карточка говорит
    словами, что звука нет и что делать."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="review_page_recut_")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        folder = root / "audio2"
        folder.mkdir()
        words = [{"word_id": "w1", "w": "думаю", "s": 4.0, "e": 5.2}]
        data = dict(DB.EMPTY, segments=[{"start": 4.0, "end": 5.2, "speaker": "Анна", "text": "думаю",
                                         "words": words}],
                    review=[{"id": "r1", "t": 4.0, "t1": 4.0, "t2": 4.5, "speaker": None, "text": "",
                             "status": "open", "reasons": ["asr"]}])
        self.jp, _, _ = DB.new_record(self, data, folder, "встреча")
        self.audio = folder / "встреча.wav"
        self.rel = "clips/b1/0.mp3"
        self.item = dict(item("r1", self.rel), t1=4.0, t2=4.5, clip_t1=3.5, clip_t2=4.0)
        self.old_json = root / "audio" / "встреча.transcript.json"
        self.manifest = {"version": "v1", "job_json": str(self.old_json), "audio": "встреча.wav",
                         "audio_sha256": hashlib.sha256(self.audio.read_bytes()).hexdigest(),
                         "clips_dir": "clips/b1", "items": [self.item]}
        DB.set_pack(self.jp, self.manifest)
        self.pd = review_page.P.pack_dir(self.jp)
        self.calls = []

    def ffmpeg(self, args, **_kw):
        self.calls.append(args)
        Path(args[-1]).write_bytes(b"recut " + args[args.index("-ss") + 1].encode() + b"-" +
                                   args[args.index("-to") + 1].encode())

    def recut(self, rel=None, run=None):
        with mock.patch.object(review_page.shutil, "which", return_value="ffmpeg"), \
                mock.patch.object(review_page.subprocess, "run", side_effect=run or self.ffmpeg):
            return review_page.recut_clip(self.jp, rel or self.rel)

    def test_clip_is_recut_from_the_audio_at_its_new_place(self):
        f = self.recut()
        self.assertEqual(f, (self.pd / self.rel).resolve())
        # пакет до П2-9 (без clip_len): начало — то же, что у прежнего клипа (t1 − clip_t1), конец — конец слова
        # места и прежний запас после него
        self.assertEqual(f.read_bytes(), f"recut 0.50-{5.2 + review_page.LEGACY_PAD_AFTER:.2f}".encode())
        self.assertEqual(self.calls[0][self.calls[0].index("-i") + 1], str(self.audio))
        self.assertEqual([p.name for p in f.parent.iterdir()], ["0.mp3"])     # временный файл не остался
        self.assertEqual(self.recut(), f)
        self.assertEqual(len(self.calls), 1, "готовый клип второй раз не режется")

    def test_clip_length_of_the_card_is_used_when_present(self):
        """П2-9: клип режется заново той же длины (clip_len): запас по причинам места и общий звук соседей."""
        DB.set_pack(self.jp, dict(self.manifest, items=[dict(self.item, clip_len=9.0)]))
        self.assertEqual(self.recut().read_bytes(), b"recut 0.50-9.50")

    def test_pack_whose_clips_were_dropped_here_is_not_recut(self):
        """Клипы удалены на этом же месте (apply_answers drop_audio) — заново не режутся."""
        DB.set_pack(self.jp, dict(self.manifest, job_json=str(self.jp)))
        self.assertIsNone(self.recut())
        self.assertEqual(self.calls, [])

    def test_refusals(self):
        for rel in ("clips/b1/1.mp3", "clips/../b1/0.mp3", "clips\\b1\\0.mp3", "answers.json"):
            with self.subTest(rel=rel):
                self.assertIsNone(self.recut(rel))
        self.assertEqual(self.calls, [])

    def test_failed_cut_leaves_nothing(self):
        def fail(args, **_kw):
            Path(args[-1]).write_bytes(b"half")
            raise subprocess.CalledProcessError(1, args)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(self.recut(run=fail))
        self.assertEqual(list((self.pd / "clips").rglob("*")), [Path(self.pd / "clips" / "b1")])

    def test_no_audio_no_recut_and_the_card_says_why(self):
        self.assertEqual(review_page.clip_notes(self.jp, review_pack_manifest(self.jp)), {})
        self.audio.unlink()
        self.assertIsNone(self.recut())
        notes = review_page.clip_notes(self.jp, review_pack_manifest(self.jp))
        self.assertEqual(list(notes), ["r1"])
        self.assertIn("Звука этого места нет", notes["r1"])
        self.assertIn(str(self.audio), notes["r1"])
        self.assertIn("Положите запись туда под прежним именем", notes["r1"])

    def test_note_only_for_cards_whose_clip_is_absent(self):
        self.audio.unlink()
        (self.pd / "clips" / "b1").mkdir(parents=True)
        (self.pd / self.rel).write_bytes(b"clip")
        self.assertEqual(review_page.clip_notes(self.jp, review_pack_manifest(self.jp)), {})

    def test_other_recording_under_the_same_name_is_not_cut(self):
        """T368-3: по месту аудио — другая запись (хэш не совпал с отпечатком пакета): чужой звук не режется,
        карточка говорит, что запись не та и что делать."""
        self.audio.write_bytes(b"another recording")
        self.assertIsNone(self.recut())
        self.assertEqual(self.calls, [])
        note = review_page.clip_notes(self.jp, review_pack_manifest(self.jp))["r1"]
        self.assertIn("не та запись, по которой собраны карточки", note)
        self.assertIn("Положите на это место исходную запись", note)

    def no_fingerprint(self):
        """manifest и запись без отпечатка аудио."""
        man = dict(review_pack_manifest(self.jp), audio_sha256=None)
        return mock.patch.object(review_page.P, "manifest", return_value=man),             mock.patch("transcript.load", return_value={"file": str(self.audio), "segments": []})

    def test_no_fingerprint_no_cut_and_no_promise(self):
        """O368-3: сверить запись не с чем — не режется, и надпись честно говорит, что звук не восстановится."""
        p1, p2 = self.no_fingerprint()
        with p1, p2:
            self.assertIsNone(self.recut())
            note = review_page.clip_notes(self.jp, review_page.P.manifest(self.jp))["r1"]
        self.assertEqual(self.calls, [])
        self.assertIn("нет отпечатка", note)
        self.assertNotIn("появится", note)

    def test_unreadable_audio_is_said_and_not_cached(self):
        """O368-3: файл записи не прочитался — своя надпись; итог не кэшируется: прочитался потом — режется."""
        review_page._DIGESTS.clear()
        with mock.patch("runinfo.sha256_file", return_value=None):
            self.assertIsNone(self.recut())
            note = review_page.clip_notes(self.jp, review_pack_manifest(self.jp))["r1"]
        self.assertIn("не удалось прочитать", note)
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.recut())

    def test_pack_built_here_gets_no_promise(self):
        """O368-4: пакет собран здесь (клипы удалены drop_audio), записи нет — нарезки не будет, надписи
        «звук появится» тоже нет."""
        DB.set_pack(self.jp, dict(self.manifest, job_json=str(self.jp)))
        self.audio.unlink()
        self.assertEqual(review_page.clip_notes(self.jp, review_pack_manifest(self.jp)), {})

    def test_page_manifest_survives_a_failed_note(self):
        """O368-6: сбой при сборке надписей — manifest.json всё равно отдаётся, без пометок."""
        self.audio.unlink()
        self.assertIn("clip_missing", review_page.page_manifest(self.jp)["items"][0])
        with mock.patch.object(review_page, "clip_notes", side_effect=RuntimeError("сбой")),                 contextlib.redirect_stderr(io.StringIO()):
            man = review_page.page_manifest(self.jp)
        self.assertNotIn("clip_missing", man["items"][0])
        self.assertEqual(man["items"][0]["clip"], self.rel)

    def test_clip_of_the_build_place_is_played_without_recut(self):
        """T368-2: восстановление (job_json другой, legacy_job_json нет): готовый клип прежней папки пакета
        отдаётся как есть, даже если записи на новом месте нет; нарезка не нужна, надписи нет."""
        old = review_page.P.pack_dir(self.old_json) / "clips" / "b1"
        old.mkdir(parents=True)
        (old / "0.mp3").write_bytes(b"old clip")
        self.audio.unlink()
        self.assertEqual(review_page.legacy_clip(self.jp, self.rel).read_bytes(), b"old clip")
        self.assertEqual(review_page.clip_notes(self.jp, review_pack_manifest(self.jp)), {})

    def test_clips_link_out_of_the_pack_is_refused(self):
        """T368-4: сама папка clips — ссылка (junction) наружу: новый клип туда не пишется."""
        outside = Path(self.audio).parent / "outside"
        outside.mkdir()
        self.pd.mkdir(parents=True, exist_ok=True)
        try:
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.pd / "clips"))
        except (ImportError, OSError):
            try:
                os.symlink(outside, self.pd / "clips", target_is_directory=True)
            except OSError:
                self.skipTest("ссылку на папку создать не удалось")
        self.assertIsNone(self.recut())
        self.assertEqual(self.calls, [])
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "нужен ffmpeg")
    def test_real_ffmpeg_recut(self):
        subprocess.run([shutil.which("ffmpeg"), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=8", str(self.audio)], check=True)
        DB.set_pack(self.jp, dict(self.manifest, audio_sha256=hashlib.sha256(self.audio.read_bytes()).hexdigest()))
        f = review_page.recut_clip(self.jp, self.rel)
        self.assertTrue(f and f.stat().st_size > 1000, f)


def review_pack_manifest(jp):
    return review_page.P.manifest(jp)


class ClipErrorOnPage(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
    def test_missing_audio_note_replaces_the_player(self):
        """П2-10: clip_missing от программы — вместо плеера надпись программы; кнопок прослушивания нет."""
        html = (PROJECT / "cards.html").read_text(encoding="utf-8")
        self.assertIn("!it.clip_missing && !clipFailed.has(listenKey)", html)
        consts = "\n".join(line for line in html.splitlines()
                           if line.strip().startswith(("const CLIP_FAILED", "const clipFailed", "const clipFailedNote")))
        start = "    const listenKey = `${it.id}#${revOf(it)}`;\n"
        block = start + html.split(start, 1)[1].split("      c.append(au);\n    }\n", 1)[0] + "      c.append(au);\n    }\n"
        script = r"""
          const document = {createElement: tag => ({tag, addEventListener() {}})};
          const c = {children: [], append(x) { this.children.push(x); }};
          const man = {}, it = {id: "r1", clip: "clips/r1.mp3", clip_missing: "Звука этого места нет: …"};
          const sendInteraction = () => {}, trackPlayed = () => {}, revOf = () => 1, render = () => {};
        """ + consts + block + r"""
          if (c.children.length !== 1 || c.children[0].tag !== "p" || c.children[0].textContent !== it.clip_missing)
            throw Error("вместо надписи программы — плеер или другой текст");
        """
        result = subprocess.run([shutil.which("node")], input="(() => {" + script + "})();", capture_output=True,
                                text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)


    @unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
    def test_failed_clip_is_replaced_by_a_note(self):
        """Ошибка загрузки звука: вместо молча посеревшего плеера на карточке надпись (cards.html); карточка
        рисуется заново без кнопок прослушивания (шаг А: canHear после ошибки звука), повторно — сразу надпись."""
        html = (PROJECT / "cards.html").read_text(encoding="utf-8")
        consts = "\n".join(line for line in html.splitlines()
                           if line.strip().startswith(("const CLIP_FAILED", "const clipFailed", "const clipFailedNote")))
        start = "    const listenKey = `${it.id}#${revOf(it)}`;\n"
        block = start + html.split(start, 1)[1].split("      c.append(au);\n    }\n", 1)[0] + "      c.append(au);\n    }\n"
        script = r"""
          const made = [];
          const document = {createElement: tag => { const el = {tag, handlers: {}, addEventListener(t, f) {
            (this.handlers[t] = this.handlers[t] || []).push(f); }, replaceWith(x) { this.replacedBy = x; }};
            made.push(el); return el; }};
          const c = {children: [], append(x) { this.children.push(x); }};
          const man = {}, it = {id: "r1", clip: "clips/r1.mp3"};
          const sendInteraction = () => {}, trackPlayed = () => {}, revOf = () => 1;
          let rendered = 0; const render = () => rendered++;
        """ + consts + block + r"""
          const au = c.children[0];
          if (au.tag !== "audio" || au.src !== "clips/r1.mp3") throw Error("плеера нет");
          if (!au.handlers.error) throw Error("нет обработчика error");
          au.handlers.error.forEach(f => f());
          if (!au.replacedBy || au.replacedBy.textContent !== CLIP_FAILED) throw Error("надписи нет");
          if (!CLIP_FAILED.includes("не загрузился")) throw Error("текст надписи");
          if (!clipFailed.has("r1#1") || rendered !== 1) throw Error("карточка не перерисована без звука");
          c.children.length = 0;
          (() => {""" + block + r"""})();
          if (c.children.length !== 1 || c.children[0].tag !== "p" || c.children[0].textContent !== CLIP_FAILED)
            throw Error("повторная отрисовка показывает плеер");
        """
        result = subprocess.run([shutil.which("node")], input="(() => {" + script + "})();", capture_output=True,
                                text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
