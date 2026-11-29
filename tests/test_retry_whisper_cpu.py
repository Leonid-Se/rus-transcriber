"""Повтор ошибочных фрагментов третьей модели на CPU (worker._retry_whisper_on_cpu).

Исполнитель синтетический, модели не загружаются. Проверяется, что при сбое посреди повтора
ошибка дописывается только ещё не заменённым фрагментам, а уже успешно повторённые сохраняют
свой текст, состояние и сведения о попытках.
"""
import atexit
import copy
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if "paths" not in sys.modules:   # папка данных — временная ДО первого импорта программы
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-retry-cpu-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backends  # noqa: E402
import worker  # noqa: E402


class FakeStatus:
    def set(self, **kwargs):
        pass


class FakeCpu:
    """Возвращает по тексту на фрагмент; у фрагмента `bad_pos` диагностика без «attempts»."""

    def __init__(self, bad_pos=None, count_mismatch=False):
        self.bad_pos = bad_pos
        self.count_mismatch = count_mismatch

    def transcribe_texts(self, pieces, diagnostics=None, progress=None):
        texts = []
        for k, _ in enumerate(pieces):
            if k == self.bad_pos:
                diagnostics.append({"state": "ok"})
            else:
                diagnostics.append({"state": "ok", "attempts": [
                    {"result": "ok", "backend": "x", "batch": [k]}]})
            texts.append(f"повтор-{k}")
        if self.count_mismatch:
            texts.pop()
        return texts


def failed_diag():
    return {"state": "error", "attempts": [
        {"result": "error", "backend": "whisper-ov:GPU", "error_type": "RuntimeError"}]}


class RetryWhisperOnCpuTests(unittest.TestCase):
    def run_retry(self, cpu, failed_indices, size=4):
        texts = [f"исх-{i}" for i in range(size)]
        diag = [failed_diag() for _ in range(size)]
        before = copy.deepcopy(diag)
        pieces = [bytes([i]) for i in range(size)]
        worker._retry_whisper_on_cpu(failed_indices, texts, diag, pieces, "m", {}, FakeStatus(),
                                     lambda cfg: (cpu, None), lambda *a: None)
        return texts, diag, before

    def assert_untouched(self, texts, diag, before, i):
        self.assertEqual(texts[i], f"исх-{i}")
        self.assertEqual(diag[i], before[i])

    def assert_replaced(self, texts, diag, before, i, pos):
        self.assertEqual(texts[i], f"повтор-{pos}")
        self.assertEqual(diag[i]["state"], "ok")
        self.assertEqual(diag[i]["attempts"], before[i]["attempts"] + [
            {"result": "ok", "backend": "onnx-cpu:CPU", "batch": [[1, 2, 3][pos]]}])

    def assert_failed_once(self, diag, before, i, error_type):
        self.assertEqual(diag[i]["state"], "error")
        self.assertEqual(diag[i]["attempts"], before[i]["attempts"] + [
            {"result": "error", "backend": "onnx-cpu:CPU",
             "error_type": error_type, "fallback": True}])

    def test_all_replaced(self):
        texts, diag, before = self.run_retry(FakeCpu(), [1, 2, 3])
        self.assert_untouched(texts, diag, before, 0)
        for pos, i in enumerate([1, 2, 3]):
            self.assert_replaced(texts, diag, before, i, pos)

    def test_failure_on_second_position_keeps_first_replacement(self):
        texts, diag, before = self.run_retry(FakeCpu(bad_pos=1), [1, 2, 3])
        self.assert_untouched(texts, diag, before, 0)
        self.assert_replaced(texts, diag, before, 1, 0)
        for i in (2, 3):
            self.assertEqual(texts[i], f"исх-{i}")
            self.assert_failed_once(diag, before, i, "KeyError")

    def test_failure_on_third_position_keeps_two_replacements(self):
        texts, diag, before = self.run_retry(FakeCpu(bad_pos=2), [1, 2, 3])
        self.assert_untouched(texts, diag, before, 0)
        self.assert_replaced(texts, diag, before, 1, 0)
        self.assert_replaced(texts, diag, before, 2, 1)
        self.assertEqual(texts[3], "исх-3")
        self.assert_failed_once(diag, before, 3, "KeyError")

    def test_failure_before_loop_marks_every_fragment(self):
        texts, diag, before = self.run_retry(FakeCpu(count_mismatch=True), [1, 2, 3])
        self.assert_untouched(texts, diag, before, 0)
        for i in (1, 2, 3):
            self.assertEqual(texts[i], f"исх-{i}")
            self.assert_failed_once(diag, before, i, "ValueError")


