"""S24-1, S24-2: места записей из переноса старых файлов с неверной привязкой к словам (legacy_anchors).

Сценарий — как в воспроизведении (ops `research/2026-11-28-repro-s24/report.md`), на синтетике. Места старого файла
строит настоящий писатель старого режима `words.review_items` (у места-слова `t2` — начало последнего слова). Потом
человек вставил слова перед местом, а старый режим номера `seg/w1/w2` не пересчитывал. Перенос (удалён в У-1)
переводил номера в `word_ids` правилом из `anchor` ниже — копией его `anchor_review` и `_anchor_by_time`.

Проверяется:
- сверка по ревизии переноса находит чужие слова (S24-1) и неполные (S24-2) и не трогает верные места;
- «Применить», «Предпросмотр» ответа и решения агента на таких местах не вносятся, место уходит человеку с
  объяснением, слова и отметки человека не меняются;
- нормальное место, у которого `word_ids` после правки (`_relink_places`) начинаются позже `t2`, ложного отказа
  не получает: сверка идёт только по ревизии переноса, а у записи не из переноса её нет совсем;
- отчёт `rt.py legacy-anchor-check` считает места и закрытые ответом человека, `--summary` — без слов.
"""
import atexit
import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-anchors-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import core  # noqa: E402
import core_apply  # noqa: E402
import legacy_anchors as LA  # noqa: E402
import recordings  # noqa: E402
import review_pack  # noqa: E402
import settings  # noqa: E402
import transcript  # noqa: E402
import words  # noqa: E402

TIME_EPS = 0.05     # допуск удалённого переноса


def word(w, s, e, flags=()):
    return {"w": w, "s": s, "e": e, "word_id": uuid.uuid4().hex, **({"flags": list(flags)} if flags else {})}


def old_segments():
    """Старый файл до правок человека: помечены «подписали договор» (Анна), «в срок» (Борис), «хорошо» (Вера)."""
    return [
        {"start": 0.0, "end": 2.6, "speaker": "Анна", "label": "speaker-1",
         "words": [word("мы", 0.0, 0.4), word("подписали", 0.5, 1.0, ["low_conf"]),
                   word("договор", 1.1, 1.6, ["low_conf"]), word("аренды", 1.7, 2.1), word("вчера", 2.2, 2.6)]},
        {"start": 3.0, "end": 4.0, "speaker": "Борис", "label": "speaker-2",
         "words": [word("сделаем", 3.0, 3.3), word("в", 3.4, 3.5, ["low_conf"]), word("срок", 3.6, 4.0, ["low_conf"])]},
        {"start": 5.0, "end": 5.6, "speaker": "Вера", "label": "speaker-3",
         "words": [word("хорошо", 5.0, 5.6, ["low_conf"])]},
    ]


def human_edits(segments):
    """Правки человека в старом файле: «мы» → «мы с вами» (слова в пределах «мы»), у Бориса удалено слово перед
    местом. Номера мест старый режим не пересчитывал."""
    first = segments[0]["words"]
    first[0:1] = [word("мы", 0.0, 0.15), word("с", 0.15, 0.28), word("вами", 0.28, 0.4)]
    segments[1]["words"].pop(0)
    for seg in segments:
        seg["text"] = " ".join(w["w"] for w in seg["words"])


def anchor(segments, item):
    """Копия правила удалённого переноса (`anchor_review` на 270870c^): номера в диапазоне — как есть; иначе по
    времени со словами, кончающимися не позже t2 + 0,05."""
    si, w1, w2 = item["seg"], item["w1"], item["w2"]
    ws = segments[si]["words"] if 0 <= si < len(segments) else []
    if ws and 0 <= w1 < w2 <= len(ws):
        return [w["word_id"] for w in ws[w1:w2]]
    for seg in segments:
        if seg["speaker"] != item["speaker"]:
            continue
        inside = [w for w in seg["words"] if w["s"] >= item["t1"] - TIME_EPS and w["e"] <= item["t2"] + TIME_EPS]
        if inside:
            return [w["word_id"] for w in inside]
    return None


def migrated_data(audio):
    """Результат «как после переноса»: стенограмма после правок, места с word_ids по правилу переноса."""
    segments = old_segments()
    places = words.review_items(segments)
    human_edits(segments)
    for seg in segments:
        seg["text"] = " ".join(w["w"] for w in seg["words"])
        for w in seg["words"]:
            w.pop("flags", None)
    review = []
    for item in places:
        ids = anchor(segments, item)
        review.append({**{k: item[k] for k in ("id", "t", "t1", "t2", "speaker", "text", "reasons")},
                       "status": "open", "word_ids": ids})
    return {"file": str(audio), "duration": "00:00:06", "speakers": ["Анна", "Борис", "Вера"],
            "speaker_labels": ["speaker-1", "speaker-2", "speaker-3"], "group": "demo",
            "quality": {"migration": {"tool": "tests/test_legacy_anchors.py", "source": {"path": str(audio)}}},
            "segments": segments, "review": review, "review_done": False, "edits": []}


QUESTIONS = [{"id": rid, "question": "Проверьте", "recommended": 0,
              "options": [{"label": "Оставить как есть", "decision": {}},
                          {"label": "Другое", "decision": {"text": "другое"}}]} for rid in ("r1", "r2", "r3")]


def add_recording(db, folder, name, migrated=True, mutate=None, pack=True, new_store=False):
    """Запись в базе db (new_store — создать базу) с аудио folder/name: (jp, md, версия пакета, recording_id)."""
    audio = Path(folder) / name
    audio.write_bytes(b"synthetic")
    data = migrated_data(audio)
    if not migrated:
        data["quality"].pop("migration")
    if mutate:
        mutate(data)
    layout = recordings.document_layout(audio)
    layout["root"].mkdir()
    store = recordings.initialize_store(db, display_name="Тест") if new_store else recordings.open_store(db)
    try:
        root_id, targets = recordings.prepare_new_layout(store, layout["root"], layout["paths"])
        rid = str(uuid.uuid4())
        recordings.commit_worker_result(
            store, data, audio, root_id, recordings.operation_context(store, "model"),
            recording_id=rid, operation_id=str(uuid.uuid4()),
            generated_at="2026-11-28T00:00:00Z", document_paths=targets)
        recordings.materialize_recording(store, rid)
    finally:
        store.close()
    jp, md = layout["root"] / targets["json"], layout["root"] / targets["md"]
    built = review_pack.build(jp, copy.deepcopy(QUESTIONS)) if pack else {"version": None}
    return jp, md, built["version"], rid


@contextlib.contextmanager
def record(migrated=True, mutate=None, pack=True):
    """Запись в базе с собранным пакетом (pack=False — без пакета): (jp, md, версия, путь базы, recording_id)."""
    with tempfile.TemporaryDirectory(dir=_TMP) as temp:
        db = Path(temp) / "state.sqlite3"
        with mock.patch.object(settings.paths, "STATE_DB", db), \
                mock.patch.object(review_pack, "cut_clip", side_effect=lambda _s, t1, _t2, _out: t1):
            jp, md, version, rid = add_recording(db, temp, "sample.wav", migrated, mutate, pack, new_store=True)
            yield jp, md, version, db, rid


