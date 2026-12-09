"""РАР-6.1, PR 17а: следующая порция карточек дописывается в открытый пакет.

`core.build_review_pack` при собранном пакете той же записи дописывает карточки (`review_pack.append_cards`):
version прежняя, pack_rev + 1, ответы, отметки применения, снимки отмены и события прежних карточек остаются.
Место, у которого карточка уже есть, — `skipped` «уже в пакете»; карточка с неприменимым ответом получает новую
редакцию (решение владельца В-6), противоречие дописывается само. Клипы режутся до замка во временные имена
и переименовываются под замком. Полная пересборка — только `rebuild=True` (с проверкой 17-Б). Пакет — до 200
карточек (В-5). Только при хранении записей в базе; в файловом режиме без rebuild — отказ. Данные синтетические.
"""
import atexit
import os
import shutil
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="rt-append17a-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:          # временная папка данных — до импорта программы
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP

import copy  # noqa: E402
import json  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import test_pause_buttons_short_answers as six  # noqa: E402
import db_record  # noqa: E402
from test_pause_buttons_short_answers import files  # noqa: E402

core = six.core
core_apply = six.core_apply
review_pack = six.review_pack
REPLACE = "Заменить на «тот»"


def first():
    return [q for q in six.questions() if q["id"] in ("r1", "r2")]


def second():
    return [q for q in six.questions() if q["id"] in ("r3", "r4")]


def ids(jp):
    return [i["id"] for i in review_pack.manifest(jp)["items"]]


def cut_file(_src, t1, _t2, out):
    """Резка клипа без ffmpeg, но с файлом: уборке временных клипов есть что убирать."""
    Path(out).write_bytes(b"clip")
    return t1


def parts(jp):
    root = review_pack.pack_dir(jp) / "clips"
    return sorted(p.name for p in root.rglob("*.part.mp3")) if root.exists() else []


class Base(six.Case):
    def append(self, jp, qs=None, **kw):
        with mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            return core.build_review_pack("demo", second() if qs is None else qs, **kw)