class ScriptedCpu:
    """CPU-исполнитель с заданными результатами; `fail` — исключение из transcribe_texts."""

    def __init__(self, texts, diags, fail=None, copy_diags=True):
        self.texts, self.diags, self.fail, self.copy_diags = texts, diags, fail, copy_diags

    def transcribe_texts(self, pieces, diagnostics=None, progress=None):
        if self.fail is not None:
            raise self.fail
        diagnostics.extend(copy.deepcopy(self.diags) if self.copy_diags else self.diags)
        return list(self.texts)


def cpu_ok(k, batch=None):
    return {"state": "ok", "attempts": [{"result": "ok", "backend": "x", "batch": batch or [k]}]}


def error_added(error_type):
    return {"result": "error", "backend": "onnx-cpu:CPU", "error_type": error_type, "fallback": True}


class RetryWhisperOnCpuCoverageTests(unittest.TestCase):
    """Долг T261-3: границы повтора на CPU (синтетика, модели не загружаются)."""

    SIZE = 6
    SELECTED = [1, 3, 4]

    def run_retry(self, make_asr, failed=None, size=SIZE):
        failed = list(self.SELECTED if failed is None else failed)
        texts = [f"исх-{i}" for i in range(size)]
        diag = [failed_diag() for _ in range(size)]
        for i, rec in enumerate(diag):
            rec["index"] = i
        before = copy.deepcopy(diag)
        pieces = [bytes([i]) for i in range(size)]
        worker._retry_whisper_on_cpu(failed, texts, diag, pieces, "m", {}, FakeStatus(),
                                     make_asr, lambda *a: None)
        return texts, diag, before

    def assert_state(self, texts, diag, before, replaced=None, failed=None):
        """Сверяет ВСЕ фрагменты: replaced {i: (текст, state, добавленные попытки)},
        failed {i: тип ошибки}; остальные не изменились (текст, state, попытки, прочие поля)."""
        replaced, failed = replaced or {}, failed or {}
        self.assertEqual(len(texts), len(diag))
        for i in range(len(diag)):
            if i in replaced:
                text, state, added = replaced[i]
                self.assertEqual(texts[i], text, i)
                self.assertEqual(diag[i]["state"], state, i)
                self.assertEqual(diag[i]["attempts"], before[i]["attempts"] + added, i)
            else:
                self.assertEqual(texts[i], f"исх-{i}", i)
                want = copy.deepcopy(before[i])
                if i in failed:
                    want["attempts"].append(error_added(failed[i]))
                self.assertEqual(diag[i], want, i)
            self.assertEqual(diag[i]["index"], i)

    def replaced_ok(self, pos):
        return (f"повтор-{pos}", "ok",
                [{"result": "ok", "backend": "onnx-cpu:CPU", "batch": [self.SELECTED[pos]]}])

    # 1. сбой на каждой позиции выбранных индексов
    def test_failure_on_every_position_checks_all_fragments(self):
        for bad in range(len(self.SELECTED)):
            with self.subTest(bad_pos=bad):
                texts, diag, before = self.run_retry(lambda cfg, b=bad: (FakeCpu(bad_pos=b), None))
                replaced = {self.SELECTED[p]: self.replaced_ok(p) for p in range(bad)}
                failed = {i: "KeyError" for i in self.SELECTED[bad:]}
                self.assert_state(texts, diag, before, replaced, failed)

    # 2. ошибки создания, вызова, длины
    def test_make_asr_error_marks_each_selected_once(self):
        def boom(cfg):
            raise RuntimeError("нет CPU")
        texts, diag, before = self.run_retry(boom)
        self.assert_state(texts, diag, before, failed={i: "RuntimeError" for i in self.SELECTED})

    def test_transcribe_texts_error_marks_each_selected_once(self):
        cpu = ScriptedCpu([], [], fail=OSError("сбой"))
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        self.assert_state(texts, diag, before, failed={i: "OSError" for i in self.SELECTED})

    def test_texts_count_mismatch_alone(self):
        cpu = ScriptedCpu(["а", "б"], [cpu_ok(k) for k in range(3)])
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        self.assert_state(texts, diag, before, failed={i: "ValueError" for i in self.SELECTED})

    def test_diagnostics_count_mismatch_alone(self):
        cpu = ScriptedCpu(["а", "б", "в"], [cpu_ok(k) for k in range(2)])
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        self.assert_state(texts, diag, before, failed={i: "ValueError" for i in self.SELECTED})

    # 3. смешанный error и успех, затем сбой
    def test_mixed_error_and_ok_then_failure_does_not_touch_processed(self):
        err_attempts = [{"result": "error", "backend": "x", "batch": [0], "error_type": "E1"},
                        {"result": "ok", "backend": "x", "batch": [0]}]
        cpu = ScriptedCpu(["цпу-0", "цпу-1", "цпу-2"],
                          [{"state": "error", "attempts": err_attempts}, cpu_ok(1), {"state": "ok"}])
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        mapped = [{**a, "backend": "onnx-cpu:CPU", "batch": [1]} for a in err_attempts]
        self.assert_state(texts, diag, before,
                          replaced={1: ("цпу-0", "error", mapped),
                                    3: ("цпу-1", "ok", [{"result": "ok", "backend": "onnx-cpu:CPU",
                                                          "batch": [3]}])},
                          failed={4: "KeyError"})

    def test_mixed_without_failure_keeps_separate_results(self):
        cpu = ScriptedCpu(["цпу-0", "цпу-1", "цпу-2"],
                          [{"state": "error", "attempts": [{"result": "error", "batch": [0]}]},
                           cpu_ok(1), cpu_ok(2)])
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        self.assert_state(texts, diag, before, replaced={
            1: ("цпу-0", "error", [{"result": "error", "batch": [1], "backend": "onnx-cpu:CPU"}]),
            3: ("цпу-1", "ok", [{"result": "ok", "backend": "onnx-cpu:CPU", "batch": [3]}]),
            4: ("цпу-2", "ok", [{"result": "ok", "backend": "onnx-cpu:CPU", "batch": [4]}])})

    # 4. batch с несколькими позициями
    def test_multi_position_batch_is_translated_to_original_indices(self):
        a1 = {"result": "error", "backend": "x", "batch": [0, 2], "error_type": "T", "note": 1}
        a2 = {"result": "ok", "backend": "y", "batch": [1], "extra": "z"}
        a3 = {"result": "ok", "backend": "y", "batch": [2, 1, 0]}
        cpu_diags = [{"state": "ok", "attempts": [a1, a2]}, {"state": "ok", "attempts": [a2]},
                     {"state": "ok", "attempts": [a3]}]
        snapshot = copy.deepcopy(cpu_diags)
        cpu = ScriptedCpu(["а", "б", "в"], cpu_diags, copy_diags=False)   # те же объекты: порча была бы видна
        texts, diag, before = self.run_retry(lambda cfg: (cpu, None))
        self.assert_state(texts, diag, before, replaced={
            1: ("а", "ok", [{**a1, "backend": "onnx-cpu:CPU", "batch": [1, 4]},
                            {**a2, "backend": "onnx-cpu:CPU", "batch": [3]}]),
            3: ("б", "ok", [{**a2, "backend": "onnx-cpu:CPU", "batch": [3]}]),
            4: ("в", "ok", [{**a3, "backend": "onnx-cpu:CPU", "batch": [4, 3, 1]}])})
        self.assertEqual(cpu_diags, snapshot)   # попытки CPU не изменены: перевод batch идёт в копиях

    # 5. итог через whisper_pass
    def test_whisper_pass_words_and_capture_match_source_and_cpu_texts(self):
        class OvFake:
            name = "fake-ov"

            def transcribe_texts(self, pieces, progress=None, diagnostics=None):
                diagnostics.extend({"index": i, "state": s, "attempts": []}
                                   for i, s in enumerate(["ok", "error", "error"]))
                return ["альфа один", "бета два", "гамма три"]

        cpu = ScriptedCpu(["дельта пять", "эпсилон шесть"], [cpu_ok(0), {"state": "ok"}])
        plan = {"model": "onnx-community/whisper-large-v3-turbo", "mode": "doubt", "max_repeat": 3,
                "chunks": [{"a": k, "b": k + 1, "own": (k, k + 1)} for k in range(5)],
                "selected": [0, 2, 3], "pieces": [b"0", b"2", b"3"]}
        words = [{"w": "основа1", "s": 1.5}, {"w": "основа4", "s": 4.5}]
        quality, timing, capture = {"asr_diagnostics": {}, "asr_run": {"models": {}}}, {}, {}
        with patch.object(backends, "WhisperOV", lambda *a, **k: OvFake()):
            result = worker.whisper_pass(plan, words, {"asr_third_device": "GPU"}, FakeStatus(), quality,
                                         lambda cfg: (cpu, None), lambda lo, hi, name: None, timing, capture)
        # кусок 2 заменён повтором CPU; кусок 3 — сбой разбора, остался исходный текст
        self.assertEqual(result, ["альфа", "один", "основа1", "дельта", "пять", "гамма", "три", "основа4"])
        self.assertEqual([(c["chunk_index"], c["heard"], c["raw_text"], c["state"]) for c in capture["chunks"]],
                         [(0, True, "альфа один", "ok"), (1, False, None, None),
                          (2, True, "дельта пять", "ok"), (3, True, "гамма три", "error"),
                          (4, False, None, None)])
        recs = quality["asr_diagnostics"]["whisper"]["chunks"]
        self.assertEqual([r["state"] for r in recs], ["ok", "ok", "error"])
        self.assertEqual(recs[1]["attempts"], [{"result": "ok", "backend": "onnx-cpu:CPU", "batch": [1]}])
        self.assertEqual(recs[2]["attempts"], [error_added("KeyError")])
        self.assertNotIn("asr3_errors", quality)
    # onnx-cpu — уже сам CPU: повтор тем же движком не делается
    def test_whisper_pass_does_not_retry_when_first_engine_is_onnx_cpu(self):
        made = []

        class CpuFake:
            name = "fake-cpu"

            def transcribe_texts(self, pieces, progress=None, diagnostics=None):
                diagnostics.extend({"index": i, "state": s, "attempts": []}
                                   for i, s in enumerate(["ok", "error"]))
                return ["альфа один", "бета два"]

        def make_asr(cfg):
            made.append(cfg["asr_backend"])
            return CpuFake(), None

        plan = {"model": "onnx-community/whisper-large-v3-turbo", "mode": "all", "max_repeat": 3,
                "chunks": [{"a": k, "b": k + 1, "own": (k, k + 1)} for k in range(2)],
                "selected": [0, 1], "pieces": [b"0", b"1"]}
        quality, capture = {"asr_diagnostics": {}, "asr_run": {"models": {}}}, {}
        result = worker.whisper_pass(plan, [], {"asr_third_device": "CPU"}, FakeStatus(), quality,
                                     make_asr, lambda lo, hi, name: None, {}, capture)
        self.assertEqual(made, ["onnx-cpu"])        # второго создания CPU-исполнителя (повтора) не было
        self.assertEqual(result, ["альфа", "один", "бета", "два"])
        recs = quality["asr_diagnostics"]["whisper"]["chunks"]
        self.assertEqual([(r["state"], r["attempts"]) for r in recs], [("ok", []), ("error", [])])


if __name__ == "__main__":
    unittest.main()