def mismatches(db, rid):
    store = recordings.open_store(db, readonly=True)
    try:
        return LA.migration_mismatches(store, rid)
    finally:
        store.close()


def report(db, rid=None):
    store = recordings.open_store(db, readonly=True)
    try:
        return LA.check_store(store, [rid] if rid else None)
    finally:
        store.close()


class Case(unittest.TestCase):
    _ts = 0

    def answer(self, jp, version, aid, option=0, rev=None):
        Case._ts += 1
        return review_pack.add_answers(jp, [{"id": aid, "version": version, "kind": "option", "option": option,
                                             "ts": f"2026-11-28T10:00:{Case._ts:02d}",
                                             **({"rev": rev} if rev else {})}],
                                       "local", trusted_actor="human")

    @staticmethod
    def place(jp, rid):
        return next(r for r in transcript.load(jp)["review"] if r["id"] == rid)

    @staticmethod
    def human_marked(jp):
        return sorted(w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]
                      if (w.get("provenance") or {}).get("text", {}).get("by") == "human")


class FindsMismatch(Case):
    def test_foreign_and_partial_found_correct_place_not(self):
        with record() as (jp, _md, _v, db, rid):
            found = mismatches(db, rid)
        self.assertEqual(set(found), {"r1", "r2"})
        self.assertEqual(found["r1"]["kind"], LA.FOREIGN)
        self.assertEqual(found["r1"]["bound_text"], "с вами")
        self.assertEqual(found["r1"]["by_time_text"], "подписали договор")
        self.assertEqual(found["r2"]["kind"], LA.PARTIAL)
        self.assertEqual(found["r2"]["bound_text"], "в")
        self.assertEqual(found["r2"]["by_time_text"], "в срок")

    def test_record_not_from_migration_is_not_checked(self):
        with record(migrated=False) as (_jp, _md, _v, db, rid):
            self.assertEqual(mismatches(db, rid), {})
            self.assertEqual((report(db, rid)["migrated"], report(db, rid)["places"]), (0, 0))


class ApplyGuard(Case):
    def test_keep_on_foreign_words_is_left_to_human(self):
        with record() as (jp, md, version, _db, _rid):
            before = transcript.load(jp)["segments"]
            self.answer(jp, version, "r1")
            rep = core_apply.apply_answers(jp, md)
            row = next(r for r in rep["outcomes"] if r["id"] == "r1")
            self.assertEqual(row["outcome"], "apply_conflict")
            self.assertIn("перенесено из старых файлов", row["detail"])
            self.assertIn("«подписали договор»", row["detail"])
            self.assertEqual(transcript.load(jp)["segments"], before, "слова или отметки изменились")
            self.assertEqual(self.human_marked(jp), [])
            self.assertEqual(self.place(jp, "r1")["status"], "open")

    def test_partial_place_is_left_to_human(self):
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r2", option=1)
            rep = core_apply.apply_answers(jp, md)
            row = next(r for r in rep["outcomes"] if r["id"] == "r2")
            self.assertEqual(row["outcome"], "apply_conflict")
            self.assertIn("«в срок»", row["detail"])
            self.assertNotIn("другое", [w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]])

    def test_correct_place_of_same_record_applies(self):
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r3")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(next(r for r in rep["outcomes"] if r["id"] == "r3")["outcome"], "applied")
            self.assertEqual(self.human_marked(jp), ["хорошо"])

    def test_preview_says_the_same(self):
        with record() as (jp, md, version, _db, _rid):
            why = review_pack.answer_guard(jp, md, "r1", {"kind": "option", "option": 0, "version": version})
            self.assertIn("перенесено из старых файлов", why)
            self.assertIsNone(review_pack.answer_guard(jp, md, "r3", {"kind": "option", "option": 0,
                                                                      "version": version}))

    def test_agent_decision_refused_but_leave_to_human_passes(self):
        with record() as (jp, md, _version, _db, _rid):
            rep = core.apply_review_files(jp, md, [{"id": "r1", "text": "иное"}], by="claude")
            self.assertEqual([c["id"] for c in rep["conflicts"]], ["r1"])
            self.assertIn("перенесено из старых файлов", rep["conflicts"][0]["why"])
            self.assertNotIn("иное", [w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]])
            rep = core.apply_review_files(jp, md, [{"id": "r1", "status": "human"}], by="claude")
            self.assertFalse(rep.get("conflicts"))
            self.assertEqual(self.place(jp, "r1")["status"], "human")