class Append(Base):
    def test_second_portion_keeps_version_answers_and_events(self):
        with files(qs=first()) as (jp, _md, version):
            self.save(jp, version, "r2", text="вон")
            review_pack.add_interaction_event(jp, "r2", version, "audio_play", "session-1")
            before = copy.deepcopy(review_pack.answers_state(jp))
            rep = self.append(jp)
            self.assertEqual((rep["version"], rep["pack_rev"], rep["written"]), (version, 1, True))
            self.assertEqual([r["id"] for r in rep["added"]], ["r3", "r4"])
            self.assertEqual(ids(jp), ["r1", "r2", "r3", "r4"])
            after = review_pack.answers_state(jp)
            self.assertEqual(after["answers"], before["answers"])
            self.assertEqual(after["interaction_events"], before["interaction_events"])
            self.assertEqual(review_pack.answer_states(jp)["r2"]["state"], "saved")
            self.assertEqual(parts(jp), [], "временные клипы остались")
            self.assertFalse([i["clip"] for i in review_pack.manifest(jp)["items"] if ".part." in (i["clip"] or "")])
            self.assertTrue(all(i.get("source_revision") is not None
                                for i in review_pack.manifest(jp)["items"][2:]))

    def test_applied_answer_survives_and_undo_works_after_append(self):
        with files(qs=[q for q in six.questions() if q["id"] == "r4"]) as (jp, md, version):
            self.press(jp, version, REPLACE, "r4")
            self.assertEqual(self.outcomes(self.apply(jp, md))["r4"]["outcome"], "applied")
            snaps = copy.deepcopy(review_pack.answers_state(jp).get("undo_snapshots"))
            self.append(jp, [q for q in six.questions() if q["id"] == "r2"])
            self.assertEqual(review_pack.answers_state(jp).get("undo_snapshots"), snaps)
            self.assertEqual(review_pack.answer_states(jp)["r4"]["state"], "applied")
            self.save(jp, version, "r4", kind="revert")
            self.assertEqual(self.outcomes(self.apply(jp, md))["r4"]["outcome"], "reverted")
            self.assertEqual(self.word(jp, "w5")["w"], "та")

    def test_card_already_in_pack_is_skipped(self):
        with files() as (jp, _md, version):
            self.press(jp, version, REPLACE, "r4")
            rep = self.append(jp)
            self.assertFalse(rep["written"])
            self.assertEqual({r["id"]: r["why"] for r in rep["skipped"]}, {"r3": "уже в пакете", "r4": "уже в пакете"})
            self.assertEqual(review_pack.answer_states(jp)["r4"]["state"], "saved")

    def test_card_with_unapplicable_answer_gets_a_new_revision(self):
        with files() as (jp, _md, version):
            self.press(jp, version, REPLACE, "r4")
            real = review_pack.answer_states_of

            def states(store, man, *a, **kw):
                out = real(store, man, *a, **kw)
                if "r4" in out:
                    out["r4"] = dict(out["r4"], state="not_found")
                return out

            qs = [dict(q, question="Проверьте ещё раз") for q in second() if q["id"] == "r4"]
            with mock.patch.object(review_pack, "answer_states_of", side_effect=states):
                rep = self.append(jp, qs)
            self.assertEqual(rep["replaced"], [{"id": "r4", "rev": 2, "clip": True}])
            item = review_pack.manifest(jp)["items"][ids(jp).index("r4")]
            self.assertEqual(item["history"][-1]["rev"], 1)
            self.assertEqual(item["history"][-1]["answer"]["option"], 1)
            self.assertRegex(item["clip"] or "", r"r4.r2(.[0-9a-f]+)?.mp3$", item)

    def test_old_listening_card_without_listen_fp_is_not_refreshed(self):
        """Старая карточка «модели расходятся» без listen_fp (до К-5) с неприменимым ответом: тот же вопрос —
        не новая редакция и не «уже в пакете»."""
        with files() as (jp, _md, version):
            store = review_pack.answers_state(jp)
            for item in store["manifest"]["items"]:
                item.pop("listen_fp", None) if item["id"] == "r3" else None
            review_pack._write_answers(jp, store)
            real = review_pack.answer_states_of
            with mock.patch.object(review_pack, "answer_states_of",
                                   side_effect=lambda s, m, *a, **k: {**real(s, m, *a, **k),
                                                                      "r3": {"state": "listen_mismatch", "card": 3}}):
                rep = self.append(jp, [q for q in six.questions() if q["id"] == "r3"])
            self.assertEqual((rep["unchanged"], rep["replaced"], rep["skipped"]), (["r3"], [], []))

    def test_pending_contradiction_is_appended_by_itself(self):
        """Противоречие r4 без карточки в пакете (так бывает при card: not_replaced, 13б) дописывается
        вместе с порцией, хотя агент его не назвал."""
        with files(qs=[q for q in six.questions() if q["id"] == "r4"]) as (jp, md, version):
            self.press(jp, version, REPLACE, "r4")
            core_apply.apply_answers(jp, md)
            core.edit_span_files(jp, md, 3.0, 3.0, "тут", by="human")
            store = review_pack.answers_state(jp)
            store["manifest"]["items"] = [i for i in store["manifest"]["items"] if i["id"] != "r4"]
            review_pack._write_answers(jp, store)
            rep = self.append(jp, [q for q in six.questions() if q["id"] == "r2"])
            self.assertEqual(sorted(r["id"] for r in rep["added"]), ["r2", "r4"])

    def test_limit_200(self):
        with files(qs=first()) as (jp, _md, _version):
            with mock.patch.object(review_pack, "APPEND_LIMIT", 3):
                rep = self.append(jp)
            self.assertEqual([r["id"] for r in rep["added"]], ["r3"])
            self.assertIn("пакет полон", rep["skipped"][0]["why"])
            self.assertEqual(rep["skipped"][0]["id"], "r4")
        self.assertEqual(review_pack.APPEND_LIMIT, 200)


