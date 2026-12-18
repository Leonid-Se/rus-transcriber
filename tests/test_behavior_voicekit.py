"""Помощник голосов эталонных сценариев (`tests/behavior/voicekit.py`): профиль группы в песочнице, `FakeEmbedder`,
запуск настоящего `worker.main` с подменой разметки, звука и моделей. Проверяется сам помощник и то, что через
него видно поведение голосов, на котором стоят сценарии S02, S08, S10, S14 (план правил кодом, Б.4).

Все данные синтетические; модели, ffmpeg и сеть не нужны. В процессе тестов модуль программу не импортирует и
окружение не меняет: каждый тест с `@sandboxed.in_sandbox` выполняется в отдельном процессе новой песочницы, где
папка данных, TEMP/TMP и рабочий каталог заданы до первого импорта программы (`tests/behavior/sandboxed.py`;
T296-5…7). Песочница удаляется после процесса."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "behavior"))

import sandboxed  # noqa: E402 — программу не импортирует
from sandboxed import in_sandbox  # noqa: E402

if sandboxed.inside():                      # программа — только в процессе песочницы
    # значение уже задал `sandboxed.spawn`; запись — для стража изоляции импорта (№291). setdefault неверное
    # значение не перезапишет: тогда `World` откажет, а не тест молча починит окружение процесса песочницы
    os.environ.setdefault("RUS_TRANSCRIBER_DATA", str(sandboxed.root() / "data"))
    import numpy as np

    import kit
    import paths
    import voicekit as V
    T = V.Turn

G = ("--group", "g")


def tree(folder):
    """{путь: (размер, mtime)} файлов и папок под `folder`."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for name in dirnames + filenames:
            try:
                st = os.stat(Path(dirpath, name))
            except FileNotFoundError:                     # удалён, пока обходили: тоже изменение
                out[str(Path(dirpath, name))] = None
                continue
            out[str(Path(dirpath, name))] = (st.st_size if name in filenames else 0, st.st_mtime_ns)
    return out


def program_modules():
    """Загруженные модули программы (файлы корня проекта)."""
    return sorted(name for name, mod in list(sys.modules.items())
                  if getattr(mod, "__file__", None) and Path(mod.__file__).resolve().parent == sandboxed.PROJECT)