class ReviewFixes(Case):
    """Находки приёмки №265: O265-1 (= T265-1), O265-6 (= S265-4, T265-4), O265-7 (= S265-3, T265-5),
    O265-8 (= S265-5), выход для места после ремонта (O265-3)."""

    def words(self, jp):
        return [w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]]

    def test_new_answer_over_applied_one_is_refused(self):
        """O265-1: «Другое» внесено на чужие слова до защиты; «как есть» поверх (К-В3) прежде снимало его и снова
        ставило отметку человека на чужие слова."""
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r1", option=1)
            with mock.patch.object(LA, "card_conflicts", return_value={}):
                core_apply.apply_answers(jp, md)
            after = transcript.load(jp)["segments"]
            self.assertIn("другое", self.words(jp))
            self.assertIn("перенесено из старых файлов",
                          review_pack.answer_guard(jp, md, "r1", {"kind": "option", "option": 0, "version": version}))
            self.answer(jp, version, "r1", option=0)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(next(r for r in rep["outcomes"] if r["id"] == "r1")["outcome"], "apply_conflict")
            self.assertEqual(transcript.load(jp)["segments"], after)
            # О265c-1 (= T265c-4): первая строка на странице у отказанной замены — по привязке, не «слова изменились»
            state = review_pack.answer_states(jp)["r1"]
            self.assertTrue(state.get("previous_kept"))
            self.assertEqual(state["why"], review_pack.previous_kept_text(review_pack.ANCHOR_CONFLICT_WHY))
            self.assertNotIn("изменились", state["why"])

    def test_confirm_of_check_on_wrong_words_is_refused(self):
        """T265c-1: ответы ноутбука и облака разошлись, облачный внесён с отметкой «проверьте» (до защиты); человек
        подтверждает его на ноутбуке. Подтверждение прежде проходило без сверки привязки и закрывало место на чужих
        словах."""
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r1", option=0)
            Case._ts += 1
            review_pack.add_answers(jp, [{"id": "r1", "version": version, "kind": "option", "option": 1,
                                          "ts": f"2026-11-28T10:00:{Case._ts:02d}"}], "cloud")
            with recordings.operation_for_document(jp, "human"):
                state = recordings.read_review_pack_state(jp)
                state["answers"]["r1"]["confirmation_context"] = recordings.context_for_document(jp)
                review_pack._write_answers(jp, state)
            with mock.patch.object(LA, "card_conflicts", return_value={}):
                rep = core_apply.apply_answers(jp, md)
            self.assertEqual(next(r for r in rep["outcomes"] if r["id"] == "r1")["outcome"], "applied_check")
            self.assertEqual(self.place(jp, "r1")["status"], "human")
            after = transcript.load(jp)["segments"]
            self.answer(jp, version, "r1", option=1)          # человек подтверждает тот же ответ
            st = review_pack.answers_state(jp)
            self.assertTrue(review_pack.confirms_check(st["answers"]["r1"], st.get("application_events") or []))
            row = next(r for r in core_apply.apply_answers(jp, md)["outcomes"] if r["id"] == "r1")
            self.assertEqual(row["outcome"], "apply_conflict")
            self.assertEqual(row["why"], review_pack.ANCHOR_CONFLICT_WHY)
            self.assertEqual(self.place(jp, "r1")["status"], "human", "место закрыто на чужих словах")
            self.assertEqual(transcript.load(jp)["segments"], after)

    def test_card_rebuilt_after_repair_applies(self):
        """О265c-2: после ремонта (верные word_ids и отметка) пересобранная карточка вносится."""
        with record() as (jp, md, version, db, rid):
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r1")
            place["word_ids"], place[LA.REPAIRED] = list(mismatches(db, rid)["r1"]["by_time"]), True
            transcript.save(data, jp)
            rep = review_pack.upsert_cards(jp, [copy.deepcopy(QUESTIONS[0])], why="тест: пересборка после ремонта")
            self.assertEqual([r["id"] for r in rep["replaced"]], ["r1"])
            card = next(it for it in review_pack.manifest(jp)["items"] if it["id"] == "r1")
            self.assertEqual(card["word_ids"], place["word_ids"])
            self.answer(jp, version, "r1", option=1, rev=review_pack.card_rev(card))
            row = next(r for r in core_apply.apply_answers(jp, md)["outcomes"] if r["id"] == "r1")
            self.assertEqual(row["outcome"], "applied")
            self.assertIn("другое", self.words(jp))
            self.assertNotIn("подписали", self.words(jp))
            self.assertIn("вами", self.words(jp))
            self.assertEqual(self.place(jp, "r1")["status"], "resolved")

    def test_contradiction_card_after_repair_is_not_refused(self):
        """T265c-3: карточка противоречия исправленного места несёт слова предложения — часть места. Если они
        совпадают с ошибочной привязкой переноса, карточка всё равно нынешняя: отказа «собрана до исправления» нет.
        Без противоречия те же слова — прежняя привязка: отказ."""
        with record() as (jp, _md, _version, db, rid):
            found = mismatches(db, rid)
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r2")
            place["word_ids"], place[LA.REPAIRED] = list(found["r2"]["by_time"]), True
            old = list(found["r2"]["bound"])
            self.assertEqual(LA.card_conflicts(found, data, {"r2": {"word_ids": old}}), {"r2": LA.ANCHOR_REBUILD})
            place["contradiction"] = {"words": old}
            self.assertEqual(LA.card_conflicts(found, data, {"r2": {"word_ids": old}}), {})

    def test_leave_to_human_from_card_passes(self):
        with record() as (jp, md, version, _db, _rid):
            Case._ts += 1
            review_pack.add_answers(jp, [{"id": "r1", "version": version, "kind": "human",
                                          "ts": f"2026-11-28T10:00:{Case._ts:02d}"}], "local", trusted_actor="human")
            self.assertIsNone(review_pack.answer_guard(jp, md, "r1", {"kind": "human", "version": version}))
            rep = core_apply.apply_answers(jp, md)
            self.assertNotEqual(next(r for r in rep["outcomes"] if r["id"] == "r1")["outcome"], "apply_conflict")
            self.assertEqual(self.place(jp, "r1")["status"], "human")

    def test_text_names_transcript_not_audio_and_next_step(self):
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r1")
            detail = next(r for r in core_apply.apply_answers(jp, md)["outcomes"] if r["id"] == "r1")["detail"]
        self.assertIn("по стенограмме здесь «подписали договор»", detail)
        self.assertIn("Этот ответ не внесён", detail)
        self.assertIn("ответить на неё нужно будет заново", detail)
        self.assertIn("пересобрать карточку", detail)        # С265c-3: не «карточка обновится»
        self.assertNotIn("обновится", detail)
        self.assertNotIn("звучит", detail)

    def test_repaired_place_is_not_held(self):
        """После ремонта (верные word_ids и отметка) решение агента без своих word_ids ложится на исправленную привязку;
        без ремонта то же решение отказано (С265c-4: прежний тест ставил отметку без ремонта и вносил ответ на чужие
        слова)."""
        with record() as (jp, md, _version, db, rid):
            rep = core.apply_review_files(jp, md, [{"id": "r1", "text": "иное"}], by="claude")
            self.assertEqual([c["id"] for c in rep["conflicts"]], ["r1"])
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r1")
            place["word_ids"], place[LA.REPAIRED] = list(mismatches(db, rid)["r1"]["by_time"]), True
            transcript.save(data, jp)
            rep = core.apply_review_files(jp, md, [{"id": "r1", "text": "иное"}], by="claude")
            self.assertFalse(rep.get("conflicts"))
            self.assertIn("r1", rep["successful_ids"])
            self.assertEqual(self.words(jp)[:4], ["мы", "с", "вами", "иное"])
            self.assertNotIn("подписали", self.words(jp))

    def test_card_from_relinked_place_before_repair_is_refused(self):
        """С265c-1: человек до ремонта правил слова неполного места «в срок» («в» → «во время»), место перепривязано
        на новые слова, карточка собрана по ним; ремонт ставит [«во», «время», «срок»]. Карточка — часть верной
        привязки, не равная ни ей, ни привязке переноса; ответ прежде заменял только «во время», «срок» оставался."""
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 3.35, 3.55, "во время", by="human", resolve=False)
            self.assertEqual([w["w"] for w in LA._by_id(transcript.load(jp)).values()
                              if w["word_id"] in self.place(jp, "r2")["word_ids"]], ["во", "время"])
            version = review_pack.build(jp, copy.deepcopy(QUESTIONS))["version"]
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r2")
            seg = next(s for s in data["segments"] if s["speaker"] == "Борис")
            place["word_ids"], place[LA.REPAIRED] = [w["word_id"] for w in seg["words"]], True
            transcript.save(data, jp)
            before = transcript.load(jp)["segments"]
            self.answer(jp, version, "r2", option=1)
            row = next(r for r in core_apply.apply_answers(jp, md)["outcomes"] if r["id"] == "r2")
            self.assertEqual(row["outcome"], "apply_conflict")
            self.assertIn("собрана до", row["detail"])
            self.assertEqual(transcript.load(jp)["segments"], before)

    def test_card_built_before_repair_is_refused(self):
        """T265b-1: место исправлено (верные word_ids и отметка), а карточка собрана до ремонта по прежним словам —
        старый ответ лёг бы на чужие слова. Отказ с просьбой пересобрать; общая строка исхода — не «слова изменились»
        (T265b-2)."""
        with record() as (jp, md, version, db, rid):
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r1")
            place["word_ids"], place[LA.REPAIRED] = list(mismatches(db, rid)["r1"]["by_time"]), True
            transcript.save(data, jp)
            before = transcript.load(jp)["segments"]
            self.answer(jp, version, "r1", option=1)
            rep = core_apply.apply_answers(jp, md)
            row = next(r for r in rep["outcomes"] if r["id"] == "r1")
            self.assertEqual(row["outcome"], "apply_conflict")
            self.assertEqual(row["why"], review_pack.ANCHOR_CONFLICT_WHY)
            self.assertNotIn("изменились", row["why"])
            self.assertIn("собрана до", row["detail"])
            self.assertIn("пересобрать", row["detail"])
            self.assertEqual(transcript.load(jp)["segments"], before)
            self.assertEqual(review_pack.answer_states(jp)["r1"]["why"], review_pack.ANCHOR_CONFLICT_WHY)
            self.assertIn("собрана до", review_pack.answer_guard(jp, md, "r1", {"kind": "option", "option": 1,
                                                                                 "version": version}))

    def test_refusal_first_line_names_binding(self):
        """T265b-2 (остаток O265-7): первая строка исхода отказа по привязке не говорит «слова изменились»;
        С265c-2: заголовок карточки на странице — тоже (cards.html узнаёт отказ по тексту ANCHOR_CONFLICT_WHY)."""
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r1")
            row = next(r for r in core_apply.apply_answers(jp, md)["outcomes"] if r["id"] == "r1")
            self.assertEqual(row["why"], review_pack.ANCHOR_CONFLICT_WHY)
            self.assertTrue(row["detail"].startswith(review_pack.ANCHOR_DETAIL_PREFIX))
        page = (PROJECT / "cards.html").read_text(encoding="utf-8")
        self.assertIn(f'const ANCHOR_WHY = "{review_pack.ANCHOR_CONFLICT_WHY}"', page)
        self.assertIn('whyOf(it) === ANCHOR_WHY ? ANCHOR_STATUS', page)
        self.assertIn('const ANCHOR_STATUS = "не применён — карточка указывает не на те слова"', page)

    def test_words_by_time_now_pass(self):
        """Решение агента со словами, которые стоят в это время сейчас (после правки слов места), не отказывается."""
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 0.45, 1.65, "подписали", by="claude", resolve=False)   # «договор» удалено
            data = transcript.load(jp)
            loc = transcript._find_span(data, {k: v for k, v in self.place(jp, "r1").items() if k != "word_ids"})
            now = [w["word_id"] for w in data["segments"][loc[0]]["words"][loc[1]:loc[2]]]
            rep = core.apply_review_files(jp, md, [{"id": "r1", "word_ids": now}], by="claude")
            self.assertFalse(rep.get("conflicts"))
            self.assertIn("r1", rep["successful_ids"])

    def test_recording_by_prefix_and_unknown(self):
        import rt
        with record() as (_jp, _md, _version, db, rid):
            out = report(db, rid[:8])
            self.assertEqual((out["places"], out["not_found"]), (2, []))
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("sys.stderr", io.StringIO()) as err:
                code = rt.main(["legacy-anchor-check", "--db", str(db), "--summary", "--recording", "ffffffff"])
        self.assertEqual(code, 1)
        self.assertIn("не найдены", err.getvalue())