class Races(Base):
    def test_answer_saved_while_clips_are_cut_is_kept(self):
        with files(qs=first()) as (jp, _md, version):
            saved = []

            def cut(_src, t1, _t2, _out):
                if not saved:
                    saved.append(self.save(jp, version, "r2", text="вон"))
                return t1

            with mock.patch.object(review_pack, "cut_clip", side_effect=cut):
                rep = self.append(jp)
            self.assertTrue(saved)
            self.assertTrue(rep["written"])
            self.assertEqual(review_pack.answer_states(jp)["r2"]["state"], "saved")

    def test_place_changed_while_clips_are_cut_is_skipped(self):
        with files(qs=first()) as (jp, _md, _version):
            real_card = review_pack._card
            calls = []

            def card(T, data, it, q, context):
                calls.append(it["id"])
                out = real_card(T, data, it, q, context)
                if it["id"] == "r4" and calls.count("r4") == 2 and out[0]:
                    out[0]["text"] = "изменилось"
                return out

            with mock.patch.object(review_pack, "_card", side_effect=card),                     mock.patch.object(review_pack, "cut_clip", side_effect=cut_file):
                rep = self.append(jp)
            self.assertEqual([r["id"] for r in rep["added"]], ["r3"])
            self.assertEqual(rep["skipped"], [{"id": "r4", "why": "место изменилось во время сборки, повторите порцию"}])
            self.assertEqual(parts(jp), [])

    def test_conflict_from_apply_retries_once(self):
        with files(qs=first()) as (jp, _md, _version):
            import storage
            real = review_pack._write_answers
            calls = []

            def write(path, state):
                calls.append(1)
                if len(calls) == 1:
                    raise storage.Conflict("stale review pack state")
                return real(path, state)

            with mock.patch.object(review_pack, "_write_answers", side_effect=write):
                rep = self.append(jp)
            self.assertEqual(len(calls), 2)
            self.assertTrue(rep["written"])
            self.assertEqual(ids(jp), ["r1", "r2", "r3", "r4"])

    def test_second_conflict_refuses_and_removes_own_temp_clips(self):
        with files(qs=first()) as (jp, _md, version):
            import storage
            with mock.patch.object(review_pack, "_write_answers", side_effect=storage.Conflict("x")),                     mock.patch.object(review_pack, "cut_clip", side_effect=cut_file):
                with self.assertRaises(core.CoreError) as caught:
                    self.append(jp)
            self.assertIn("повторите", str(caught.exception))
            self.assertEqual(parts(jp), [])
            self.assertEqual(ids(jp), ["r1", "r2"])
            self.assertFalse([p for p in (review_pack.pack_dir(jp) / "clips").rglob("r3.*")], "клип остался")

    def test_clip_is_cut_outside_the_answers_lock(self):
        depth, seen = [0], []
        real_lock = review_pack._answers_lock
        import contextlib

        @contextlib.contextmanager
        def lock(path):
            with real_lock(path):
                depth[0] += 1
                try:
                    yield
                finally:
                    depth[0] -= 1

        with files(qs=first()) as (jp, _md, _version):
            with mock.patch.object(review_pack, "_answers_lock", side_effect=lock), \
                    mock.patch.object(review_pack, "cut_clip",
                                      side_effect=lambda _s, t1, _t2, _o: seen.append(depth[0]) or t1):
                self.append(jp)
        self.assertEqual(seen, [0, 0])