def sample_scenario():
    """Образец эталона голосов для `sandboxed.call`: строится в процессе песочницы, назад — текст с метками путей."""
    ctx = kit.Ctx("sample")
    try:
        w = V.World(ctx)
        w.vocab({"Анна": "f", "Борис": "m"})
        run = w.run(w.recording("meet", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01")]),
                    "--names", "Анна,Борис", *G)
        g = kit.Golden("SX", "образец", human=True)
        g.roots.append(sandboxed.root())
        g.line(f"стенограмма: {run.jp}")
        g.line("\n".join(line.split(":")[0] for line in V.speakers_line(run)))
        return g.text()
    finally:
        ctx.close()


class VoiceKitTests(unittest.TestCase):
    maxDiff = None

    def test_call_returns_scenario_text_from_sandbox_process(self):
        """`sandboxed.call` — путь эталонов S02, S08, S10, S14: текст из процесса песочницы, пути — метками."""
        text = sandboxed.call(__file__, "sample_scenario")
        self.assertTrue(text.startswith("# SX — образец [Ч]\nстенограмма: <папка>"), text)
        self.assertNotIn("rt-voicekit-", text)
        self.assertEqual(len(text.strip().splitlines()), 4, text)  # заголовок, путь, две реплики

    def setUp(self):
        if not sandboxed.inside():
            return                                        # процесс тестов: тело — в процессе песочницы
        self.ctx = kit.Ctx("voicekit")
        self.addCleanup(self.ctx.close)
        self.world = V.World(self.ctx)

    def two_people(self):
        w = self.world
        w.vocab({"Анна": "f", "Борис": "m"})
        return w.recording("meet", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01"),
                                    T(16.5, 22.0, "Анна", "SPEAKER_00")])

    @in_sandbox
    def test_profile_is_written_inside_sandbox_and_passes_program_check(self):
        path = self.world.profile({"Анна": [("Анна", 40, "old1")], "Борис": [("Борис", 25, "old1")]})
        self.assertTrue(Path(path).is_relative_to(self.world.data))
        self.assertEqual(self.world.profile_lines(), [
            "Анна: из old1 — авто 40.0 с, человек 0.0 с; голос Анна 1.00",
            "Борис: из old1 — авто 25.0 с, человек 0.0 с; голос Борис 1.00",
            "полнота: Анна 40.0 с / 1 зап.; Борис 25.0 с / 1 зап.",
            "резервных копий: 0"])

    def test_world_only_in_sandbox_process(self):
        """Вне процесса песочницы `World` отказывает, а не пишет в папку данных процесса."""
        code = ("import kit, voicekit as V\n"
                "try:\n    V.World(kit.Ctx('outside'))\nexcept AssertionError as ex:\n    print('отказ:', ex)\n")
        status, output, _ = sandboxed.spawn(code, mark=False)
        self.assertEqual(status, 0, output[-3000:])
        self.assertIn("отказ: не процесс песочницы", output)
        sandboxed.run_test(self, "_world_checks_its_paths")

    def _world_checks_its_paths(self):
        from unittest import mock
        with mock.patch.object(paths, "DATA_DIR", self.world.temp / "other"):
            with self.assertRaisesRegex(AssertionError, "папка данных процесса"):
                V.World(self.ctx)
        with mock.patch.object(tempfile, "tempdir", str(self.world.data)):
            with self.assertRaisesRegex(AssertionError, "временная папка процесса"):
                V.World(self.ctx)

    @in_sandbox
    def test_similar_voice_has_given_similarity(self):
        w = self.world
        self.assertAlmostEqual(float(w.voice("Анна") @ w.voice("Тёзка", like="Анна", sim=0.6)), 0.6, places=6)
        self.assertAlmostEqual(float(w.voice("Анна") @ w.voice("Борис")), 0.0, places=6)

    @in_sandbox
    def test_similar_voice_created_before_its_original(self):
        """T296-2: «Тёзка» раньше «Анны» — у каждого своя координата, сходство заданное."""
        w = self.world
        twin = w.voice("Тёзка", like="Анна", sim=0.6)
        self.assertAlmostEqual(float(twin @ w.voice("Анна")), 0.6, places=6)
        self.assertAlmostEqual(float(w.voice("Тёзка") @ w.voice("Тёзка")), 1.0, places=6)
        with self.assertRaises(ValueError):
            w.voice("Тёзка", like="Анна", sim=0.9)             # голос уже задан с другим сходством
        with self.assertRaises(ValueError):
            w.voice("Вика", like="Анна")                       # сходство не названо

    def test_importing_module_loads_no_program_and_keeps_environment(self):
        """T296-5: загрузка модуля в процессе тестов не импортирует программу и не меняет окружение — значит, не
        оставляет соседним тестам путей к своей папке."""
        code = (f"sys.path.insert(0, {str(sandboxed.TESTS)!r})\n"
                "import json, os\nbefore = dict(os.environ)\nimport test_behavior_voicekit as m\n"
                "print(json.dumps({'program': m.program_modules(), 'environment': dict(os.environ) == before}))\n")
        status, output, _ = sandboxed.spawn(code, mark=False)
        self.assertEqual(status, 0, output[-3000:])
        self.assertEqual(json.loads(output.strip().splitlines()[-1]), {"program": [], "environment": True})

    def test_sandbox_is_removed_after_success_and_kept_after_failure(self):
        """T296-8: после успешного процесса песочницы нет; после сбоя и таймаута она остаётся, путь — в сообщении."""
        status, output, _ = sandboxed.spawn("import sandboxed\nprint('песочница:', sandboxed.root())\n")
        self.assertEqual(status, 0, output)
        self.assertFalse(Path(output.split("песочница:", 1)[1].strip()).exists())
        status, output, _ = sandboxed.spawn("import sandboxed\nraise SystemExit(3)\n")
        self.assertEqual(status, 3, output)
        kept = Path(output.split(sandboxed.KEPT, 1)[1].strip())
        self.assertTrue((kept / "data").is_dir(), output)
        shutil.rmtree(kept)                                  # оставленную нарочным сбоем — убрать
        with self.assertRaisesRegex(AssertionError, "не закончился за 1 с") as caught:
            sandboxed.spawn("import time\ntime.sleep(30)\n", timeout=1)
        kept = Path(str(caught.exception).split(sandboxed.KEPT, 1)[1].strip())
        self.assertTrue(kept.is_dir(), caught.exception)
        shutil.rmtree(kept)

    def test_skip_in_sandbox_process_fails_the_test(self):
        """T296-9: пропуск в процессе песочницы снаружи — падение с причиной, а не зелёный тест."""
        with self.assertRaises(AssertionError) as caught:
            sandboxed.run_test(self, "_skips_inside")
        self.assertIn("пропуск в процессе песочницы", str(caught.exception))
        self.assertIn("нарочный пропуск", str(caught.exception))
        kept = Path(str(caught.exception).split(sandboxed.KEPT, 1)[1].strip())
        shutil.rmtree(kept)                                  # оставленную нарочным сбоем — убрать

    def _skips_inside(self):
        self.skipTest("нарочный пропуск")

    def test_nothing_is_written_outside_sandbox(self):
        """T296-1, T296-6, T296-7, T296-10: два прогона worker с автопополнением в процессе песочницы.
        Процесс тестов получает на время прогона свои пустые папку данных и TEMP (`outer`): всё, что процесс
        сценария мог бы записать мимо песочницы (унаследованные `RUS_TRANSCRIBER_DATA`, TEMP/TMP), попало бы туда.
        После успешного процесса там пусто: песочница, созданная в этом TEMP, удалена. Чужие процессы и другие
        группы в эти папки не пишут — сравнение не зависит от параллельных прогонов. Снимок — до первого импорта
        программы в процессе сценария (в процессе тестов программа не загружается)."""
        from unittest import mock
        outer = Path(tempfile.mkdtemp(prefix="rt-voicekit-outer-"))
        data, temp = outer / "data", outer / "temp"
        data.mkdir()
        temp.mkdir()
        env = {"RUS_TRANSCRIBER_DATA": str(data), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
        with mock.patch.dict(os.environ, env), mock.patch.object(tempfile, "tempdir", str(temp)):
            sandboxed.run_test(self, "_two_runs_with_learning")
        self.assertEqual((tree(data), tree(temp)), ({}, {}), f"запись мимо песочницы; папка оставлена: {outer}")
        shutil.rmtree(outer)                                # только после успеха (T296-8)

    def _two_runs_with_learning(self):
        import buildinfo
        import confirm
        import core
        w, box = self.world, sandboxed.root()
        for value in (paths.DATA_DIR, paths.BENCH, paths.CONFIG_FILE, paths.HYPOTHESES, core.JOBS, confirm.LOG,
                      Path(tempfile.gettempdir()), Path(os.environ["TEMP"]), Path(os.environ["TMP"]), Path.cwd()):
            self.assertTrue(Path(value).is_relative_to(box), value)
        w.vocab({"Анна": "f", "Борис": "m"})
        one = w.recording("one", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01")])
        V.confirm_names(w.run(one, "--names", "Анна,Борис", *G), {"Спикер 1": "Анна", "Спикер 2": "Борис"})
        two = w.recording("two", [T(0.5, 8.0, "Борис", "SPEAKER_00"), T(8.5, 16.0, "Анна", "SPEAKER_01")])
        self.assertEqual(w.run(two, "--names", "Анна,Борис", *G).quality["learned_from"], ["one.transcript.json"])
        self.assertTrue((w.data / "state.sqlite3").exists())
        self.assertTrue(w.profile_path().is_relative_to(w.data))
        # проект — папка установки: в клоне это сама копия, в установленной — корень над app (cache, runtime)
        program = buildinfo.installation_root(sandboxed.PROJECT)
        outside = sorted(f"{name}.{attr} = {value}" for name in program_modules()
                         for attr, value in list(vars(sys.modules[name]).items())
                         if isinstance(value, Path) and not value.is_relative_to(box)
                         and not value.resolve().is_relative_to(program))
        self.assertEqual(outside, [])                      # ни одного пути программы вне песочницы и проекта

    @in_sandbox
    def test_fake_embedder_mixes_voices_by_time(self):
        rec = self.two_people()
        emb = type("E", (V.FakeEmbedder,), {"world": self.world})(None)
        piece = rec.audio[int(2 * V.SR):]                      # кусок со смещением 2 с, как режет программа
        anna, mix, short, silence = emb.spans(piece, [(0.0, 4.0), (5.5, 7.0), (1.0, 1.2), (20.1, 20.9)])
        np.testing.assert_allclose(anna, self.world.voice("Анна"), atol=1e-6)
        self.assertAlmostEqual(float(mix @ self.world.voice("Анна")), float(mix @ self.world.voice("Борис")), 6)
        self.assertIsNone(short)                               # короче voices.MIN_EMB
        self.assertIsNone(silence)                             # 22,1–22,9 с: тишина после последней реплики
        with self.assertRaises(AssertionError):
            emb.spans(rec.audio.copy(), [(0.0, 2.0)])          # копия звука — не срез записи: помощник говорит

    @in_sandbox
    def test_profile_names_speakers_and_is_not_changed_without_confirmed_sources(self):
        rec = self.two_people()
        self.world.profile({"Анна": [("Анна", 40, "old1")], "Борис": [("Борис", 40, "old1")]})
        before = self.world.snapshot()
        run = self.world.run(rec, "--names", "Анна,Борис", *G)
        self.assertEqual([line.split(":")[0].split(" ", 1)[1] for line in V.speakers_line(run)],
                         ["Анна [Спикер 1]", "Борис [Спикер 2]", "Анна [Спикер 1]"])
        self.assertEqual(run.diarize, {"num_speakers": 0, "max_speakers": 3, "min_speakers": 2})
        self.assertEqual(run.quality["match"], {"Спикер 1": {"name": "Анна", "sim": 1.0},
                                                "Спикер 2": {"name": "Борис", "sim": 1.0}})
        self.assertEqual(self.world.changed(before), "нет")
        self.assertTrue(run.job.startswith("recording:"))

    @in_sandbox
    def test_unknown_voice_needs_ten_seconds_for_own_label_when_profiles_exist(self):
        """Регрессия №243 (порог опоры 3 с вместо 10 с при профилях) — основа S02."""
        w = self.world
        w.vocab({"Анна": "f", "Борис": "m"})
        w.profile({"Анна": [("Анна", 40, "old1")], "Борис": [("Борис", 40, "old1")]})
        speakers = {}
        for seconds in (5.0, 12.0):
            rec = w.recording(f"guest{int(seconds)}", [
                T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01"),
                T(16.5, 16.5 + seconds, "Гость", "SPEAKER_02")])
            run = w.run(rec, *G)
            speakers[seconds] = sorted({line.split(" ")[1] for line in V.speakers_line(run)})
        self.assertEqual(speakers[5.0], ["Анна", "Борис"])          # короткий гость — без своей опоры
        self.assertEqual(speakers[12.0], ["Анна", "Борис", "Спикер"])  # «Спикер 3»: своя опора от 10 с

    @in_sandbox
    def test_gender_evidence_takes_back_a_borrowed_name(self):
        """Гость, похожий на Анну (порог и отрыв пройдены), но говорящий о себе в мужском роде:
        имя снимается, остаётся метка разметки; человек подтверждает имя на экране."""
        w = self.world
        w.vocab({"Анна": "f"})
        w.profile({"Анна": [("Анна", 40, "old1")]})
        w.voice("Гость", like="Анна", sim=0.7)
        rec = w.recording("gender", [T(0.5, 8.0, "Анна", "SPEAKER_00", "я сказала это"),
                                     T(8.5, 14.5, "Гость", "SPEAKER_01", "я сказал я был")])
        run = w.run(rec, "--names", "Анна", *G)
        lines = V.speakers_line(run)
        self.assertTrue(any("Спикер 2 [Спикер 2]" in line for line in lines), lines)
        self.assertIn({"cluster": "Спикер 2", "name": "Анна", "gender": "m",
                       "evidence": ["сказал", "был"]}, run.quality.get("gender_conflict") or [])
        self.assertNotIn("Спикер 2", V.load(run.jp).get("speaker_names") or {})

    @in_sandbox
    def test_tiny_cluster_without_center_keeps_its_label(self):
        """У кластера короче 1,5 с нет центра: его слова не отдаются чужому имени, остаётся метка."""
        w = self.world
        w.vocab({"Анна": "f"})
        w.profile({"Анна": [("Анна", 40, "old1")]})
        rec = w.recording("tiny", [T(0.5, 8.0, "Анна", "SPEAKER_00", "здравствуйте все"),
                                   T(8.5, 9.2, "Гость", "SPEAKER_01", "я тут")])
        run = w.run(rec, "--names", "Анна", *G)
        lines = V.speakers_line(run)
        self.assertTrue(any("Спикер 2 [Спикер 2]" in line for line in lines), lines)
        self.assertIn("Спикер 2", run.quality.get("unanchored_clusters") or [])

    @in_sandbox
    def test_profile_learns_from_earlier_recording_with_confirmed_names(self):
        """Основа S10: автопополнение берёт прежнюю запись с подтверждёнными именами."""
        w = self.world
        w.vocab({"Анна": "f", "Борис": "m"})
        one = w.recording("one", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01")])
        first = w.run(one, "--names", "Анна,Борис", *G)
        self.assertEqual(w.profile_lines(), ["профиля нет"])
        data, unknown = V.confirm_names(first, {"Спикер 1": "Анна", "Спикер 2": "Борис"})
        self.assertEqual((data["speaker_names"], unknown), ({"Спикер 1": "Анна", "Спикер 2": "Борис"}, []))
        two = w.recording("two", [T(0.5, 8.0, "Борис", "SPEAKER_00"), T(8.5, 16.0, "Анна", "SPEAKER_01")])
        before = w.snapshot()
        second = w.run(two, "--names", "Анна,Борис", *G)
        self.assertEqual(w.changed(before), "да")
        self.assertEqual(second.quality["learned_from"], ["one.transcript.json"])
        self.assertEqual([line.split(";")[0] for line in w.profile_lines()[:2]],
                         ["Анна: из one — авто 11.1 с, человек 0 с", "Борис: из one — авто 11.1 с, человек 0 с"])
        self.assertEqual(second.quality["match"], {"Спикер 1": {"name": "Борис", "sim": 1.0},
                                                   "Спикер 2": {"name": "Анна", "sim": 1.0}})

    @in_sandbox
    def test_no_enroll_keeps_profile(self):
        """Основа S14 (галочка пополнения выключена): профиль не пишется."""
        w = self.world
        w.vocab({"Анна": "f", "Борис": "m"})
        one = w.recording("one", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01")])
        V.confirm_names(w.run(one, *G), {"Спикер 1": "Анна", "Спикер 2": "Борис"})
        two = w.recording("two", [T(0.5, 8.0, "Борис", "SPEAKER_00"), T(8.5, 16.0, "Анна", "SPEAKER_01")])
        run = w.run(two, "--no-enroll", *G)
        self.assertEqual(w.profile_lines(), ["профиля нет"])
        self.assertEqual(run.quality["voice_auto_learn"], {"enabled": False, "reason": "enroll_off"})

    @in_sandbox
    def test_launched_arguments_go_to_worker(self):
        """Основа S14: аргументы настоящего запуска (`core.start_transcription`) и границы числа голосов."""
        import core
        rec = self.two_people()
        argv, state = self.world.launched(core.start_transcription, str(rec.path), names="Анна, Борис",
                                          group=self.world.group)
        self.assertIn("--names", argv)
        self.assertEqual(argv[argv.index("--group") + 1], "g")      # группу передаёт запуск, а не помощник
        self.assertEqual(state["recording_context"]["actor_kind"], "model")
        run = self.world.run(rec, *argv)
        self.assertEqual(run.diarize, {"num_speakers": 0, "max_speakers": 3, "min_speakers": 2})
        self.assertEqual(run.group, "g")
        self.assertEqual(run.argv, argv)                              # помощник ничего не дописывает
        other = self.world.recording("other", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01")])
        bare = self.world.run(other, "--names", "Анна,Борис")      # без группы: worker выбирает её сам
        self.assertEqual(bare.argv, ["--names", "Анна,Борис"])     # помощник «--group» не дописал (T296-3)
        self.assertEqual(bare.group, "g")                          # единственная группа папки данных


if __name__ == "__main__":
    unittest.main()