class NoFalseRefusalAfterRelink(Case):
    def test_place_relinked_by_edit_is_checked_only_by_migration_revision(self):
        """Правка «хорошо» → «хорошо очень»: `_relink_places` переносит word_ids места на оба слова, «очень» начинается
        в 5,6 с, а t1/t2 места те же (5,0).
        Сверка нынешних данных со временем отказала бы; сверка по ревизии переноса — нет."""
        with record() as (jp, md, _version, db, rid):
            rep = core.apply_review_files(jp, md, [{"id": "r3", "text": "хорошо очень"}], by="human")
            self.assertIn("r3", rep["successful_ids"])
            now = transcript.load(jp)
            place = self.place(jp, "r3")
            self.assertEqual(len(place["word_ids"]), 2)
            self.assertIsNotNone(LA.place_mismatch(now, place), "наивная сверка по нынешним данным не ошиблась бы")
            self.assertNotIn("r3", mismatches(db, rid))
            rep = core.apply_review_files(jp, md, [{"id": "r3", "speaker": "Вера"}], by="human")
            self.assertFalse(rep.get("conflicts"))
            self.assertIn("r3", rep["successful_ids"])

    def test_record_not_from_migration_never_refused(self):
        """Запись не из переноса с word_ids места позже его t2 (как после правки) — ответ вносится."""
        def shifted(data):
            data["review"][2]["t2"] = data["review"][2]["t1"] = 4.9
        with record(migrated=False, mutate=shifted) as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r3")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(next(r for r in rep["outcomes"] if r["id"] == "r3")["outcome"], "applied")


class Report(Case):
    def test_counts_and_closed_by_human_on_wrong_words(self):
        with record() as (jp, md, _version, db, rid):
            # как до этого исправления: «Оставить как есть» внесено на чужие слова
            transcript.apply_review(jp, md, [{"id": "r1"}], by="human")
            out = report(db)
        self.assertEqual((out["migrated"], out["places"], out["by_kind"]), (1, 2, {"foreign": 1, "partial": 1}))
        self.assertEqual((out["closed"], out["closed_with_human_marks"], out["human_marked_wrong_words"]), (1, 1, 2))
        row = next(r for r in out["records"][0]["places"] if r["id"] == "r1")
        self.assertEqual((row["status"], row["bound_text"]), ("resolved", "с вами"))
        self.assertFalse(out["writes"])

    def test_report_counts_repaired_places(self):
        """С265c-5: отчёт показывает, сколько мест уже исправлено ремонтом."""
        with record() as (jp, _md, _version, db, rid):
            self.assertEqual(report(db)["repaired"], 0)
            data = transcript.load(jp)
            place = next(r for r in data["review"] if r["id"] == "r1")
            place["word_ids"], place[LA.REPAIRED] = list(mismatches(db, rid)["r1"]["by_time"]), True
            transcript.save(data, jp)
            out = report(db)
        self.assertEqual((out["places"], out["repaired"]), (2, 1))
        self.assertEqual({r["id"]: r["repaired"] for r in out["records"][0]["places"]}, {"r1": True, "r2": False})

    def test_cli_summary_has_no_words(self):
        import rt
        with record() as (_jp, _md, _version, db, rid):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                code = rt.main(["legacy-anchor-check", "--db", str(db), "--summary"])
        self.assertIn(code, (None, 0))
        text = buf.getvalue()
        out = json.loads(text[text.index("{"):])
        self.assertEqual(out["places"], 2)
        self.assertEqual(out["records"][0]["recording_id"], rid[:8])
        for secret in ("подписали", "договор", "срок", "вами"):
            self.assertNotIn(secret, text)


def repair(apply=True, approve=None):
    """Ремонт по базе папки данных (в record() это база теста). -> (отчёт, строки окна подтверждения)."""
    shown = []

    def asked(lines, _args):
        shown.append(lines)
        return "dialog"
    rep = LA.repair_store(apply=apply, approve=approve or asked)
    return rep, shown


def head(db, rid):
    store = recordings.open_store(db, readonly=True)
    try:
        return dict(recordings.recording_head(store, rid))
    finally:
        store.close()