class Risky(Base):
    """Самые рисковые проверки плана (приёмка №192)."""

    def test_two_concurrent_portions_lose_nothing(self):
        """Две порции одновременно: клипы режутся параллельно вне замка; обе дописаны, одно место — один раз,
        pack_rev и имена клипов не повторяются."""
        import threading
        with files(qs=first()) as (jp, _md, _version):
            barrier = threading.Barrier(2, timeout=20)

            def cut(_src, t1, _t2, out):
                Path(out).write_bytes(b"clip")
                try:
                    barrier.wait()          # обе порции режут одновременно
                except threading.BrokenBarrierError:
                    pass
                return t1

            reps, errors = [], []

            def run(qs):
                try:
                    reps.append(self.append(jp, qs))
                except Exception as ex:      # noqa: BLE001 — ошибка потока проверяется ниже
                    errors.append(ex)

            r3, r4 = ([q for q in six.questions() if q["id"] == rid] for rid in ("r3", "r4"))
            with mock.patch.object(review_pack, "cut_clip", side_effect=cut):
                threads = [threading.Thread(target=run, args=(qs,)) for qs in (r3 + r4, r4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(30)
            self.assertEqual(errors, [])
            man = review_pack.manifest(jp)
            self.assertEqual(sorted(ids(jp)), ["r1", "r2", "r3", "r4"])
            self.assertEqual(sorted(r["pack_rev"] for r in reps), [1, 2])
            self.assertEqual(man["pack_rev"], 2)
            clips = [i["clip"] for i in man["items"]]
            self.assertEqual(len(clips), len(set(clips)))
            for clip in clips[2:]:          # клипы порций (build в fixture режет без файлов)
                self.assertTrue((review_pack.pack_dir(jp) / clip).is_file(), clip)
            self.assertEqual(parts(jp), [])

    def test_transcript_md_text_is_unchanged(self):
        """После порции текст .md прежний байт в байт; меняются только строки сведений шапки (ревизии,
        время формирования, последнее действие с разбором) — так же, как при любом ответе страницы."""
        meta = tuple(s.encode() for s in ('Ревизия текста: ', 'Сформирован: ', 'Последнее действие с разбором: '))

        def body(md):
            return [line for line in Path(md).read_bytes().splitlines() if not line.startswith(meta)]

        with files(qs=first()) as (jp, md, version):
            before = body(md)
            self.assertTrue(self.append(jp)['written'])
            self.assertEqual(body(md), before)
            self.save(jp, version, 'r2', text='вон')       # ответ страницы меняет те же строки шапки
            self.assertEqual(body(md), before)

    def test_pack_built_before_13a_takes_a_portion(self):
        """Пакет до 13а: нет pack_rev, clips_dir и source_revision у карточек — порция дописывается."""
        with files(qs=first()) as (jp, _md, version):
            store = review_pack.answers_state(jp)
            store["manifest"].pop("pack_rev", None)
            store["manifest"].pop("clips_dir", None)
            for item in store["manifest"]["items"]:
                item.pop("source_revision", None)
                item.pop("rev", None)
                item.pop("priority", None)
            review_pack._write_answers(jp, store)
            old_dir = review_pack._pack_clips_dir(store["manifest"])
            rep = self.append(jp)
            self.assertEqual((rep["version"], rep["pack_rev"], [r["id"] for r in rep["added"]]),
                             (version, 1, ["r3", "r4"]))
            man = review_pack.manifest(jp)
            self.assertEqual(man["clips_dir"], old_dir, "клипы порции не в папке клипов пакета")
            self.assertTrue(all("priority" not in item for item in man["items"][:2]))
            self.assertTrue(all("priority" in item for item in man["items"][2:]))


class NeutralPriority(Base):
    @staticmethod
    def result(**kwargs):
        data = six.result(**kwargs, extra_review=[{"id": "late", "status": "open", "t": 4.0, "t1": 4.0,
                                         "t2": 6.5, "gap": [4.0, 6.5], "speaker": "Анна",
                                         "reasons": ["missed"], "text": ""}])
        data.update(duration="00:00:07", timing={"total_sec": 7})
        data["review"][0]["status"] = "resolved"
        data["review"][2].update(status="human", reasons=["voice"], merged_voice=True, note="Объединение групп")
        return data

    def test_cli_build_and_neutral_rebuild_keep_order_and_voice_question(self):
        import rt

        for build in (lambda: rt.main(["review-build", "demo"]),
                      lambda: core.build_review_pack("demo", rebuild=True)):
            with files(self.result(), qs=[]) as (jp, _md, _version), \
                    mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
                with mock.patch("sys.stdout"):
                    build()
                cards = review_pack.manifest(jp)["items"]
                self.assertEqual([card["id"] for card in cards], ["late", "r3", "r2", "r4"])
                self.assertEqual(cards[1]["answer_mode"], "speaker")
                self.assertEqual(cards[0]["priority"], {"label": "обязательно",
                                                        "reason": "Возможный пропуск от 2 секунд."})
                self.assertEqual(cards[1]["priority"], {"label": "желательно",
                                                        "reason": "Есть сомнение в том, кто говорит."})
                self.assertEqual(cards[2]["priority"]["label"], "по желанию")
                before_priority = {k: v for k, v in cards[0].items() if k != "priority"}
                self.assertTrue(review_pack._same_question(before_priority, cards[0]))
                self.assertIn("Кто говорит", cards[1]["question"])
                self.assertEqual(cards[1]["note"], "Объединение групп")
                self.assertEqual(cards[2]["options"], [six.AS_IS])

    def test_append_takes_highest_priority_and_retains_saved_answer(self):
        initial = [q for q in first() if q["id"] == "r2"]
        with files(self.result(), qs=initial) as (jp, _md, version), \
                mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            self.save(jp, version, "r2", text="вон")
            review_pack.add_interaction_event(jp, "r2", version, "audio_play", "session-1")
            before = copy.deepcopy(review_pack.answers_state(jp))
            with mock.patch.object(review_pack, "APPEND_LIMIT", 2):
                rep = core.build_review_pack("demo")
                self.assertFalse(core.build_review_pack("demo")["written"])
            self.assertEqual(rep["version"], version)
            self.assertEqual(ids(jp), ["r2", "late"])
            self.assertEqual([row["id"] for row in rep["added"]], ["late"])
            self.assertIn("пакет полон", {row["id"]: row["why"] for row in rep["skipped"]}["r4"])
            after = review_pack.answers_state(jp)
            for key in ("answers", "interaction_events"):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after["manifest"]["items"][0], before["manifest"]["items"][0])
            self.assertIn("r4", [row["id"] for row in six.transcript.review_list(jp)["items"]])
            self.append(jp, [q for q in second() if q["id"] == "r4"])
            self.assertEqual(ids(jp), ["r2", "late", "r4"])

    def test_explicit_list_keeps_order_question_and_note(self):
        questions = [{"id": "r2", "question": "Уточните слово", "options": [six.AS_IS]},
                     {"id": "r3", "question": "Уточните говорящего", "note": "Примечание клиента",
                      "options": [six.AS_IS]}, {"id": "late", "options": [six.AS_IS]}]
        for reasons in (["voice"], ["asr", "voice"]):
            data = self.result()
            data["review"][2]["reasons"] = reasons
            with self.subTest(reasons=reasons), files(data, qs=[]) as (jp, _md, _version):
                self.append(jp, [], rebuild=True)
                self.assertEqual(ids(jp), [])
                self.append(jp, questions, rebuild=True)
                self.assertEqual(ids(jp), ["r2", "r3", "late"])
                card = review_pack.manifest(jp)["items"][1]
                self.assertEqual(card["question"], "Уточните говорящего")
                self.assertEqual(card["note"], "Примечание клиента")
                self.assertEqual(card.get("answer_mode"), "speaker" if reasons == ["voice"] else None)

    def test_group_vocab_term_raises_overlap_to_required(self):
        """T331-1: строчный термин словаря группы делает одновременную речь обязательной; без словаря — прежний уровень."""
        overlap = {"id": "term", "status": "open", "t": 3.0, "t1": 3.0, "t2": 3.2, "w1": 1, "speaker": "Анна",
                   "reasons": ["overlap"], "text": "лисицын"}
        with tempfile.TemporaryDirectory(dir=_TMP) as temp:
            vocab_path = Path(temp) / "rus-transcriber.vocab.json"
            vocab_path.write_text(json.dumps({"group": "demo", "terms": ["Лисицын"]}, ensure_ascii=False),
                                  encoding="utf-8")
            legacy_path = Path(temp) / "legacy.json"
            legacy_path.write_text(json.dumps({"terms": ["Лисицын"]}), encoding="utf-8")
            broken_path = Path(temp) / "broken.json"
            broken_path.write_text("{", encoding="utf-8")
            fallback = ["late", "r3", "r2", "r4", "term"]
            raised = ["late", "term", "r3", "r2", "r4"]
            cases = ((str(vocab_path), "demo", raised),
                     (str(vocab_path), "different", fallback),
                     (str(vocab_path), None, raised),
                     (str(broken_path), "demo", fallback),
                     (str(legacy_path), "demo", fallback),
                     (str(legacy_path), None, raised),
                     (None, "demo", fallback),
                     (str(Path(temp) / "missing.json"), "demo", fallback),
                     ("~rt_nonexistent_test_user/vocab.json", "demo", fallback))
            for ref, group, expected in cases:
                data = self.result()
                data["group"] = group
                data["review"].append(dict(overlap))
                if ref:
                    data["quality"]["vocab"] = ref
                with self.subTest(vocab=ref, group=group), files(data, qs=[]) as (jp, _md, _version), \
                        mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
                    core.build_review_pack("demo", rebuild=True)
                    self.assertEqual(ids(jp), expected)
                    card = next(row for row in review_pack.manifest(jp)["items"] if row["id"] == "term")
                    self.assertEqual(card["priority"], (
                        {"label": "обязательно", "reason": "При наложении голосов есть важное слово."}
                        if expected == raised else
                        {"label": "по желанию", "reason": "При наложении голосов важное слово не выделено."}
                    ))
            # пополнение открытого пакета берёт тот же порядок: со словарём первым из новых идёт термин
            data = self.result()
            data["review"].append(dict(overlap))
            data["quality"]["vocab"] = str(vocab_path)
            with files(data, qs=[q for q in first() if q["id"] == "r2"]) as (jp, _md, _version), \
                    mock.patch.object(core, "_done_json", return_value={"json": str(jp)}), \
                    mock.patch.object(review_pack, "APPEND_LIMIT", 3):
                core.build_review_pack("demo")
                self.assertEqual(ids(jp), ["r2", "late", "term"])

    def test_contradiction_card_goes_first_with_its_reason(self):
        """O51-1: место из propose_contradiction — «обязательно» с причиной расхождения, первым уровнем."""
        data = self.result()
        words = [w for seg in data["segments"] for w in seg["words"] if w.get("word_id")][:1]
        place_id, _new = six.transcript.propose_contradiction(data, words, {"text": "иначе", "by": "model",
                                                                            "via": "apply_review"})
        with files(data, qs=[]) as (jp, _md, _version), \
                mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            core.build_review_pack("demo", rebuild=True)
            cards = review_pack.manifest(jp)["items"]
            levels = [card["priority"]["label"] for card in cards]
            self.assertEqual(levels, sorted(levels, key=["обязательно", "желательно", "по желанию"].index))
            card = next(card for card in cards if card["id"] == place_id)
            self.assertEqual(card["priority"], {"label": "обязательно",
                                                "reason": "Предложение расходится с вашим решением."})
            listed = six.transcript.review_list(jp, brief=True, order="priority")["items"]
            self.assertIn((place_id, "required"), [(row["id"], row["priority"]) for row in listed])

    def test_old_contradiction_card_gets_new_priority_on_append(self):
        """S341-1: карточка ожидающего противоречия с оценкой до O51-1 — при пополнении уровень и причина
        обновляются; вопрос, редакция и ответы прежние, повтор ничего не пишет."""
        data = self.result()
        words = [w for seg in data["segments"] for w in seg["words"] if w.get("word_id")][:1]
        place_id, _new = six.transcript.propose_contradiction(data, words, {"text": "иначе", "by": "model",
                                                                            "via": "apply_review"})
        with files(data, qs=[]) as (jp, _md, _version), \
                mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            core.build_review_pack("demo", rebuild=True)
            store = review_pack.answers_state(jp)
            old_label = {"label": "по желанию", "reason": "Других признаков высокого приоритета нет."}
            for card in store["manifest"]["items"]:
                if card["id"] == place_id:
                    card["priority"] = old_label
            review_pack._write_answers(jp, store)
            before = review_pack.answers_state(jp)
            old = next(c for c in before["manifest"]["items"] if c["id"] == place_id)
            rep = core.build_review_pack("demo")
            self.assertEqual(rep["priority_updated"], [place_id])
            self.assertIn(place_id, rep["unchanged"])
            after = review_pack.answers_state(jp)
            card = next(c for c in after["manifest"]["items"] if c["id"] == place_id)
            self.assertEqual(card["priority"], {"label": "обязательно",
                                                "reason": "Предложение расходится с вашим решением."})
            self.assertEqual({k: v for k, v in card.items() if k != "priority"},
                             {k: v for k, v in old.items() if k != "priority"})
            self.assertEqual(after["answers"], before["answers"])
            self.assertEqual(after["manifest"]["version"], before["manifest"]["version"])
            self.assertFalse(core.build_review_pack("demo")["written"])

    def test_vocabulary_is_read_once_per_build(self):
        """S341-4: один снимок словаря на вызов сборки — отбор, сортировка и подписи по одному содержимому."""
        with tempfile.TemporaryDirectory(dir=_TMP) as temp:
            vocab_path = Path(temp) / "rus-transcriber.vocab.json"
            vocab_path.write_text(json.dumps({"group": "demo", "terms": ["Лисицын"]}, ensure_ascii=False),
                                  encoding="utf-8")
            data = self.result()
            data["group"] = "demo"
            data["quality"]["vocab"] = str(vocab_path)
            import vocab
            real = vocab.inspect
            with files(data, qs=[]) as (jp, _md, _version), \
                    mock.patch.object(core, "_done_json", return_value={"json": str(jp)}), \
                    mock.patch.object(vocab, "inspect", side_effect=real) as spy:
                core.build_review_pack("demo", rebuild=True)
                self.assertEqual(spy.call_count, 1)

    def test_same_level_keeps_source_order_against_time_and_id(self):
        """T331-3: внутри уровня — порядок списка мест, а не время или ID."""
        data = self.result()
        extra = [{"id": f"x{n}", "status": "open", "t": t, "t1": t, "t2": t + 0.2, "w1": 1, "speaker": "Анна",
                  "reasons": ["conf"], "text": "слово"} for n, t in ((3, 0.5), (1, 5.0), (2, 2.0))]
        data["review"].extend(extra)
        with files(data, qs=[]) as (jp, _md, _version), \
                mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            core.build_review_pack("demo", rebuild=True)
            self.assertEqual([i for i in ids(jp) if i.startswith("x")], ["x3", "x1", "x2"])

    def test_overlapping_answers_have_same_outcomes_in_both_card_orders(self):
        data = self.result(r2_word="срок")
        early = data["review"][1]
        data["review"][2] = dict(early, id="r3", reasons=["asr"])
        question = "Проверьте текст и говорящего. При необходимости введите свой ответ."
        original_order = [{"id": row["id"], "question": question, "options": [six.AS_IS]}
                          for row in data["review"] if row["status"] != "resolved"]
        results = []
        for items, expected in ((None, ["late", "r3", "r2", "r4"]),
                                (original_order, ["r2", "r3", "r4", "late"])):
            with files(data, qs=[]) as (jp, md, _version), \
                    mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
                version = core.build_review_pack("demo", items, rebuild=True)["version"]
                self.assertEqual(ids(jp), expected)
                review_pack.add_answers(jp, db_record.answers_for(jp, [
                    {"id": "r2", "version": version, "text": "вон", "ts": "2026-11-24T10:00:00"},
                    {"id": "r3", "version": version, "text": "тут", "ts": "2026-11-24T10:00:01"},
                    {"id": "r4", "version": version, "text": "тот", "ts": "2026-11-24T10:00:02"},
                ]), "local", trusted_actor="human")
                report = self.outcomes(self.apply(jp, md))
                self.assertEqual(set(report), {"r2", "r3", "r4"})
                outcomes = {aid: row["outcome"] for aid, row in report.items()}
                self.assertEqual(outcomes, {"r2": "blocked_preflight", "r3": "blocked_preflight", "r4": "applied"})
                state = review_pack.answers_state(jp)
                results.append((self.texts(jp), outcomes,
                                {aid: row["state"] for aid, row in review_pack.answer_states(jp).items()},
                                {aid: {key: row.get(key) for key in ("text", "ts", "by", "rev")}
                                 for aid, row in state["answers"].items()},
                                {card["id"]: card.get("history") for card in state["manifest"]["items"]}))
        self.assertEqual(*results)


class Entry(Base):
    def test_rebuild_true_rebuilds_with_the_guard(self):
        with files() as (jp, _md, version):
            self.press(jp, version, REPLACE, "r4")
            with self.assertRaises(core.CoreError) as caught:
                self.append(jp, six.questions(), rebuild=True)
            self.assertIn("№4 (r4)", str(caught.exception))

    def test_other_recording_pack_is_built_anew(self):
        with files(qs=first()) as (jp, _md, version):
            store = review_pack.answers_state(jp)
            store["manifest"]["recording_id"] = "другая"
            review_pack._write_answers(jp, store)
            rep = self.append(jp)
            self.assertNotEqual(rep["version"], version)
            self.assertIn("другой записи", rep["other_recording"])
            self.assertEqual(ids(jp), ["r3", "r4"])

    def test_no_pack_builds(self):
        with files(qs=first()) as (jp, _md, _version):
            with mock.patch.object(review_pack, "manifest", return_value=None), \
                    mock.patch.object(review_pack, "build", return_value={"built": 1}) as build:
                self.assertEqual(self.append(jp), {"built": 1})
            build.assert_called_once()


if __name__ == "__main__":
    unittest.main()