def backups(db):
    folder = Path(db).parent / "db-backups"
    return sorted(p.name for p in folder.glob("state-before-legacy-anchor-repair-*")) if folder.is_dir() else []


class Repair(Case):
    @staticmethod
    def texts(jp, ids):
        by_id = {w["word_id"]: w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]}
        return " ".join(by_id[i] for i in ids)

    @staticmethod
    def card(jp, aid):
        return next(it for it in review_pack.manifest(jp)["items"] if it["id"] == aid)

    def as_before_fix(self, jp, md, version, aid, option=0):
        """Ответ «Применить», как до защиты S24: ложится на word_ids места (чужие слова), снимок отмены есть."""
        self.answer(jp, version, aid, option)
        with mock.patch.object(LA, "card_conflicts", return_value={}):
            rep = core_apply.apply_answers(jp, md)
        self.assertEqual(next(r for r in rep["outcomes"] if r["id"] == aid)["outcome"], "applied")

    def test_plan_only_reads(self):
        with record() as (_jp, _md, _version, db, rid):
            before = head(db, rid)
            rep, shown = repair(apply=False)
            self.assertEqual(head(db, rid), before)
            self.assertEqual(backups(db), [])
        self.assertEqual(shown, [])
        self.assertEqual(rep["totals"], {"recordings": 1, "fix": 2, "reopen": 0, "cards": 2, "done": 0, "left": 0})
        self.assertEqual(sorted(rep["plans"][0]["fix"]), ["r1", "r2"])

    def test_words_fixed_card_renewed_and_answer_lands_right(self):
        with record() as (jp, md, version, db, rid):
            target = {aid: m["by_time"] for aid, m in mismatches(db, rid).items()}
            rep, shown = repair()
            self.assertEqual(len(shown), 1, "нет подтверждения человека")
            self.assertTrue(any("резерв базы" in line for line in shown[0]))
            self.assertEqual(len(backups(db)), 1)
            self.assertEqual(rep["results"][0]["fixed"], ["r1", "r2"])
            self.assertEqual(sorted(rep["results"][0]["cards"]), ["r1", "r2"])
            self.assertEqual(self.texts(jp, self.place(jp, "r1")["word_ids"]), "подписали договор")
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в срок")
            card = self.card(jp, "r1")
            self.assertEqual((card["rev"], card["word_ids"]), (2, target["r1"]))
            self.assertEqual(card["history"][-1]["why"], LA.CARD_WHY)
            store = recordings.open_store(db, readonly=True)
            try:
                self.assertEqual(store.get_current(rid)["review"]["context"]["actor_kind"], "model")
            finally:
                store.close()
            out = report(db)
            self.assertEqual((out["places"], out["repaired"]), (2, 2))
            # человек отвечает на новую редакцию: ответ ложится на верные слова, защита не мешает
            self.answer(jp, version, "r1", rev=2)
            result = core_apply.apply_answers(jp, md)
            self.assertEqual(next(r for r in result["outcomes"] if r["id"] == "r1")["outcome"], "applied")
            self.assertEqual(self.human_marked(jp), ["договор", "подписали"])
            again, shown = repair()
            self.assertEqual((again["totals"]["fix"], again["totals"]["done"], shown), (0, 2, []))

    def test_repaired_mark_kept_and_later_edit_not_refused(self):
        """S265-1 (O265-3): после ремонта место правится и отвечается как обычное — отметка ремонта в базе."""
        with record() as (jp, md, _version, db, rid):
            repair()
            store = recordings.open_store(db, readonly=True)
            try:
                places = {r["id"]: r for r in store.get_current(rid)["review"]["payload"]["review"]}
            finally:
                store.close()
            self.assertTrue(places["r1"].get(LA.REPAIRED))
            self.assertFalse(places["r3"].get(LA.REPAIRED))
            transcript.edit_span(jp, md, 0.45, 1.65, "подписали", by="claude", resolve=False)   # «договор» удалено
            ids = self.place(jp, "r1")["word_ids"]
            self.assertEqual(self.texts(jp, ids), "подписали")
            rep = core.apply_review_files(jp, md, [{"id": "r1", "text": "подписали"}], by="claude")
            self.assertFalse(rep.get("conflicts"))
            self.assertIn("r1", rep["successful_ids"])
            self.assertEqual(report(db)["repaired"], 2)

    def test_waiting_answer_goes_to_card_history(self):
        """S265-2: ответ, не внесённый защитой, после ремонта сам не вносится — он в истории новой редакции."""
        with record() as (jp, md, version, _db, _rid):
            self.answer(jp, version, "r2", option=1)
            core_apply.apply_answers(jp, md)
            self.assertEqual(review_pack.answers_state(jp)["answers"]["r2"]["option"], 1)
            repair()
            card = self.card(jp, "r2")
            self.assertEqual(card["rev"], 2)
            self.assertEqual((card["history"][-1]["answer"]["option"], card["history"][-1]["applied"]), (1, False))
            self.assertFalse(review_pack.answer_is_current(review_pack.answers_state(jp)["answers"].get("r2"), card))
            self.assertNotIn("другое", [w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]])

    def test_quotes_see_doubtful_words_after_repair(self):
        """O265-5: помехи цитат свёртки — по word_ids места; до ремонта сомнительные по времени слова цитату не
        задевали (печать в «»), после ремонта задевают."""
        import workflow
        with record() as (jp, _md, _version, _db, _rid):
            data = transcript.load(jp)
            first = data["segments"][0]["words"]
            quote = [w["word_id"] for w in first if w["w"] in ("подписали", "договор")]
            self.assertEqual(workflow.quote_blockers(data, quote), [])
            repair()
            self.assertEqual(workflow.quote_blockers(transcript.load(jp), quote), [{"id": "r1", "reason": "open"}])

    def test_place_closed_by_edit_span_on_wrong_binding(self):
        """O265-4: правка отрезка по времени закрыла место, неверная привязка осталась."""
        with record() as (jp, md, _version, db, _rid):
            transcript.edit_span(jp, md, 3.35, 4.05, "в срок", by="claude")
            place = self.place(jp, "r2")
            self.assertFalse(transcript.place_unresolved(place))
            rep, _shown = repair()
            self.assertIn("r2", rep["plans"][0]["fix"])
            self.assertNotIn("r2", rep["plans"][0]["cards"], "закрытому месту карточка не нужна")
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в срок")
            self.assertFalse(transcript.place_unresolved(self.place(jp, "r2")))

    def test_place_closed_by_edit_span_with_new_words(self):
        """O265-4: правка закрыла место новыми словами — место получает слова, что стоят в его время сейчас."""
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 3.35, 4.05, "в сроки", by="claude")
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в")
            rep, _shown = repair()
            self.assertEqual(rep["plans"][0]["left"], [])
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в сроки")
            self.assertEqual(self.place(jp, "r2")["status"], "resolved")

    def test_open_place_with_new_words_left_to_human(self):
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 3.35, 4.05, "в сроки", by="claude", resolve=False)
            rep, _shown = repair()
            self.assertEqual(rep["plans"][0]["left"], [{"id": "r2", "why": LA.LEFT_WORDS_CHANGED}])

    def test_record_without_pack(self):
        with record(pack=False) as (jp, _md, _version, db, rid):
            questions = transcript.load(jp).get("questions")
            rep, _shown = repair()
            self.assertEqual((rep["results"][0]["fixed"], rep["results"][0]["cards"]), (["r1", "r2"], []))
            self.assertEqual(self.texts(jp, self.place(jp, "r1")["word_ids"]), "подписали договор")
            self.assertEqual(transcript.load(jp).get("questions"), questions)
            self.assertEqual(report(db, rid)["repaired"], 2)

    def test_answer_on_wrong_words_is_taken_back_and_returned_to_human(self):
        with record() as (jp, md, version, db, _rid):
            before = transcript.load(jp)["segments"]
            self.as_before_fix(jp, md, version, "r1", option=1)       # «Другое» заменило «с вами»
            self.assertNotEqual(transcript.load(jp)["segments"], before)
            self.assertEqual(self.place(jp, "r1")["status"], "resolved")
            rep, _shown = repair()
            self.assertEqual(rep["totals"]["reopen"], 1)
            self.assertEqual(rep["results"][0]["reopened"], ["r1"])
            self.assertEqual(transcript.load(jp)["segments"], before, "слова и отметки не вернулись к прежним")
            self.assertEqual(self.place(jp, "r1")["status"], "open")
            card = self.card(jp, "r1")
            old = card["history"][-1]
            self.assertEqual((old["answer"]["option"], old["applied"], old["why"]), (1, False, LA.CARD_WHY))
            state = review_pack.answers_state(jp)
            self.assertNotIn("r1", state["answers"])
            self.assertNotIn("r1", state.get("applied_answers") or {})
            out = report(db)
            self.assertEqual((out["closed"], out["human_marked_wrong_words"], out["repaired"]), (0, 0, 2))

    def old_snapshot_then_later_change(self, jp, md, version, aid, option):
        """Ответ на чужие слова со снимком прежнего формата 2 (до К-В4), потом верный ответ на другое место: отмена
        программы по такому снимку больше невозможна — запись менялась после ответа."""
        before = transcript.load(jp)
        self.as_before_fix(jp, md, version, aid, option)
        after = transcript.load(jp)

        def patches(old, new):
            return [{"start": n, "remove": 1, "restore": [copy.deepcopy(a)]}
                    for n, (a, b) in enumerate(zip(old, new)) if a != b]
        state = review_pack.answers_state(jp)
        state["undo_snapshots"][aid] = {"format": 2, "edits_before": len(before.get("edits") or []),
                                        "segment_patches": patches(before["segments"], after["segments"]),
                                        "review_patches": patches(before["review"], after["review"]),
                                        "after": transcript._undo_fingerprint(after)}
        review_pack._write_answers(jp, state)
        self.answer(jp, version, "r3")
        core_apply.apply_answers(jp, md)
        self.assertEqual(self.place(jp, "r3")["status"], "resolved")
        return before

    def test_old_snapshot_marks_only_answer_is_taken_back(self):
        with record() as (jp, md, version, db, _rid):
            before = self.old_snapshot_then_later_change(jp, md, version, "r1", 0)
            self.assertEqual(self.human_marked(jp), ["вами", "с", "хорошо"])
            rep, _shown = repair()
            self.assertEqual(rep["results"][0]["reopened"], ["r1"])
            self.assertEqual(transcript.load(jp)["segments"][0], before["segments"][0])
            self.assertEqual(self.human_marked(jp), ["хорошо"], "верный ответ на другое место снят")
            self.assertEqual(self.place(jp, "r1")["status"], "open")
            self.assertEqual(self.card(jp, "r1")["history"][-1]["applied"], False)
            self.assertEqual(report(db)["human_marked_wrong_words"], 0)

    def test_old_snapshot_text_answer_is_left_to_human(self):
        with record() as (jp, md, version, _db, _rid):
            self.old_snapshot_then_later_change(jp, md, version, "r1", 1)     # «Другое» заменило «с вами»
            segments = transcript.load(jp)["segments"]
            rep, _shown = repair()
            self.assertEqual(rep["results"][0]["left"], [{"id": "r1", "why": LA.LEFT_NO_SNAPSHOT}])
            self.assertEqual(transcript.load(jp)["segments"], segments)
            self.assertEqual(self.place(jp, "r1")["status"], "resolved")

    def test_answer_without_snapshot_is_left_to_human(self):
        with record() as (jp, md, _version, db, _rid):
            transcript.apply_review(jp, md, [{"id": "r1"}], by="human")   # внесено без снимка отмены
            marked = self.human_marked(jp)
            bound = self.place(jp, "r1")["word_ids"]
            rep, _shown = repair()
            self.assertEqual(rep["plans"][0]["left"], [{"id": "r1", "why": LA.LEFT_NO_SNAPSHOT}])
            self.assertEqual(rep["results"][0]["fixed"], ["r2"])
            self.assertEqual((self.place(jp, "r1")["word_ids"], self.place(jp, "r1")["status"]), (bound, "resolved"))
            self.assertEqual(self.human_marked(jp), marked)

    def test_target_words_edited_after_migration(self):
        """Слова места правили после переноса: открытое место — человеку, закрытое правкой — слова его времени."""
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 0.5, 1.6, "подписали договоры", by="claude", resolve=False)
            rep, _shown = repair(apply=False)
            self.assertEqual(rep["plans"][0]["left"], [{"id": "r1", "why": LA.LEFT_WORDS_CHANGED}])
            self.assertEqual(list(rep["plans"][0]["fix"]), ["r2"])
        with record() as (jp, md, _version, _db, _rid):
            transcript.edit_span(jp, md, 0.5, 1.6, "подписали договоры", by="claude")
            rep, _shown = repair()
            self.assertEqual(rep["results"][0]["fixed"], ["r1", "r2"])
            self.assertEqual(self.texts(jp, self.place(jp, "r1")["word_ids"]), "подписали договоры")

    def test_not_confirmed_writes_nothing(self):
        import confirm

        def refuse(_lines, _args):
            raise confirm.NotConfirmed("нет")
        with record() as (_jp, _md, _version, db, rid):
            before = head(db, rid)
            with self.assertRaises(confirm.NotConfirmed):
                repair(approve=refuse)
            self.assertEqual(head(db, rid), before)
            self.assertEqual(backups(db), [])

    def test_cli_goes_through_confirmation(self):
        import confirm
        import rt
        with record() as (jp, _md, _version, db, _rid):
            buf = io.StringIO()
            with mock.patch.object(confirm, "require", side_effect=confirm.NotConfirmed("нужно подтверждение")), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(rt.main(["legacy-anchor-repair", "--apply"]), 2)
            self.assertEqual(backups(db), [])
            with mock.patch.object(confirm, "require", return_value="dialog") as asked, mock.patch("sys.stdout", buf):
                self.assertIn(rt.main(["legacy-anchor-repair", "--apply"]), (None, 0))
            self.assertEqual(asked.call_args[0][0], LA.REPAIR_ACTION)
            self.assertEqual(len(backups(db)), 1)
            self.assertEqual(self.texts(jp, self.place(jp, "r1")["word_ids"]), "подписали договор")


def file_bytes(db):
    """Байты базы и её служебных файлов SQLite (-wal, -shm, -journal); нет файла — None."""
    return {suffix: (Path(str(db) + suffix).read_bytes() if Path(str(db) + suffix).exists() else None)
            for suffix in ("", "-wal", "-shm", "-journal")}


class RepairReview(Case):
    """Находки Terra по №270 (T270-1…T270-5) и её сценарии приёмки 1–5, 9, 10 — на синтетике."""
    texts, card = staticmethod(Repair.texts), staticmethod(Repair.card)
    as_before_fix = Repair.as_before_fix

    def test_partial_answer_is_taken_back(self):
        """T270-1, сценарий 1: место привязано к «в» из «в срок», человек подтвердил «как есть» — отметка только на
        «в». После ремонта место открыто, ответ снят и в истории, «срок» не выглядит подтверждённым."""
        with record() as (jp, md, version, _db, _rid):
            self.as_before_fix(jp, md, version, "r2", option=0)
            self.assertEqual(self.human_marked(jp), ["в"])
            self.assertEqual(self.place(jp, "r2")["status"], "resolved")
            rep, shown = repair()
            self.assertIn("r2", rep["plans"][0]["reopen"])
            self.assertIn("не на все слова места", " ".join(shown[0]))
            self.assertEqual(rep["results"][0]["reopened"], ["r2"])
            self.assertEqual(self.human_marked(jp), [])
            self.assertEqual(self.place(jp, "r2")["status"], "open")
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в срок")
            old = self.card(jp, "r2")["history"][-1]
            self.assertEqual((old["answer"]["option"], old["applied"], old.get("reverted")), (0, False, True))

    def test_partial_answer_without_snapshot_left(self):
        with record() as (jp, md, _version, _db, _rid):
            transcript.apply_review(jp, md, [{"id": "r2"}], by="human")       # внесено без снимка отмены
            rep, _shown = repair()
            self.assertEqual(rep["plans"][0]["left"], [{"id": "r2", "why": LA.LEFT_PARTIAL_NO_SNAPSHOT}])
            self.assertEqual(self.texts(jp, self.place(jp, "r2")["word_ids"]), "в")

    def test_applied_and_waiting_answers_both_in_history(self):
        """T270-2, сценарий 2: «Другое» внесено на чужие слова, поверх ждёт «как есть» — оба в истории."""
        with record() as (jp, md, version, _db, _rid):
            self.as_before_fix(jp, md, version, "r1", option=1)
            self.answer(jp, version, "r1", option=0)
            self.assertIn("applied_answer", review_pack.answers_state(jp)["answers"]["r1"])
            repair()
            rows = [r for r in self.card(jp, "r1")["history"] if r.get("answer")]
            self.assertEqual([(r["answer"]["option"], r["applied"], r.get("reverted", False)) for r in rows],
                             [(1, False, True), (0, False, False)])
            state = review_pack.answers_state(jp)
            self.assertNotIn("r1", state["answers"])
            self.assertNotIn("r1", state.get("applied_answers") or {})
            self.assertEqual(self.place(jp, "r1")["status"], "open")

    def test_card_not_rebuilt_keeps_both_answers(self):
        """T270b-2: внесённое «Другое» на чужих словах и ждущее поверх «как есть»; карточку по верным словам собрать не
        удалось. Прежде ответ снимался, копия внесённого из ждущего ответа удалялась, а в историю не попадала: ремонт
        не трогает такое место, оба ответа на месте; другое место записи ремонтируется."""
        real = review_pack._card

        def card(T, data, it, q, context):
            return (None, "нужно 1–4 варианта") if it.get("id") == "r1" else real(T, data, it, q, context)
        with record() as (jp, md, version, _db, _rid):
            self.as_before_fix(jp, md, version, "r1", option=1)
            self.answer(jp, version, "r1", option=0)
            before = review_pack.answers_state(jp)
            words = transcript.load(jp)["segments"]
            with mock.patch.object(review_pack, "_card", side_effect=card):
                rep, _shown = repair()
            result = rep["results"][0]
            self.assertEqual(result["fixed"], ["r2"])
            self.assertEqual(result["reopened"], [])
            self.assertIn({"id": "r1", "why": LA.LEFT_CARD_NOT_REBUILT}, result["left"])
            after = review_pack.answers_state(jp)
            self.assertEqual(after["answers"]["r1"], before["answers"]["r1"])
            self.assertEqual(after["answers"]["r1"]["applied_answer"]["option"], 1)
            self.assertEqual(after["applied_answers"]["r1"], before["applied_answers"]["r1"])
            self.assertIn("r1", after["undo_snapshots"])
            self.assertEqual(transcript.load(jp)["segments"][0], words[0], "снят ответ на месте, которое не тронуто")
            self.assertFalse(self.place(jp, "r1").get(LA.REPAIRED))
            self.assertTrue(self.place(jp, "r2").get(LA.REPAIRED))
            self.assertEqual(self.card(jp, "r1")["rev"], 1)

    def test_new_answer_while_asking_writes_nothing(self):
        """T270-3 (по коду Terra 149d29b): пока человек отвечал, на карточке снимаемого ответа появился ждущий ответ —
        места и слова плана те же, но запись другая: ни резерва, ни ремонта."""
        with record() as (jp, md, version, db, rid):
            self.as_before_fix(jp, md, version, "r1", option=1)
            before = head(db, rid)

            def approve(_lines, _args):
                self.answer(jp, version, "r1", option=0)
                return "dialog"
            with self.assertRaises(LA.PlanChanged):
                repair(approve=approve)
            self.assertEqual(backups(db), [])
            self.assertEqual(head(db, rid)["source_revision"], before["source_revision"])
            self.assertFalse(report(db, rid)["repaired"])
            self.assertIn("applied_answer", review_pack.answers_state(jp)["answers"]["r1"])

    def test_new_answer_after_backup_writes_nothing(self):
        """T270b-1: ответ появился после резерва, до записи под замком — ремонт не пишет (резерв — состояние перед
        ремонтом, а не до этого ответа)."""
        with record() as (jp, md, version, db, rid):
            self.as_before_fix(jp, md, version, "r1", option=1)
            real, calls = LA.repair_plan, []

            def plan(store, recording_id):
                calls.append(recording_id)
                if len(calls) == 3:       # показ, сверка перед резервом, под замком
                    self.answer(jp, version, "r1", option=0)
                return real(store, recording_id)
            with mock.patch.object(LA, "repair_plan", side_effect=plan):
                rep, _shown = repair()
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(backups(db)), 1)
            self.assertIn(LA.PLAN_CHANGED, rep["stopped"]["error"])
            self.assertEqual(rep["results"], [])
            self.assertFalse(report(db, rid)["repaired"])
            state = review_pack.answers_state(jp)
            self.assertEqual(state["answers"]["r1"]["option"], 0)
            self.assertIn("r1", state["applied_answers"])

    def test_confirmation_names_per_record_criterion(self):
        """T270-4 (решение — критерий «по одной записи»): окно подтверждения говорит человеку, что общей транзакции нет."""
        with record() as (_jp, _md, _version, _db, _rid):
            _rep, shown = repair()
        text = " ".join(shown[0])
        self.assertIn("ремонтируются по одной, каждая — целиком или никак", text)
        self.assertIn("повторный запуск доделает", text)

    def test_change_while_asking_writes_nothing(self):
        """T270-3, сценарий 3: пока человек отвечал, слова места правили — план другой: ни резерва, ни ремонта."""
        with record() as (jp, md, _version, db, rid):
            def approve(_lines, _args):
                transcript.edit_span(jp, md, 3.35, 4.05, "в сроки", by="claude", resolve=False)
                return "dialog"
            with self.assertRaises(LA.PlanChanged):
                repair(approve=approve)
            self.assertEqual(backups(db), [])
            self.assertEqual(self.texts(jp, self.place(jp, "r1")["word_ids"]), "с вами")
            self.assertFalse(report(db, rid)["repaired"])

    def test_change_under_lock_stops_before_writing(self):
        """T270-3: план сверяется ещё раз под замком записи (после резерва)."""
        with record() as (jp, md, _version, db, rid):
            real, calls = LA.repair_plan, []

            def plan(store, recording_id):
                calls.append(recording_id)
                if len(calls) == 3:       # показ, сверка перед резервом, под замком
                    transcript.edit_span(jp, md, 3.35, 4.05, "в сроки", by="claude", resolve=False)
                return real(store, recording_id)
            with mock.patch.object(LA, "repair_plan", side_effect=plan):
                rep, _shown = repair()
            self.assertEqual(len(calls), 3)
            self.assertIn(LA.PLAN_CHANGED, rep["stopped"]["error"])
            self.assertEqual(rep["results"], [])
            self.assertEqual(len(backups(db)), 1)
            self.assertFalse(report(db, rid)["repaired"])
            self.assertIn("0 из 1", LA.stopped_text(rep))

    def test_failure_on_second_recording_stops_with_report(self):
        """T270-4, сценарий 4: две записи, сбой записи второй — первая отремонтирована целиком, вторая не тронута,
        отчёт есть; повторный запуск доделывает."""
        with record() as (jp, _md, _version, db, rid):
            jp2, _md2, _v2, rid2 = add_recording(db, Path(db).parent, "second.wav")
            real, calls = recordings.commit_recording_data, []

            def commit(*args, **kwargs):
                calls.append(args[1])
                if len(calls) == 2:
                    raise RuntimeError("обрыв")
                return real(*args, **kwargs)
            with mock.patch.object(recordings, "commit_recording_data", side_effect=commit):
                rep, _shown = repair()
            first, second = calls
            self.assertEqual(rep["stopped"]["recording_id"], second)
            self.assertIn("обрыв", rep["stopped"]["error"])
            self.assertEqual(len(rep["results"]), 1)
            self.assertTrue(rep["results"][0]["committed"])
            self.assertEqual(report(db, first)["repaired"], 2)
            self.assertEqual(report(db, second)["repaired"], 0)
            other = jp2 if second == rid2 else jp
            self.assertEqual(self.texts(other, self.place(other, "r1")["word_ids"]), "с вами")
            text = LA.stopped_text(rep)
            self.assertIn("1 из 2", text)
            self.assertIn("Эта запись не изменена", text)
            again, _shown = repair()
            self.assertNotIn("stopped", again)
            self.assertEqual((again["totals"]["fix"], again["totals"]["done"]), (2, 2))
            self.assertEqual(report(db)["repaired"], 4)
            self.assertIn(rid, (first, second))

    def test_failure_after_commit_is_reported(self):
        """T270-4: сбой выгрузки файлов после записи в базу — отчёт говорит, что внесено, а файлы не обновлены."""
        with record() as (_jp, _md, _version, db, rid):
            with mock.patch.object(recordings, "materialize_recording", side_effect=OSError("диск занят")):
                rep, _shown = repair()
            self.assertTrue(rep["results"][0]["committed"])
            self.assertIn("диск занят", rep["stopped"]["documents_error"])
            self.assertIn("внесён в базу", LA.stopped_text(rep))
            self.assertEqual(report(db, rid)["repaired"], 2)

    def test_confirm_off_does_not_repair(self):
        """T270-5, сценарий 5: confirm_mode: off ремонт не разрешает; отказ и отсутствие ответа — тоже."""
        import confirm
        import rt
        with record() as (_jp, _md, _version, db, rid):
            before = head(db, rid)
            with self.assertRaises(confirm.NotConfirmed) as ex:
                repair(approve=lambda _lines, _args: "off")
            self.assertEqual(str(ex.exception), LA.OFF_REFUSED)
            with mock.patch.object(confirm, "mode", return_value="off"), mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(rt.main(["legacy-anchor-repair", "--apply"]), 2)
            self.assertIn("confirm_mode: off", err.getvalue())
            with mock.patch.object(confirm, "mode", return_value="dialog"), \
                    mock.patch.object(confirm, "dialog_available", return_value=True), \
                    mock.patch.object(confirm, "ask_dialog", return_value=False), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(rt.main(["legacy-anchor-repair", "--apply"]), 2)
            self.assertEqual(head(db, rid), before)
            self.assertEqual(backups(db), [])

    def test_confirmation_bound_to_exact_plan(self):
        """T270-3, сценарий 5: подтверждение относится к точному плану — отпечаток с местами и их словами."""
        with record() as (_jp, _md, _version, db, rid):
            got = []

            def approve(_lines, args):
                got.append(args)
                return "terminal"
            repair(approve=approve)
            fix = got[0]["plans"][0]["fix"]
        self.assertEqual(set(fix), {"r1", "r2"})
        self.assertTrue(all(isinstance(ids, list) and ids for ids in fix.values()))
        self.assertEqual(got[0]["plans"][0]["recording_id"], rid)

    def test_repeat_adds_no_revision(self):
        """Сценарий 9: повторный запуск — без ревизий, резервов и снятия ответов."""
        with record() as (jp, md, version, db, rid):
            self.as_before_fix(jp, md, version, "r1", option=1)
            repair()
            after = head(db, rid)
            again, shown = repair()
            self.assertEqual((again["totals"]["fix"], again["totals"]["reopen"], shown), (0, 0, []))
            self.assertEqual(head(db, rid), after)
            self.assertEqual(len(backups(db)), 1)

    def test_plan_leaves_database_files_alone(self):
        """Сценарий 10: без --apply не меняются ни база, ни её служебные файлы, ни файлы записи."""
        with record() as (jp, md, _version, db, _rid):
            files = [Path(jp), Path(md)]
            before, docs = file_bytes(db), [p.read_bytes() for p in files]
            repair(apply=False)
            after = file_bytes(db)
            self.assertEqual([p.read_bytes() for p in files], docs, "файлы записи изменились")
            self.assertEqual(after[""], before[""], "база изменилась")
            # чтение базы в режиме WAL (как у всей программы, recordings.open_store) может оставить пустой -wal и
            # индекс -shm; записей в -wal нет, журнала отката нет
            self.assertIn(after["-wal"], (before["-wal"], b""))
            self.assertEqual(after["-journal"], before["-journal"])


if __name__ == "__main__":
    unittest.main()
