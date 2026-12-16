"""Пакет разбора: клипы сомнительных мест, вопросы и ответы. Manifest, ответы и результаты их применения
хранятся в базе записей.

Папка пакета: <подпапка результатов>/<имя записи>[.tag].review/
    clips/r5.mp3    клип места: запас до и после по причинам места, соседние места — общий звук (place_pads,
                    _listen_groups; mp3, моно, 64 кбит/с — играет везде, и на iPhone);
                    заменённая или дописанная карточка — clips/r5.r2.mp3 (upsert_cards)
    voice/          голосовые ответы (локальная страница и перенесённые из облака)
    cards.html      страница карточек (та же, что публикуется в облако)

Элемент manifest:
    id, rev (редакция карточки, с 1), t (чч:мм:сс), t1/t2 (время места в записи), clip (null — без звука),
    clip_t1/clip_t2 (место внутри клипа), clip_len (длина клипа, с: по ней клип режется заново), clip_heard_to (конец звучания места внутри клипа: до него место
    прослушивается), answer_span (собственный отрезок звука места в записи, без соседей: окно своего ответа),
    listen_with (места других карточек той же сборки в этом клипе: [{id, rev, t1, t2 — конец звучания места}]
    внутри клипа), history (прежние редакции с их ответами),
    speaker, text, reply (реплика с ⟦…⟧), before/after, reasons, voices,
    question, options [{label, decision: {speaker | text | status, note}}], recommended (номер варианта).
Ответ:
    {id, version, rev (у карточки с rev > 1), source: local|cloud, ts, kind: option|recommended|human|skip|free|repeat,
     option (номер), text (распознанный или набранный), audio (путь к голосовому ответу)}
Ответ на одно место из двух режимов: побеждает более поздний, расхождение — в conflicts (для человека).
Ответ с другой version (пакет пересобран) не принимается — в rejected. version — имя пакета: upsert_cards его не
меняет, а растит pack_rev; ответ на прежнюю редакцию карточки (rev) не принимается — «вопрос обновлён».

Запуск отдельно (распознавание голосовых ответов, нужно отдельным процессом, чтобы сервер MCP не держал модель):
    python review_pack.py recognize <файл> [<файл> ...]   → JSON {файл: текст}
"""
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from review_answers import (  # noqa: F401
    CARD_FP_FIELDS as _CARD_FP_FIELDS,
    card_fp as _card_fp,
    PLACE_DIVERGED,
    PLACE_READY,
    PLACE_WAITING,
    derive,
    mark_kept,
    new_decision,
    place_answers,
    place_seq,
    place_skip_why,
    in_force_answer,
    add_participant,
    participant_by_name,
    participants,
    place_summary,
    read_pack_state,
    row_answer,
    ANCHOR_CAUSE,
    ANCHOR_CONFLICT_WHY,
    ANCHOR_DETAIL_PREFIX,
    CAUSE_WHY,
    CONTRADICTION_STALE,
    FREE_OUTSIDE,
    FREE_OUTSIDE_CAUSE,
    FREE_OUTSIDE_WHY,
    HEARD_TOLERANCE,
    LEGACY_DECIDED_ACTION,
    LEGACY_ORIGIN,
    LISTEN_STALE,
    OLD_AMBIGUOUS_DETAIL,
    OLD_FREE_OUTSIDE,
    OLD_SOURCE_DETAIL,
    OLD_SOURCE_TEXTS,
    OUTCOME_REASONS,
    PAUSE_CONFIRM_REFUSAL,
    PREV_SOURCE_UNAVAILABLE,
    REBUILD_GROUPS,
    REPEAT_NOT_STORED,
    REV_STALE,
    REV_UNKNOWN,
    SOURCE_CONFLICT_WHY,
    SOURCE_UNAVAILABLE,
    SOURCE_UNAVAILABLE_CAUSE,
    UNDO_LEGACY,
    UNDO_UNAVAILABLE,
    _OPEN_PLACE_CLAUSES,
    _ORD,
    _QUIET_OUTCOMES,
    _add_answers,
    _answer_event,
    _answer_state,
    _answer_time,
    _answers_lock,
    _applied_map,
    _apply_free_locked,
    _audio_key,
    _desc,
    _heard_store,
    _last_place_event,
    _legacy_heard,
    _local_human,
    _merge_spans,
    _newer,
    _norm,
    _note_heard,
    _now,
    _place_words,
    _read_answers,
    _same,
    _seen_fp,
    _sig,
    _sig_hash,
    _write_answers,
    add_answers,
    answer_is_current,
    answer_states,
    answer_states_of,
    answer_touches_words,
    apply_free,
    card_order,
    card_rev,
    card_source_revision,
    confirms_check,
    decisions,
    detail_cause,
    free_answers,
    legacy_decided,
    manifest,
    mark_applied,
    match,
    numbered,
    outcome_cause,
    outcome_why,
    over_applied,
    pack_dir,
    place_heard,
    preflight_answers,
    previous_kept_text,
    recognize_files,
    remember_outcome_details,
    replaceable,
    rev_refusal,
    shown_detail,
    source_unavailable_ids,
    transcript_revisions,
    undo_unavailable_text,
)

# П2-9 (владелец 08.12: «больше после слова — меньше до», «по контексту»; числа — по пробной песочнице, PR):
# запас звука до места и после конца его звучания — по причинам места. Короткого звука «чистой речи» нет: шум и
# наложение программа у мест не мерит, а «говорят одновременно» ставится не всегда (T369-5)
PAD_DEFAULT = (1.5, 3.5)
PAD_OVERLAP = (3.0, 4.0)    # «говорят одновременно», «голоса близки»: нужно слышать и кто говорил до места
OVERLAP_REASONS = frozenset({"overlap", "voice"})
# край клипа посреди слова сдвигается к границе этого слова, если до неё не дальше 1 с: слово слышно целиком
SNAP_MAX = 1.0
# соседние места карточек одной сборки — общий звук: между ними не больше 3 слов и 3 с, а клип не длиннее 15 с
JOIN_WORDS = 3
JOIN_GAP = 3.0
MAX_SHARED_CLIP = 15.0
# конец звука места не дальше t2 + 5 с: слово до 5 с слышно целиком (самое длинное в пробной песочнице — 3,56 с),
# а ошибочный конец слова не растянет клип на десятки секунд (O363-1)
MAX_WORD_TAIL = 5.0
SR = 16000
HERE = Path(__file__).resolve().parent


# К-В3: новый ответ заменил внесённый в том же «Применить»; замена отказана — прежний ответ на месте
REPLACED = "прежний ответ заменён"
REPLACED_NOT_APPLIED = "прежний ответ снят, а новый не внесён — место снова открыто"
# К-В4 (решение владельца 1А, 26.11): новый не внёсся — прежний возвращён; строка хранится под карточкой до нового
# ответа на ней (решение 2А)
REPLACE_ROLLED_BACK = "прежний ответ возвращён, новый ждёт: измените его или нажмите «Вернуть как было»"


REPLACE_REFUSED = ("прежний ответ не заменён: после него стенограмма менялась. «Вернуть как было» снимет новый "
                   "ответ; если внесённый ответ неверен — скажите Claude: «исправь место карточки {n}»")
# К-18: снимок есть, но отмена отказана — после ответа стенограмма менялась
UNDO_LATER_EDIT = "после этого ответа стенограмма менялась — отмена станет возможной, если отменить более позднюю правку"
# К-2: примечание на карточке противоречия, когда ответ не применился
NOTE_NOT_WRITTEN = "примечание не записано: ответ не применён"
# что сделать человеку с ждущим ответом, чтобы пересборка стала возможной
REBUILD_EXIT = {
    "saved": "нажмите «Применить сохранённые ответы»",
    "revert_pending": "нажмите «Применить сохранённые ответы» или «Не отменять»",
    "pending_new": "нажмите «Применить сохранённые ответы» или «Вернуть как было»",
}
# ждущий новый ответ поверх внесённого без снимка: отменить нечем, выход — вернуть внесённый (В-1)
REBUILD_EXIT_NO_UNDO = "«Вернуть как было» на карточке"
WORDS_CHANGED = "слова этого места изменились после того, как собрали карточку"
NEXT_STEP_OPEN = "Скажите Claude: «дособери карточки» — вопрос обновится"
NEXT_STEP_CLOSED = ("Если текст верен — «Оставить как есть». Решить заново — скажите Claude: "
                    "«переоткрой место карточки {n} и дособери карточки»")


def _read(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write(p, obj):
    p = Path(p)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent,
                                     prefix=p.name + ".", suffix=".tmp", delete=False) as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        tmp = Path(f.name)
    try:
        for k in range(20):
            try:
                os.replace(tmp, p)
                return
            except PermissionError:
                time.sleep(0.05 * (k + 1))
        raise RuntimeError(f"не удалось записать {p}")
    finally:
        tmp.unlink(missing_ok=True)


def _ffmpeg():
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg не найден в PATH")
    return exe


def cut_clip(src, start, stop, out):
    """Клип записи от start до stop (с запасом уже: _clip_range, _listen_groups). -> начало клипа в записи."""
    s = max(0.0, start)
    subprocess.run([_ffmpeg(), "-y", "-loglevel", "error", "-ss", f"{s:.2f}", "-to", f"{stop:.2f}",
                    "-i", str(src), "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "64k", str(out)],
                   check=True)
    return s


# Поля карточки, по которым её замена считается тем же вопросом (повтор ничего не пишет). Контекст соседних
# реплик (reply/before/after) сюда не входит: правка соседнего места не делает вопрос другим.
# Копии для «Не отменять» нужны только живому ответу, не ответу в истории карточки.
_ANSWER_PRIVATE = ("applied_answer", "keep_request")
# В облако не уходит и путь к голосовому файлу на этом компьютере (в нём имя пользователя Windows):
# облачный голос идёт через audio_id, страница поле audio не читает.
# human_note — примечание человека на карточке противоречия (PR 13б): остаётся на этом компьютере
_ANSWER_LOCAL = _ANSWER_PRIVATE + ("audio", "human_note")
# Кто отвечал и решал (участник, пользователь установки: код и имя) — только на ноутбуке (Р4, решение Архитектора №7):
# облачная выгрузка убирает эти поля на любой глубине — в ответах, применённых ответах, истории карточек и исходах мест
_CLOUD_PEOPLE = frozenset(("author_ref", "initiated_by", "author_user_id", "user_name_snapshot", "confirmed_by"))


def _without_people(value):
    """Копия данных для облака без полей, по которым видно, кто отвечал и решал (_CLOUD_PEOPLE)."""
    if isinstance(value, dict):
        return {k: _without_people(v) for k, v in value.items() if k not in _CLOUD_PEOPLE}
    if isinstance(value, list):
        return [_without_people(v) for v in value]
    return value


# Состояние сбойного прохода (asr_problem.state) в вопросе карточки — по-русски; служебное имя не выводится.
ASR_STATE_RU = {"error": "сбой распознавания",
                "empty_unknown": "модель не выдала слов, неизвестно, была ли здесь речь",
                "filtered": "распознанный текст целиком удалён очисткой"}
ASR_STATE_UNKNOWN_RU = "результат неполон или неизвестен"


# Вопрос новой редакции карточки, чей ответ применён, а место осталось открытым (PR 13б, applied_open).
OPEN_AFTER_ANSWER = "Ответ применён, место осталось открытым. "


def open_after_answer_cards(json_path, ids, due=None, report=None):
    """Новая редакция карточек ids (механизм 13а, upsert_cards): вопрос прежний с OPEN_AFTER_ANSWER в начале.
    Повтор ничего не пишет: вопрос с этим началом уже стоит. -> id заменённых карточек.
    due — id, которые нужно перепроверить под замком ответов (К-15): кандидат отобран без замка, а страница
    могла за это время изменить ответ; заменяется, только если open_after_answer_due ещё верно.
    report (dict) получает answers_not_carried — ответы на прежнюю редакцию, которые не применены."""
    items = {it.get("id"): it for it in (manifest(json_path) or {}).get("items") or []}
    cards = [{**{k: items[aid].get(k) for k in ("question", "options", "recommended", "answer_mode", "note",
                                                 "overlap_card")
                 if items[aid].get(k) is not None}, "id": aid, "open_after_answer": True}
             for aid in ids if aid in items]
    if not cards:
        return []
    recheck = set(due or ())
    rep = upsert_cards(json_path, cards, why="ответ применён, место осталось открытым",
                       only_if=(lambda store, aid: aid not in recheck or open_after_answer_due(store, aid))
                       if recheck else None)
    if report is not None and rep.get("answers_not_carried"):
        report["answers_not_carried"] = (report.get("answers_not_carried") or []) + rep["answers_not_carried"]
    return [row["id"] for row in rep.get("replaced") or []]


def open_after_answer_due(store, aid):
    """К-15: на место с применённым ответом, после которого место осталось открытым (последнее событие этого
    ответа — applied_open), сохранён другой ответ, ждущий отмены прежнего (pending_new, revert): замена карточки
    не состоялась, и следующее «Применить» должно её сделать."""
    applied_sig = _applied_map(store).get(aid)
    answer = (store.get("answers") or {}).get(aid)
    if not applied_sig or not answer or over_applied(answer, applied_sig) not in ("pending_new", "revert"):
        return False
    digest = hashlib.sha256(json.dumps(applied_sig, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8")).hexdigest()
    for row in reversed(store.get("application_events") or []):
        if row.get("id") == aid and row.get("answer_sig_sha256") == digest:
            return row.get("outcome") == "applied_open"
    return False


def open_after_answer_ids(store):
    """Места, где замена карточки после applied_open не состоялась и ждёт следующего «Применить» (К-15)."""
    return sorted(aid for aid in (store.get("answers") or {}) if open_after_answer_due(store, aid))


def _when(at):
    """«2026-11-25T10:05:00Z» → «25.11 10:05» (UTC)."""
    at = str(at or "")
    return f"{at[8:10]}.{at[5:7]} {at[11:16]}" if len(at) >= 16 else ""


def _who(T, row):
    who = "человек" if row.get("by") == "human" else "агент"
    via = T.CONTRADICTION_VIA_RU.get(row.get("via")) or ("оставлено человеку" if row.get("via") == "held" else "")
    card = row.get("card") if row.get("via") in (None, "card") else None
    return ", ".join(x for x in (who, via + (f" {card}" if card else ""), _when(row.get("at"))) if x)


def recognized_text(words):
    """Как распознано: `model` слова или его текст, как прежде. Правленое слово с пустым `model` распознавание не
    давало (вставка, слова 2..m замены, Ф234-11б): оно в «как распознано» не входит."""
    return " ".join(w.get("model") or w["w"] for w in words if not (w.get("edited") and w.get("model") == ""))


def _contradiction_options(T, data, it):
    """Варианты карточки противоречия (PR 13б): «Оставить подтверждённое», «Принять новое» на каждое
    предложение (последние), «Как распознано» — только если отличается от обоих. Не больше четырёх."""
    record = it["contradiction"]
    confirmed = record.get("confirmed") or {}
    proposals = [p for p in record["proposals"] if (p.get("text") or "").strip()]
    words = _place_words(data, it)
    raw = recognized_text(words)
    raw_needed = bool(raw) and raw != confirmed.get("text") and raw not in [p["text"] for p in proposals]
    opts = [{"label": f"Оставить подтверждённое: «{confirmed.get('text', '')}» ({_who(T, confirmed)})",
             "decision": {"contradiction": "keep"}}]
    for p in proposals[-(2 if raw_needed else 3):]:
        opts.append({"label": f"Принять новое: «{p['text']}» ({_who(T, p)}" +
                          (f"; причина: {p['note']}" if p.get("note") else "") + ")",
                     "decision": {"text": p["text"], "contradiction": "accept", "proposal": p["key"],
                                  **({"speaker": p["speaker"]} if p.get("speaker") else {})}})
    if raw_needed:
        opts.append({"label": f"Как распознано: «{raw}»", "decision": {"text": raw, "contradiction": "raw"}})
    return opts


def _contradiction_question(T, data, it):
    record = it["contradiction"]
    last = record["proposals"][-1]
    current = " ".join(w["w"] for w in _place_words(data, it))
    return (f"Вы подтвердили «{(record.get('confirmed') or {}).get('text', '')}». "
            f"Предложено «{last.get('text', '')}» ({_who(T, last)}). Сейчас в стенограмме: «{current}». "
            "Что верно?")


def contradiction_cards(json_path, ids, why="противоречие"):
    """Карточки мест с противоречием в открытом пакете (механизм 13а, upsert_cards).
    why — причина замены в истории карточки (К-20: «слова изменились после показа» при устаревшем выборе).
    -> {id: "added" | "updated" | "unchanged" | "pending"}; pending — пакета нет, карточка появится при сборке."""
    if not ids:
        return {}
    if not manifest(json_path):
        return {rid: "pending" for rid in ids}
    rep = upsert_cards(json_path, [{"id": rid} for rid in ids], why=why)
    out = {rid: "unchanged" for rid in rep.get("unchanged") or []}
    out.update({row["id"]: "added" for row in rep.get("added") or []})
    out.update({row["id"]: "updated" for row in rep.get("replaced") or []})
    out.update({row["id"]: "pending" for row in rep.get("skipped") or []})
    return out


def _card(T, data, it, q, context):
    """Карточка пакета для места it по вопросу q — без клипа; одна для build и upsert_cards.
    -> (карточка, (t1, t2, начало и конец клипа места, конец звучания места)) или (None, причина пропуска)."""
    from priority import card_priority

    opts = q.get("options") or []
    gap = T.gap_interval(it) if T.is_gap_place(it) else None
    contradiction = T.contradiction_pending(it)
    if contradiction:
        opts = _contradiction_options(T, data, it)
    elif gap:
        # Пропуск (В7): кнопки прослушивания вместо вариантов агента; «как есть» на паузе не показывается.
        opts = ([{"label": T.LISTEN_WORDS, "decision": {"listened": "words"}}] if T.pause_words(data, *gap)
                else []) + [{"label": T.LISTEN_SILENCE, "decision": {"listened": "silence"}},
                            {"label": T.LISTEN_INTERJECTIONS, "decision": {"listened": "interjections"}}]
    elif it.get("asr_problem"):
        opts = [{"label": "Я прослушал: слова в стенограмме верны", "decision": {"listened": "words"}},
                {"label": "Я прослушал: здесь тишина", "decision": {"listened": "silence"}}]
    else:
        opts = [{**o, "decision": {k: v for k, v in (o.get("decision") or {}).items() if k != "listened"}}
                for o in opts]
    if not 1 <= len(opts) <= 4:
        return None, "нужно 1–4 варианта"
    t1, t2 = float(it.get("t1", it["t"])), float(it.get("t2", it["t"]))
    row = _context(T, data, it)
    loc = T._find_span(data, it)
    target_words = data["segments"][loc[0]]["words"][loc[1]:loc[2]] if loc else []
    if contradiction:
        # цель карточки противоречия — слова предложения: выбор и свой текст ложатся только на них
        target_words = _place_words(data, it)
    ids = [w.get("word_id") for w in target_words]
    # Пропуск ссылается на слова временем паузы: ID соседнего слова в карточку не попадают (PR 6а).
    target = {"word_ids": ids} if ids and all(ids) and len(set(ids)) == len(ids) \
        and not T.is_gap_place(it) else {}
    question = q.get("question") or "Как правильно?"
    if it.get("asr_problem"):
        problem = it["asr_problem"]
        models = ((data.get("quality") or {}).get("asr_run") or {}).get("models") or {}
        names = [(models.get(key) or {}).get("id") or key for key in problem.get("words_from") or []]
        model = (models.get(problem.get("model")) or {}).get("id") or problem.get("model") or "ASR"
        if problem.get("state") == "disagreement":
            question = "Модели распознали по-разному (" + ", ".join(dict.fromkeys([str(model), *names])) + ")"
        else:
            question = (str(model) + ": " + ASR_STATE_RU.get(problem.get("state"), ASR_STATE_UNKNOWN_RU) +
                        ("; слова других проходов: " + ", ".join(names) if names else ""))
        question += ". Прослушайте весь интервал и подтвердите только то, что вы действительно услышали."
    if contradiction:
        question = _contradiction_question(T, data, it)
    if q.get("open_after_answer") and not question.startswith(OPEN_AFTER_ANSWER):
        question = OPEN_AFTER_ANSWER + question
    note = q.get("note")
    if not note and it.get("merged_voice"):
        note = it.get("note")
    manifest_item = {
        "id": it["id"], "rev": 1, "t": T.hms(it["t"]), "t1": round(t1, 2), "t2": round(t2, 2),
        **target,
        "clip": None, "clip_t1": None, "clip_t2": None,
        "speaker": it.get("speaker"), "text": it.get("text"),
        "reply": row.get("reply"), "before": row.get("before"), "after": row.get("after"),
        "reasons": it.get("reasons"), "voices": it.get("voices"),
        "question": question,
        "options": [{"label": str(o.get("label", "")), "decision": o.get("decision") or {}} for o in opts],
        "recommended": None if it.get("asr_problem") or gap or contradiction else q.get("recommended"),
        "note": note, "priority": card_priority(it, context)}
    if it.get("place_uid"):
        # код места (блок Р, TR-3): ответ несёт его от показа до записи; в отпечаток вопроса не входит
        manifest_item["place_uid"] = it["place_uid"]
    if contradiction:
        # варианты привязаны к словам, которые видел человек: ответ сверяется с ними при «Применить»
        manifest_item["seen_fp"] = _seen_fp(data, it)
    # отпечаток слов интервала на момент сборки: кнопка прослушивания годна, пока они не изменились. У пропуска
    # и у «модели расходятся» / сбоя прохода (К-5) — по интервалу места: правка другого места кнопку не отклоняет
    listen = gap or (T.gap_interval(it) if it.get("asr_problem") else None)
    if listen:
        manifest_item["listen_fp"] = T._listening_fingerprint(T._interval_words(data, *listen))
    if it.get("asr_problem"):
        # К-6: чип карточки различает расхождение моделей и сбой прохода; в отпечаток вопроса не входит
        manifest_item["asr_state"] = it["asr_problem"].get("state")
    speaker_only = it.get("merged_voice") and it.get("reasons") == ["voice"]
    if (q.get("answer_mode") == "speaker" or speaker_only) and not it.get("asr_problem"):
        # подтверждение говорящего: свободный ответ не становится текстом реплики (freeform.card_edits)
        manifest_item["answer_mode"] = "speaker"
    # Карточка «Наложение» (PR-3): окно зоны от нейтральной сборки (core._overlap_card_question) —
    # необязательное поле; его слова обязаны ещё жить в нынешних сегментах, иначе карточка обычная.
    # Входит в отпечаток вопроса (CARD_FP_FIELDS): смена окна снимает прежний ответ.
    overlap_card = q.get("overlap_card") if isinstance(q.get("overlap_card"), dict) else None
    if overlap_card:
        alive = {w.get("word_id") for s in data.get("segments") or [] for w in s.get("words") or []}
        words = overlap_card.get("words") if isinstance(overlap_card.get("words"), list) else []
        if words and all(isinstance(w, dict) and isinstance(w.get("word_id"), str) and w["word_id"] in alive
                         and isinstance(w.get("w"), str) for w in words):
            manifest_item["overlap_card"] = overlap_card
            manifest_item["answer_mode"] = "overlap"
        else:
            overlap_card = None
    automation_diagnostic = _automation_diagnostic(data, it)
    if automation_diagnostic:
        manifest_item["diagnostic_id"] = automation_diagnostic["id"]
        manifest_item["automation_diagnostic"] = automation_diagnostic
    # конец звука — по словам места; у пропуска и «модели расходятся» / сбоя прохода — и по словам всего интервала
    # прослушивания (как кнопка прослушивания), а не одной реплики _find_span (T363-1)
    clip_words = list(target_words)
    if gap:
        clip_words += [w for _si, _k, w in T.pause_words(data, *gap)]
    elif listen:
        clip_words += T._interval_words(data, *listen)
    end = _clip_end(t2, clip_words)
    start, stop = _clip_range(data, t1, end, place_pads(it))
    if manifest_item.get("overlap_card"):
        # клип карточки «Наложение» охватывает окно зоны: отрезок звука шире, но times[0] остаётся
        # t1 места — потребители (clip_t1, listen_with, перерезка клипа) считают его началом места;
        # начало окна живёт в overlap_card, а не в times
        ov = [w for w in manifest_item["overlap_card"]["words"]
              if isinstance(w.get("s"), (int, float)) and isinstance(w.get("e"), (int, float))]
        if ov:
            ov_start = min(t1, min(w["s"] for w in ov))
            ov_end = max(end, max(w["e"] for w in ov))
            if ov_start != t1 or ov_end != end:
                start, stop = _clip_range(data, ov_start, ov_end, place_pads(it))
    # окно своего ответа — собственный отрезок места, не общий клип с местами соседей (O369-N1)
    manifest_item["answer_span"] = [start, stop]
    return manifest_item, (t1, t2, start, stop, end)


def place_pads(it):
    """Запас звука (до, после) места (П2-9): наложение или близкие голоса — больше и до места, остальное —
    PAD_DEFAULT. После — всегда больше, чем до."""
    return PAD_OVERLAP if set(it.get("reasons") or []) & OVERLAP_REASONS else PAD_DEFAULT


def _timed_words(data):
    out = []
    for seg in data.get("segments") or []:
        for w in seg.get("words") or []:
            s, e = w.get("s"), w.get("e")
            if all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in (s, e)):
                out.append((float(s), float(e)))
    return out


def _clip_range(data, t1, end, pad):
    """Отрезок клипа места: t1 − до … end + после; край посреди слова — к границе слова, не дальше SNAP_MAX."""
    start, stop = max(0.0, t1 - pad[0]), end + pad[1]
    for s, e in _timed_words(data):
        if s < start < e and start - s <= SNAP_MAX:
            start = s
        if s < stop < e and e - stop <= SNAP_MAX:
            stop = e
    return round(start, 2), round(stop, 2)


def _listen_groups(data, parts):
    """П2-9: соседние места карточек одной сборки слушаются одним звуком. parts — [(карточка, times)].
    Места соседние, если между концом звучания одного и началом другого не больше JOIN_WORDS слов и JOIN_GAP с;
    общий клип группы — от начала первого до конца последнего, не длиннее MAX_SHARED_CLIP (иначе новая группа).
    -> times для нарезки по порядку parts; карточкам группы пишется listen_with (места других внутри клипа)."""
    words = _timed_words(data)
    order = sorted(range(len(parts)), key=lambda n: (parts[n][1][0], parts[n][1][1]))
    groups = []
    for n in order:
        t1 = parts[n][1][0]
        if groups:
            g = groups[-1]
            sound_end = max(parts[m][1][4] for m in g)       # конец звучания мест группы (_clip_end)
            between = sum(1 for s, e in words if s >= sound_end - 0.01 and e <= t1 + 0.01)
            span = max(parts[m][1][3] for m in g + [n]) - min(parts[m][1][2] for m in g + [n])
            if between <= JOIN_WORDS and t1 - sound_end <= JOIN_GAP and span <= MAX_SHARED_CLIP:
                g.append(n)
                continue
        groups.append([n])
    out = [times for _item, times in parts]
    for g in groups:
        if len(g) < 2:
            continue
        start = min(parts[m][1][2] for m in g)
        stop = max(parts[m][1][3] for m in g)
        for m in g:
            item, (t1, t2, _start, _stop, end) = parts[m]
            out[m] = (t1, t2, start, stop, end)
            # t2 соседа — конец звучания его места (T369-1): у места из одного слова t2 — начало слова
            item["listen_with"] = [{"id": parts[o][0]["id"], "rev": card_rev(parts[o][0]),
                                    "t1": round(parts[o][1][0] - max(0.0, start), 2),
                                    "t2": round(parts[o][1][4] - max(0.0, start), 2)} for o in g if o != m]
    return out


def _clip_end(t2, words):
    """Конец звучания места для нарезки клипа: t2 или конец последнего слова места, что позже. У места из одного
    слова t2 — начало слова, и слово длиннее запаса после места иначе обрезалось бы (П2-4). t1/t2 карточки и её отпечаток
    от этого не меняются. Место без слов (пауза без слов) — t2, как раньше. Не дальше t2 + MAX_WORD_TAIL."""
    ends = [w.get("e") for w in words]
    ends = [float(e) for e in ends if isinstance(e, (int, float)) and not isinstance(e, bool) and math.isfinite(e)]
    return min(max([t2, *ends]), t2 + MAX_WORD_TAIL)


def _attach_clip(item, times, src, clip, pd, strict):
    """Нарезать клип карточки. strict (build) — ошибка наружу, как раньше; иначе карточка остаётся без звука."""
    t1, t2, start, stop, end = times
    try:
        if not src.is_file():
            raise RuntimeError(f"исходная запись не найдена: {src}")
        s0 = cut_clip(src, start, stop, clip)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if strict:
            raise
        Path(clip).unlink(missing_ok=True)
        return item
    item.update(clip=Path(clip).relative_to(pd).as_posix(), clip_t1=round(t1 - s0, 2), clip_t2=round(t2 - s0, 2),
                clip_heard_to=round(max(t2, end) - s0, 2), clip_len=round(stop - s0, 2))
    if item.get("listen_with") and s0 != max(0.0, start):     # отметки соседей — от начала клипа, как clip_t1
        item["listen_with"] = [{**w, "t1": round(w["t1"] + max(0.0, start) - s0, 2),
                                "t2": round(w["t2"] + max(0.0, start) - s0, 2)} for w in item["listen_with"]]
    return item


def rebuild_group(state):
    """Группа состояния ответа для пересборки пакета (REBUILD_GROUPS); неизвестное — «ждёт»."""
    return next((name for name, states in REBUILD_GROUPS.items() if state in states), "waiting")


def _rebuild_exit(row):
    if row["state"] == "pending_new" and row.get("undo") is False:
        return REBUILD_EXIT_NO_UNDO
    return REBUILD_EXIT.get(row["state"], "примените ответ")


class RebuildRefused(RuntimeError):
    """Пересборка пакета отказала: в нём есть ответы, ждущие «Применить». waiting — [{card, id, state}]."""

    def __init__(self, waiting):
        self.waiting = waiting
        rows = "; ".join(f"карточка №{w['card']} ({w['id']}) — {_rebuild_exit(w)}" for w in waiting)
        super().__init__("Пакет карточек не пересобран: в нём есть ответы, ждущие «Применить», пересборка "
                         f"потеряла бы их. {rows}. Потом соберите пакет снова.")


def rebuild_check(store, man):
    """Что пересборка сделает с ответами пакета по его состоянию store и manifest man (только ответы текущей
    редакции карточек). -> {"waiting", "unapplicable": [{card, id, state}], "undo_lost": N} — N применённых
    ответов со снимком отмены: после пересборки отменить их со страницы будет нельзя."""
    snapshots = store.get("undo_snapshots") or {}
    out = {"waiting": [], "unapplicable": [], "undo_lost": 0}
    for aid, row in answer_states_of(store, man).items():
        group = rebuild_group(row["state"])
        if group == "applied":
            out["undo_lost"] += aid in snapshots
        elif group in ("waiting", "unapplicable"):
            out[group].append({"card": row["card"], "id": aid, "state": row["state"]})
            if group == "waiting" and row.get("undo") is False:
                out[group][-1]["undo"] = False      # без снимка: выход из ожидания — «Вернуть как было»
    for rows in (out["waiting"], out["unapplicable"]):
        rows.sort(key=lambda r: (r["card"] is None, r["card"] or 0, str(r["id"])))
    return out


def check_rebuild(json_path):
    """Ранняя проверка перед пересборкой (до резки клипов): RebuildRefused, если есть ждущие ответы.
    build повторяет её под замком ответов."""
    import recordings
    store = read_pack_state(json_path)
    rep = rebuild_check(store, store.get("manifest") or {})
    if rep["waiting"]:
        raise RebuildRefused(rep["waiting"])
    return rep


def _same_question(old, new):
    """Тот же вопрос (поля _CARD_FP_FIELDS). Если у прежней карточки нет ключа listen_fp (пакеты до К-5: у
    карточек «модели расходятся» его не было), а у новой есть, он не сравнивается. Только в эту сторону: смена
    отпечатка у карточек с ключом и пропажа ключа — другой вопрос."""
    skip = ("listen_fp",) if "listen_fp" in new and "listen_fp" not in old else ()
    return _card_fp(old, skip) == _card_fp(new, skip)


def build(json_path, items, base_url_note=None, portion=None):
    """items: [{id, question, options: [{label, decision}], recommended, answer_mode?}] — вопросы Claude
    по местам review. answer_mode="speaker" — карточка подтверждения говорящего: свой ответ на ней
    применяется только как решение о говорящем (имя или «Имя: точные слова»), иначе — человеку.
    -> отчёт. Пересборка меняет version: ответы на прежние вопросы не применятся.
    Заменить или дописать карточки, не меняя version и не теряя ответов, — upsert_cards.
    При хранении в базе (PR 17-Б): есть ответы, ждущие «Применить», — RebuildRefused; проверка и запись идут под
    замком ответов, клипы режутся до него в свою папку, при отказе или ошибке она удаляется. В отчёте —
    unapplicable и undo_lost (rebuild_check). portion — отметка порции по минутам (РАР-5.1, решение 7) в manifest:
    по ней страница показывает счётчики объёма работы (pack_counters)."""
    import transcript as T
    data = T.load(json_path)
    src = Path(data.get("file") or "")
    if not src.exists():
        raise RuntimeError(f"исходная запись не найдена: {src}")
    review = {it["id"]: it for it in data.get("review") or []}
    pd = pack_dir(json_path)
    clips_dir = pd / "clips" / uuid.uuid4().hex
    clips_dir.mkdir(parents=True, exist_ok=True)
    try:
        return _build_pack(json_path, items, T, data, src, review, pd, clips_dir, portion)
    except BaseException:
        shutil.rmtree(clips_dir, ignore_errors=True)
        raise


def _same_dir(a, b):
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def page_marks(data, pd):
    """Различимость страниц карточек (08.12.2026, ops research/2026-12-08-pages-distinct, PD‑1, PD‑5) -> поля manifest:
    page_key — ключ цвета страницы: хэш папки пакета (запись и установка), самого пути в manifest нет;
    install_label — имя папки данных, если это не стандартная папка по фактическому пути (T367-1: нестандартная папка
    с тем же именем тоже получает метку); две установки одной записи различимы текстом;
    recorded_at (ГГГГ-ММ-ДД) и duration (ЧЧ:ММ:СС) — только если они уже есть в стенограмме, звук не читается."""
    import buildinfo
    import paths
    out = {"page_key": hashlib.sha256(os.path.normcase(str(Path(pd).resolve())).encode("utf-8")).hexdigest()[:12]}
    if paths.DATA_DIR.name and not _same_dir(paths.DATA_DIR, buildinfo.standard_data_directory()):
        out["install_label"] = paths.DATA_DIR.name
    recorded = data.get("recorded_at")
    if isinstance(recorded, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", recorded.strip()[:10]):
        out["recorded_at"] = recorded.strip()[:10]
    duration = data.get("duration")
    if isinstance(duration, str) and re.fullmatch(r"\d{1,3}:\d{2}:\d{2}", duration.strip()):
        out["duration"] = duration.strip()
    return out


PAGE_COLORS = 6                       # длина PAGE_COLORS в cards.html
PAGE_COLORS_FILE = "review-page-colors.json"


def page_color(old_man, page_key):
    """AL367-3: номер цвета страницы (0…PAGE_COLORS-1) — при сборке пакета, чтобы рядом открытые страницы не совпали
    цветом. Пересборка того же пакета — прежний номер (из прежнего manifest или из списка выданных по ключу).
    Новый пакет — первый номер, не занятый последними PAGE_COLORS пакетами этой папки данных (если заняты все —
    номер самого давнего из них). Список выданных — paths.DATA_DIR/PAGE_COLORS_FILE. O367-1: цвет никогда не мешает
    сборке — любой сбой чтения или записи списка (в том числе битый UTF-8) — None: страница возьмёт цвет по ключу."""
    old = (old_man or {}).get("page_color")
    if isinstance(old, int) and 0 <= old < PAGE_COLORS:
        return old
    try:
        return _next_page_color(page_key)
    except Exception:
        return None


def _next_page_color(page_key):
    import paths
    path = paths.DATA_DIR / PAGE_COLORS_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (OSError, ValueError):                # ValueError: и битый JSON, и битый UTF-8
        raw = []
    recent = [r for r in raw if isinstance(r, list) and len(r) == 2
              and isinstance(r[1], int) and 0 <= r[1] < PAGE_COLORS] if isinstance(raw, list) else []
    known = [c for k, c in recent if k == page_key]
    if known:
        return known[-1]
    last = [c for _, c in recent[-PAGE_COLORS:]]
    color = next((c for c in range(PAGE_COLORS) if c not in last), last[0] if last else 0)
    _write(path, (recent + [[page_key, color]])[-PAGE_COLORS * 4:])
    return color


def _build_pack(json_path, items, T, data, src, review, pd, clips_dir, portion=None):
    import vocab
    context = vocab.priority_context(data)
    out, skipped, parts = [], [], []
    listed = {q.get("id") for q in items}
    items = list(items) + [{"id": i["id"]} for i in data.get("review") or []
                           if T.contradiction_pending(i) and i.get("id") not in listed]
    for q in items:
        it = review.get(q.get("id"))
        if not it:
            skipped.append({"id": q.get("id"), "why": "нет такого места"})
            continue
        manifest_item, times = _card(T, data, it, q, context)
        if manifest_item is None:
            skipped.append({"id": it["id"], "why": times})
            continue
        parts.append((manifest_item, times))
    for n, ((manifest_item, _own), times) in enumerate(zip(parts, _listen_groups(data, parts))):
        out.append(_attach_clip(manifest_item, times, src, clips_dir / f"{n}.mp3", pd, strict=True))
    body = json.dumps(out, ensure_ascii=False, sort_keys=True)
    version = time.strftime("%Y%m%d%H%M%S-") + hashlib.sha1(body.encode()).hexdigest()[:6]
    man = {"version": version, "pack_rev": 0, "audio": src.name,
           "audio_sha256": data.get("audio_sha256"),
           "recording_id": data.get("recording_id"), "source_revision": data.get("source_revision"),
           "speakers": data.get("speakers"), "created": _now(),
           "clips_dir": clips_dir.relative_to(pd).as_posix(), "items": out, **page_marks(data, pd)}
    if portion:
        man["portion"] = portion
    # в базе состояние пакета читается, проверяется и пишется под замком ответов: ответ, сохранённый страницей
    # после ранней проверки, виден здесь (PR 17-Б); порядок замков — ответы, затем запись, как у upsert_cards
    with _answers_lock(json_path):
        return _build_write(json_path, data, pd, clips_dir, out, skipped, version, man)


def _build_write(json_path, data, pd, clips_dir, out, skipped, version, man):
    ans = _read_answers(json_path, {})
    guard = rebuild_check(ans, ans.get("manifest") or {})
    if guard["waiting"]:
        raise RebuildRefused(guard["waiting"])
    old = ans.get("manifest") or {}
    if man.get("portion") and old.get("recording_id") == data.get("recording_id"):
        why = portion_gate(ans, old, data)
        if why:
            raise PortionRefused(why)
    if ans.get("_expected_versions") != {
            "source_revision": data.get("source_revision"),
            "review_revision": data.get("review_revision")}:
        import storage
        raise storage.Conflict("recording changed while building review pack")
    color = page_color(old, man.get("page_key"))   # O367-4: после проверок — когда сборка точно идёт
    if color is not None:
        man["page_color"] = color
    if ans.get("version") != version:          # прежние ответы — к прежним вопросам; храним для истории
        expected_versions = ans.get("_expected_versions")
        # прослушанные отрезки — факт о звуке записи, не о вопросах: переходят в новый пакет (раздел 10)
        heard = _heard_carried(ans, man)
        # ответы и решения — строки таблиц, остаются; в силе на новых вопросах ничего нет (план Р, 2.2)
        ans = {"version": version, "heard": heard, "decisions": list(ans.get("decisions") or []), "in_force": {}}
        if expected_versions is not None:
            ans["_expected_versions"] = expected_versions
    ans["version"] = version
    ans["manifest"] = man
    _write_answers(json_path, ans)
    shutil.copyfile(HERE / "cards.html", pd / "cards.html")
    rep = {"pack": str(pd), "version": version, "items": len(out), "skipped": skipped,
           "clips_bytes": sum(f.stat().st_size for f in clips_dir.glob("*.mp3"))}
    rep.update(unapplicable=guard["unapplicable"], undo_lost=guard["undo_lost"])
    return rep


def upsert_cards(json_path, cards, *, why, actor="system", only_if=None, reverted=()):
    """Заменить или дописать карточки в собранном пакете, не меняя version и не трогая ответы других карточек.
    cards — вопросы в виде build. Новая карточка дописывается в конец (rev 1). Заменённая получает rev + 1;
    прежняя редакция с её ответом уходит в history карточки, снимок отмены и отметка применения прежнего
    ответа снимаются: новый вопрос отвечается заново. Тот же вопрос (те же поля _CARD_FP_FIELDS) ничего не
    пишет. Клип — <id>.r<rev>.mp3, прежние не затираются; нет аудио или клип не нарезался — карточка без звука.
    Одна запись состояния на вызов; pack_rev + 1, если что-то изменилось.
    only_if(store, id) — условие замены, проверяемое под замком ответов; не выполнено — id в not_due.
    reverted — id карточек, чей внесённый ответ уже снят (ремонт привязки S24): в истории он «не применён».
    -> {"version", "pack_rev", "written", "added", "replaced", "unchanged", "skipped", "not_due"?,
        "answers_not_carried"?}"""
    import recordings
    with recordings.operation_for_document(json_path, actor):
        with _answers_lock(json_path):
            return _upsert_cards_locked(json_path, cards, why, only_if, frozenset(reverted))


def _pack_clips_dir(man):
    """Папка клипов пакета относительно папки пакета: из manifest, у пакетов до PR 13а — по клипам карточек."""
    if man.get("clips_dir"):
        return man["clips_dir"]
    for it in man.get("items") or []:
        if it.get("clip"):
            return Path(it["clip"]).parent.as_posix()
    return "clips/" + uuid.uuid4().hex


def _free_clip_name(folder, aid, rev):
    """<id>.r<rev>.mp3; если такой файл уже есть (архивный manifest прежней версии), имя с уникальным хвостом."""
    clip = folder / f"{aid}.r{rev}.mp3"
    return clip if not clip.exists() else folder / f"{aid}.r{rev}.{uuid.uuid4().hex[:8]}.mp3"


def _history_row(old, answer, applied, conflicts, why):
    row = {"rev": card_rev(old), "question": old.get("question"), "options": copy.deepcopy(old.get("options")),
           "recommended": old.get("recommended"), "clip": old.get("clip"), "at": _now(), "why": why}
    if answer_is_current(answer, old):
        row["answer"] = {k: copy.deepcopy(v) for k, v in answer.items() if k not in _ANSWER_PRIVATE}
        if answer.get("answer_id"):
            row["answer_id"] = answer["answer_id"]      # история хранит ссылку; ответ собирается по строке (план Р)
        row["applied"] = applied
    if conflicts:
        row["conflicts"] = conflicts
    return row


def _history_rows(old, answer, applied_sig, conflicts, why, reverted=False):
    """Строки истории заменяемой редакции. Если поверх применённого ответа ждёт другой (pending_new, отмена,
    отрицание), применённый и ждущий — разные строки (К-15): ждущий не выдаётся за применённый, а применённый
    не теряется. Применённый ответ берётся из копии applied_answer; без копии (пакеты до неё) — только ждущий,
    с отметкой applied_sig_only: текст применённого ответа неизвестен. reverted — внесённый ответ уже снят
    (ремонт привязки S24, T270-2): его строка — «не применён» с отметкой reverted.
    -> (строки, ждущий ответ не перенесён)"""
    if not (applied_sig and answer and answer_is_current(answer, old) and _sig(answer) != applied_sig):
        row = _history_row(old, answer, applied_sig is not None and not reverted, conflicts, why)
        if reverted and applied_sig is not None and "answer" in row:
            row["reverted"] = True
        return [row], False
    kept = answer.get("applied_answer")
    rows = []
    if kept and _sig(kept) == applied_sig:
        rows.append(_history_row(old, kept, not reverted, [], why))
        if reverted:
            rows[-1]["reverted"] = True
    waiting = _history_row(old, answer, False, conflicts, why)
    if not rows:
        waiting["applied_sig_only"] = True
    return rows + [waiting], True


def _refresh_priority(items, index, old, new, rep):
    """Тот же вопрос, но другая оценка (например, ожидающее противоречие в карточке, собранной до РАР-5.1 или
    до правила O51-1): обновить только уровень и причину. Вопрос, редакция, ответы и история не меняются (S341-1)."""
    if new.get("priority") and old.get("priority") != new["priority"]:
        items[index[old["id"]]] = {**old, "priority": new["priority"]}
        rep.setdefault("priority_updated", []).append(old["id"])


def _answer_with_applied(store, aid):
    """Действующий ответ места для истории; поверх применённого — с копией применённого (applied_answer), её
    теперь даёт строка решения в силе, а не копия в ответе."""
    answer = copy.deepcopy((store.get("answers") or {}).get(aid))
    applied = in_force_answer(store, aid)
    if answer is None:
        return applied
    if applied is not None and _sig(applied) != _sig(answer):
        answer["applied_answer"] = applied
    return answer


def _put_card(store, items, index, old, new, applied, why, rep, reverted=False):
    """Записать карточку new в список items (общее для upsert_cards и append_cards). Новая — в конец; заменённая
    (old) уходит в history с её ответом, ответ, отметка применения и снимок отмены прежней редакции снимаются."""
    aid = new["id"]
    if old is None:
        index[aid] = len(items)
        items.append(new)
        rep["added"].append({"id": aid, "rev": 1, "clip": bool(new["clip"])})
        return
    answer = _answer_with_applied(store, aid)
    conflicts = [{"id": aid, "answer_ids": [a.get("answer_id") for a in c.get("answers") or []]}
                 for c in store.get("conflicts") or [] if c.get("id") == aid]
    rows, not_carried = _history_rows(old, answer, applied.get(aid), conflicts, why, reverted)
    new["history"] = list(old.get("history") or []) + rows
    if not_carried:
        rep.setdefault("answers_not_carried", []).append({"id": aid, "rev": card_rev(old)})
    # ответы прежней редакции остаются строками; в силе на новой редакции ничего нет
    (store.get("answers") or {}).pop(aid, None)
    store["conflicts"] = [c for c in store.get("conflicts") or [] if c.get("id") != aid]
    for field in ("in_force", "applied_answers", "undo_snapshots"):
        (store.get(field) or {}).pop(aid, None)
    items[index[aid]] = new
    rep["replaced"].append({"id": aid, "rev": new["rev"], "clip": bool(new["clip"])})


def _relink(items, rep):
    """Связи общего звука после записи карточек (T369-2): у записанных сейчас — только на записанных вместе с ними,
    с их нынешней редакцией; у прежних карточек ссылки на заменённые снимаются (их клип слышал прежнюю редакцию)."""
    written = {row["id"] for row in rep["added"] + rep["replaced"]}
    revs = {it.get("id"): card_rev(it) for it in items}
    for it in items:
        links = it.get("listen_with")
        if not links:
            continue
        if it.get("id") in written:
            links = [{**w, "rev": revs[w["id"]]} for w in links if w.get("id") in written]
        else:
            links = [w for w in links if w.get("id") not in written]
        if links:
            it["listen_with"] = links
        else:
            it.pop("listen_with", None)


# PR 17а: дописывание порции. Карточка, у которой ответ применить не удалось, получает новую редакцию (В-6);
# пакет — до APPEND_LIMIT карточек (В-5). Только при хранении записей в базе (указание владельца a1093cd).
APPEND_LIMIT = 200
APPEND_REFRESH = frozenset({"apply_conflict", "source_conflict", "not_found", "not_applied", "listen_mismatch"})
APPEND_CHANGED = "место изменилось во время сборки, повторите порцию"


# В-2: карточка, собранная по версии стенограммы, которой нет в базе (у перенесённых — версия 0), на открытом
# месте обновляется при дособирании всегда, если на ней нет внесённого или ждущего отмены ответа: её ответ не
# внесётся никогда (core._answer_revision_conflicts), в том числе после «Пропустить».
SOURCE_REFRESH_BLOCKED = REBUILD_GROUPS["applied"] | frozenset({"pending_new", "revert_pending", "undo_conflict"})


def _select_card_words(data, ids):
    rows = [(word, segment.get("speaker"))
            for segment in (data or {}).get("segments") or []
            for word in segment.get("words") or []]
    positions = [i for i, (word, _) in enumerate(rows) if word.get("word_id") in ids]
    if (len(set(ids)) != len(ids) or len(positions) != len(ids) or not positions or
            positions != list(range(positions[0], positions[0] + len(ids))) or
            [rows[i][0].get("word_id") for i in positions] != ids):
        return None
    return [rows[i] for i in positions]

def legacy_answer_revision_conflicts(current, manifest, state):
    """Проверить сохранённые ID слов при чтении пакета старого формата."""
    import transcript
    applied = _applied_map(state)
    answers = state.get("answers") or {}
    conflicts = {}
    for item in manifest.get("items") or []:
        aid = item.get("id")
        ids = item.get("word_ids")
        if (ids and not transcript.is_gap_place(item) and aid not in applied
                and answer_is_current(answers.get(aid), item)
                and _select_card_words(current, ids) is None):
            conflicts[aid] = WORDS_CHANGED
    return conflicts


def answer_revision_conflicts(current, manifest, state, source, *, sources=None):
    """Карточки, ответ которых «Применить» не внесёт: слова места изменились после сборки карточки или её версии
    стенограммы нет в базе. -> {id: причина}. Перенесено из core без изменений логики (КН-14: та же проверка
    в «Предпросмотре»)."""
    import transcript
    applied = _applied_map(state)
    answers = state.get("answers") or {}
    base_source = source

    def snapshot(word, speaker):
        return (word.get("word_id"), word.get("w"), word.get("edited"),
                word.get("provenance") or {}, speaker)

    def select_by_time(data, item):
        # Тем же правилом, что и ответ: _find_span по началу слова с допуском 0,01 с.
        loc = transcript._find_span(data, item)
        if loc is None:
            return []          # слов в окне места нет — пустой снимок (как у паузы), а не «место не найдено» (U2A2-1)
        si, w1, w2 = loc
        segment = data["segments"][si]
        return [snapshot(word, segment.get("speaker"))
                for word in (segment.get("words") or [])[w1:w2]]

    def select_pause(data, item):
        # Слова пропуска — начатые в его паузе (transcript.pause_words); пустая пауза — пустой снимок, не None.
        times = transcript._place_time(item)
        if times is None:
            return None
        return [snapshot(word, data["segments"][si].get("speaker"))
                for si, _k, word in transcript.pause_words(data, *times)]

    conflicts = {}
    for item in manifest.get("items") or []:
        aid = item.get("id")
        answer = answers.get(aid)
        gap = transcript.is_gap_place(item)
        ids = None if gap else item.get("word_ids")      # у пропуска word_ids пакета не читаются
        if not answer_is_current(answer, item) or aid in applied:
            continue
        # Карточка, заменённая или дописанная позже сборки пакета, сверяется с ревизией, по которой собрана.
        revision = card_source_revision(item, manifest)
        if revision != manifest.get("source_revision"):
            source = (sources or {}).get(revision)
        else:
            source = base_source
        if source is None:
            conflicts[aid] = SOURCE_UNAVAILABLE
            continue
        if not ids:
            # Старый вид карточки: ответ ищет место по времени. Сравниваем ровно те
            # слова, которые он перезапишет, включая говорящего и все измерения provenance.
            if gap or "word_ids" not in item:
                pick = select_pause if gap else select_by_time
                actual = pick(current, item)
                original = pick(source, item)
                if actual is None or original is None or actual != original:
                    conflicts[aid] = WORDS_CHANGED
            continue
        actual = _select_card_words(current, ids)
        original = _select_card_words(source, ids)
        if (actual is None or original is None
                or [snapshot(*row) for row in actual] != [snapshot(*row) for row in original]):
            conflicts[aid] = WORDS_CHANGED
    return conflicts


def source_snapshot(store, recording_id, revision):
    """Стенограмма версии revision из базы; нет такой версии или снимок повреждён — None."""
    import storage
    try:
        return store.get_revision(recording_id, "transcript", revision)["payload"]
    except (KeyError, ValueError, storage.StorageError):
        return None


def item_sources(store, recording_id, man, snapshot=None):
    """{версия: стенограмма} для карточек, заменённых или дописанных по другой версии (upsert_cards).
    snapshot(версия) — чем читать версию (core подставляет свою функцию)."""
    snapshot = snapshot or (lambda revision: source_snapshot(store, recording_id, revision))
    out = {}
    for item in man.get("items") or []:
        revision = card_source_revision(item, man)
        if revision != man.get("source_revision") and revision not in out:
            out[revision] = snapshot(revision)
    return out


def free_outside_card(json_path, md, item, place, now, aid, answer, replacing=False):
    """Свободный ответ меняет слова за пределами слов карточки (проверка «Применить» при хранении в базе).
    Слова карточки — word_ids, у пропуска — слова паузы в нынешней стенограмме now. Нет слов — не проверяется.
    replacing — ответ заменяет применённый (К-В3) и проверяется до его снятия: допустимы и слова, на которые
    место ссылается сейчас, — слова прежнего ответа этой карточки (Ф234-11б)."""
    import transcript
    if transcript.is_gap_place(place or {}):
        # пропуск: слова карточки — слова паузы; word_ids старого пакета (ID соседа) не читаются (PR 6а)
        found = transcript.place_words(now, place)
        ids = found[0] if found else None
    else:
        ids = (item or {}).get("word_ids")
        if ids and replacing and isinstance((place or {}).get("word_ids"), list):
            ids = list(ids) + place["word_ids"]
    if not ids:
        return False
    preview = apply_free(json_path, md, {aid: answer}, dry_run=True)
    return bool(set((preview.get("target_ids") or {}).get(aid) or []) - set(ids))


def with_next_step(why, place, card):
    """КН-15: к причине «слова места изменились» и «версии нет» — что делать, по тому, открыто ли место сейчас."""
    import transcript
    if why not in (SOURCE_UNAVAILABLE, WORDS_CHANGED):
        return why
    if place and transcript.place_unresolved(place):
        step = NEXT_STEP_OPEN
    else:
        step = NEXT_STEP_CLOSED.format(n=card if card is not None else "?")
    return f"{why}. {step}"


def answer_guard(json_path, md, aid, answer):
    """КН-14: почему «Применить» не внесёт ответ answer на карточку aid по нынешним данным — или None.
    Те же проверки, что в core: версия стенограммы карточки и слова места (answer_revision_conflicts), свободный
    ответ за пределами слов карточки (free_outside_card, только при хранении в базе — как в «Применить»).
    Только чтение. Ответ поверх внесённого не проверяется (так и в «Применить»: его держит правило over_applied)."""
    import recordings
    man = manifest(json_path) or {}
    items = {it.get("id"): it for it in man.get("items") or []}
    item = items.get(aid)
    if item is None:
        return None
    state = dict(answers_state(json_path, {"answers": {}}), answers={aid: dict(answer, rev=card_rev(item))})
    store, binding = recordings.open_for_document(json_path, readonly=True)
    try:
        rid = binding["recording_id"]
        current = recordings.load_recording(store, rid)
        why = answer_revision_conflicts(current, man, state, source_snapshot(store, rid, man.get("source_revision")),
                                        sources=item_sources(store, rid, man)).get(aid)
        if not why and _applied_map(state).get(aid) != _sig(state["answers"][aid]) and \
                answer_touches_words(answer, item):
            import legacy_anchors        # S24: место из переноса с неверной привязкой — как в «Применить»
            why = legacy_anchors.card_conflicts(legacy_anchors.migration_mismatches(store, rid), current,
                                                {aid: item}).get(aid)
            if why:
                return why
    finally:
        store.close()
    if why:
        return with_next_step(why, _place(current, aid), card_order(man).get(aid))
    if answer.get("kind") == "free" and aid not in _applied_map(state) and \
            free_outside_card(json_path, md, item, _place(current, aid), current, aid, state["answers"][aid]):
        return FREE_OUTSIDE
    return None


def _place(data, aid):
    return next((r for r in (data or {}).get("review") or [] if r.get("id") == aid), None)


def card_conditions(json_path, man=None):
    """Для страницы (9.3), только чтение: {id: {"place_open", "cannot_apply"}} — место сейчас не решено
    (открыто или оставлено человеку) и ответ на этой карточке не внесётся (версии стенограммы карточки нет в
    базе). Признаки зависят только от карточки и места, не от ответа."""
    import transcript as T
    man = manifest(json_path) if man is None else man
    if not man:
        return {}
    try:
        places = {r.get("id"): r for r in T.load(json_path).get("review") or []}
    except (OSError, ValueError):
        return {}           # стенограмма не читается: признаков нет, «Применить» само назовёт причину
    stale = source_unavailable_ids(man, transcript_revisions(json_path))
    return {it["id"]: {"place_open": it["id"] in places and T.place_unresolved(places[it["id"]]),
                       "cannot_apply": it["id"] in stale}
            for it in man.get("items") or [] if it.get("id")}


def _source_refresh(T, place, state, aid, stale):
    return aid in stale and T.place_unresolved(place) and state not in SOURCE_REFRESH_BLOCKED


def _append_plan(T, data, man, store, cards, only=None, stale=frozenset()):
    """Какие карточки дописать или обновить. stale — карточки без версии стенограммы в базе (В-2).
    -> ([(вопрос, карточка, times как у _card)], skipped)."""
    import vocab
    context = vocab.priority_context(data)
    review = {it["id"]: it for it in data.get("review") or []}
    in_pack = {it.get("id") for it in man.get("items") or []}
    states = answer_states_of(store, man)
    listed = {q.get("id") for q in cards}
    cards = list(cards) + [{"id": i["id"]} for i in data.get("review") or []
                           if T.contradiction_pending(i) and i.get("id") not in listed]
    plan, skipped, seen, room = [], [], set(), APPEND_LIMIT - len(in_pack)
    for q in cards:
        aid = q.get("id")
        if only is not None and aid not in only:
            continue
        it = review.get(aid)
        if not it:
            skipped.append({"id": aid, "why": "нет такого места"})
            continue
        if aid in seen:
            skipped.append({"id": aid, "why": "карточка повторяется в вызове"})
            continue
        seen.add(aid)
        state = (states.get(aid) or {}).get("state")
        if aid in in_pack and not (T.contradiction_pending(it) or state in APPEND_REFRESH or
                                   _source_refresh(T, it, state, aid, stale)):
            skipped.append({"id": aid, "why": "уже в пакете"})
            continue
        if aid not in in_pack:
            if room <= 0:
                skipped.append({"id": aid, "why": f"пакет полон ({APPEND_LIMIT} карточек): когда ответы применены, "
                                                  "соберите новый пакет (rebuild=true)"})
                continue
            room -= 1
        new, times = _card(T, data, it, q, context)
        if new is None:
            skipped.append({"id": aid, "why": times})
            continue
        plan.append((q, new, times))
    return plan, skipped


def append_cards(json_path, cards, *, actor="model", only=None, portion=None):
    """Дописать порцию карточек в собранный пакет записи в базе (PR 17а): version прежняя, ответы, отметки
    применения, снимки отмены и события прежних карточек остаются. Место, у которого карточка уже есть, —
    skipped «уже в пакете», кроме карточек с неприменимым ответом (APPEND_REFRESH: новая редакция, как в
    upsert_cards) и ожидающих противоречий (дописываются сами, как в build). Клипы режутся до замка во временные
    <id>.<uuid>.part.mp3; под замком ответов карточка строится заново и сверяется с заготовкой: не совпала —
    skipped «место изменилось». Ревизия разбора не сравнивается. storage.Conflict («Применить» записало
    стенограмму) — фаза под замком повторяется один раз. only — дописывать только эти карточки, без ожидающих
    противоречий (T257-1: обновление после «Применить» трогает лишь места неудавшихся ответов).
    portion — отметка порции по минутам в manifest (как в build); пишется, только если порция что-то дописала.
    -> отчёт upsert_cards; None — пакет другой записи."""
    import recordings
    import storage
    import transcript as T
    man = manifest(json_path)
    if not man:
        raise RuntimeError("пакет разбора не собран: сначала build_review_pack")
    data = T.load(json_path)
    if man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        return None
    pd = pack_dir(json_path)
    clips_rel = _pack_clips_dir(man)
    folder = pd / clips_rel
    src = Path(data.get("file") or "")
    plan, skipped = _append_plan(T, data, man, answers_state(json_path), cards, only=only,
                                 stale=source_unavailable_ids(man, transcript_revisions(json_path)))
    parts = []
    try:
        shared = _listen_groups(data, [(new, times) for _q, new, times in plan])
        for (q, new, times), clip_times in zip(plan, shared):
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / f"{new['id']}.{uuid.uuid4().hex}.part.mp3"
            parts.append((q, _attach_clip(new, clip_times, src, tmp, pd, strict=False), times, tmp))
        with recordings.operation_for_document(json_path, actor):
            with _answers_lock(json_path):
                try:
                    return _append_locked(json_path, parts, skipped, clips_rel, pd, portion)
                except storage.Conflict:
                    try:
                        return _append_locked(json_path, parts, skipped, clips_rel, pd, portion)
                    except storage.Conflict as ex:
                        raise RuntimeError("запись изменилась во время дописывания карточек, "
                                           "повторите порцию") from ex
    finally:
        for *_, tmp in parts:          # только свои временные файлы; записанные уже переименованы
            tmp.unlink(missing_ok=True)


def _append_locked(json_path, parts, skipped, clips_rel, pd, portion=None):
    import transcript as T
    man = manifest(json_path)
    data = T.load(json_path)
    if man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        raise RuntimeError("пакет относится к другой стенограмме")
    store = _read_answers(json_path, {"version": man["version"], "answers": {}, "conflicts": [], "rejected": []})
    if portion:
        in_pack = {it.get("id") for it in man.get("items") or []}      # TR51-7: уже записанное другим вызовом
        why = portion_gate(store, man, data, adding={new["id"] for _, new, *_ in parts} - in_pack)
        if why:
            raise PortionRefused(why)
    stale = source_unavailable_ids(man, transcript_revisions(json_path))
    fresh, late = _append_plan(T, data, man, store, [q for q, *_ in parts], only={n["id"] for _, n, *_ in parts},
                               stale=stale)
    fresh = {new["id"]: (new, times) for _, new, times in fresh}
    rep = {"added": [], "replaced": [], "unchanged": [], "skipped": list(skipped) + late}
    late = {r["id"] for r in late}
    items = list(man.get("items") or [])
    index = {it.get("id"): n for n, it in enumerate(items)}
    applied = _applied_map(store)
    folder = pd / clips_rel
    moved = []
    for _q, new, times, tmp in parts:
        aid = new["id"]
        if aid in late:
            continue
        again = fresh.get(aid)
        if again is None or (_card_fp(again[0]), again[1]) != (_card_fp(new), times):
            rep["skipped"].append({"id": aid, "why": APPEND_CHANGED})
            continue
        new = copy.deepcopy(new)
        old = items[index[aid]] if aid in index else None
        # В-2: тот же вопрос по версии, которой нет в базе, — всё равно новая редакция с нынешней версией,
        # иначе карточка так и осталась бы неприменимой
        if old is not None and _same_question(old, new) and aid not in stale:
            _refresh_priority(items, index, old, new, rep)
            rep["unchanged"].append(aid)
            continue
        new["rev"] = card_rev(old) + 1 if old is not None else 1
        if data.get("source_revision") is not None:
            new["source_revision"] = data["source_revision"]
        if new.get("clip"):
            final = _free_clip_name(folder, aid, new["rev"])
            if tmp.exists():
                tmp.replace(final)
                moved.append((final, tmp))
            new["clip"] = final.relative_to(pd).as_posix()
        _put_card(store, items, index, old, new, applied, "дописывание порции", rep)
    _relink(items, rep)
    pack_rev = man.get("pack_rev", 0)
    if not rep["added"] and not rep["replaced"] and not rep.get("priority_updated"):
        _undo_moves(moved)
        return {"version": man["version"], "pack_rev": pack_rev, "written": False, **rep}
    store["manifest"] = dict(man, items=items, pack_rev=pack_rev + 1, clips_dir=clips_rel, updated=_now())
    if portion and rep["added"]:
        store["manifest"]["portion"] = portion
    try:
        _write_answers(json_path, store)
    except BaseException:
        _undo_moves(moved)             # состояние не записано: клипы снова временные, их уберёт append_cards
        raise
    return {"version": man["version"], "pack_rev": pack_rev + 1, "written": True, **rep}


def _undo_moves(moved):
    for final, tmp in moved:
        if final.exists():
            final.replace(tmp)


def _upsert_cards_locked(json_path, cards, why, only_if=None, reverted=frozenset()):
    import transcript as T
    man = manifest(json_path)
    if not man:
        raise RuntimeError("пакет разбора не собран: сначала build_review_pack")
    data = T.load(json_path)
    if man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        raise RuntimeError("пакет относится к другой стенограмме")
    store = _read_answers(json_path, {"version": man["version"], "answers": {}, "conflicts": [], "rejected": []})
    if store["_expected_versions"] != {"source_revision": data.get("source_revision"),
                                                        "review_revision": data.get("review_revision")}:
        import storage
        raise storage.Conflict("recording changed while updating review pack")
    pd = pack_dir(json_path)
    clips_rel = _pack_clips_dir(man)
    src = Path(data.get("file") or "")
    import vocab
    context = vocab.priority_context(data)
    review = {it["id"]: it for it in data.get("review") or []}
    items = list(man.get("items") or [])
    index = {it.get("id"): n for n, it in enumerate(items)}
    applied = _applied_map(store)
    rep = {"added": [], "replaced": [], "unchanged": [], "skipped": []}
    seen = set()
    for q in cards:
        aid = q.get("id")
        it = review.get(aid)
        if not it:
            rep["skipped"].append({"id": aid, "why": "нет такого места"})
            continue
        if aid in seen:
            rep["skipped"].append({"id": aid, "why": "карточка повторяется в вызове"})
            continue
        seen.add(aid)
        if only_if is not None and not only_if(store, aid):
            rep.setdefault("not_due", []).append(aid)
            continue
        new, times = _card(T, data, it, q, context)
        if new is None:
            rep["skipped"].append({"id": aid, "why": times})
            continue
        old = items[index[aid]] if aid in index else None
        if old is not None and _same_question(old, new):
            _refresh_priority(items, index, old, new, rep)
            rep["unchanged"].append(aid)
            continue
        new["rev"] = card_rev(old) + 1 if old is not None else 1
        if data.get("source_revision") is not None:
            # слова карточки сверяются при «Применить» с ревизией, по которой она собрана, а не с ревизией пакета
            new["source_revision"] = data["source_revision"]
        folder = pd / clips_rel
        folder.mkdir(parents=True, exist_ok=True)
        _attach_clip(new, times, src, _free_clip_name(folder, aid, new["rev"]), pd, strict=False)
        _put_card(store, items, index, old, new, applied, why, rep, aid in reverted)
    _relink(items, rep)
    pack_rev = man.get("pack_rev", 0)
    if not rep["added"] and not rep["replaced"] and not rep.get("priority_updated"):
        return {"version": man["version"], "pack_rev": pack_rev, "written": False, **rep}
    man = dict(man, items=items, pack_rev=pack_rev + 1, clips_dir=clips_rel, updated=_now())
    store["manifest"] = man
    _write_answers(json_path, store)
    return {"version": man["version"], "pack_rev": man["pack_rev"], "written": True, **rep}


CTX_BEFORE = 400     # символов соседних реплик до места
CTX_AFTER = 400
CTX_IN_REPLY = 700    # символов до и после места внутри его реплики; ⟦место⟧ всегда видно


def _context(T, data, it):
    """Реплика с выделенным местом ⟦…⟧ и соседние реплики (для любого места, и уже разобранного).
    Если реплика до места короче CTX_BEFORE, добавляется ещё одна предыдущая."""
    loc = T._find_span(data, it)
    if not loc and it.get("gap"):                 # пропущенная речь: реплики вокруг промежутка
        s, e = it["gap"]
        prev = [g for g in data["segments"] if g["end"] <= s + 0.05]
        nxt = [g for g in data["segments"] if g["start"] >= e - 0.05]
        row = {"reply": f"{it.get('speaker') or '?'}: ⟦… речь без распознанных слов, {round(e - s, 1)} с …⟧"}
        if prev:
            row["before"] = "\n".join(f"{g['speaker']}: {g['text']}" for g in prev[-2:])[-CTX_BEFORE:]
        if nxt:
            row["after"] = "\n".join(f"{g['speaker']}: {g['text']}" for g in nxt[:2])[:CTX_AFTER]
        return row
    if not loc:
        return {}
    si, w1, w2 = loc
    seg = data["segments"][si]
    ws = seg.get("words") or []
    if ws:
        head = " ".join(w["w"] for w in ws[:w1])
        tail = " ".join(w["w"] for w in ws[w2:])
        if len(head) > CTX_IN_REPLY:
            head = "…" + head[-CTX_IN_REPLY:].split(" ", 1)[-1]
        if len(tail) > CTX_IN_REPLY:
            tail = tail[:CTX_IN_REPLY].rsplit(" ", 1)[0] + "…"
        mid = "⟦" + " ".join(w["w"] for w in ws[w1:w2]) + "⟧"
        text = " ".join(x for x in (head, mid, tail) if x)
    else:
        text = T._ctx_text(seg, w1, w2)
    row = {"reply": f"{seg['speaker']}: {text}"}
    before, k = [], si - 1
    while k >= 0 and sum(len(x) for x in before) < CTX_BEFORE and len(before) < 6:
        pv = data["segments"][k]
        before.insert(0, f"{pv['speaker']}: {pv['text']}")
        k -= 1
    if before:
        b = "\n".join(before)
        row["before"] = ("…" + b[-CTX_BEFORE:]) if len(b) > CTX_BEFORE else b
    after, k = [], si + 1
    while k < len(data["segments"]) and sum(len(x) for x in after) < CTX_AFTER and len(after) < 6:
        nx = data["segments"][k]
        after.append(f"{nx['speaker']}: {nx['text']}")
        k += 1
    if after:
        a = "\n".join(after)
        row["after"] = (a[:CTX_AFTER] + "…") if len(a) > CTX_AFTER else a
    return row


def _automation_diagnostic(data, item):
    """Снимок основания автоматики, связанный с конкретным местом разбора."""
    diagnostic_id = item.get("diagnostic_id")
    if not diagnostic_id:
        return None
    quality = data.get("quality") or {}
    trace = quality.get("missed_speech_diagnostics") or {}
    candidate = next((row for row in trace.get("candidates") or []
                      if row.get("id") == diagnostic_id), None)
    if not candidate:
        return None
    turn = next((row for row in trace.get("speech_intervals") or []
                 if row.get("id") == candidate.get("turn_id")), None)
    return {"id": diagnostic_id, "kind": "missed_speech_gap",
            "algorithm": trace.get("algorithm"),
            "threshold_seconds": trace.get("threshold_seconds"),
            "candidate": dict(candidate),
            "speech_interval": dict(turn) if turn else None}


STATE_RU = {PLACE_READY: "готово", PLACE_DIVERGED: "ответы расходятся", PLACE_WAITING: "ждёт подтверждения",
            "none": "нет ответа"}


def places_report(json_path, state=None):
    """Ответы по местам (план Р, А7): одно чтение строк — для MCP review_pack_info и rt review-answers. state —
    уже прочитанное состояние пакета (answers_state), иначе читается здесь.
    -> {"version", "places": [{id, card, state, state_ru, place_seq, why?, answers}], "labels": {rN: метка}}"""
    state = state if state is not None else answers_state(json_path)
    man = state.get("manifest") or {}
    numbers = card_order(man)
    names = participants(json_path)[0]              # на ноутбуке ответы — с именами участников (Р4)
    rows = []
    for item in man.get("items") or []:
        aid = item["id"]
        place = (state.get("places") or {}).get(aid)
        if place is None:
            continue
        summary = place_summary(place, names=names)
        row = {"id": aid, "card": numbers.get(aid), "state": summary["state"],
               "state_ru": STATE_RU.get(summary["state"], summary["state"]), "place_seq": summary["place_seq"],
               "answers": summary["answers"]}
        why = place_skip_why(summary["state"])
        if why:
            row["why"] = f"№{numbers.get(aid, '?')}: {why}"
        rows.append(row)
    return {"version": man.get("version"), "places": rows, "labels": {r["id"]: r["place_seq"] for r in rows}}


def answers_state(json_path, default=None):
    return _read_answers(json_path, {"answers": {}} if default is None else default)


def add_interaction_event(json_path, aid, version, event_type, session, rev=None, user_id=None):
    """Сохраняет локальный факт показа карточки или действия с её клипом (rev — редакция карточки на странице).

    Показ (card_visible, Р5, TR-8) несёт место (place_uid), вкладку (session) и участника (user_id — кто отвечает
    на странице; неизвестный — отказ storage.Refused). Повтор показа — то же место, версия, редакция, вкладка и
    участник — не пишется; ответ и для нового, и для повторного несёт seq события: страница отдаёт его с ответом
    (show_seq). Показ без участника (старая вкладка) пишется, но для связи с ответом непригоден."""
    allowed = {"card_visible", "card_rendered", "audio_play", "audio_ended", "place_heard"}
    if event_type not in allowed:
        raise ValueError("неизвестное событие карточки")
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", session):
        raise ValueError("неверный идентификатор сессии страницы")
    man = manifest(json_path)
    if not man or version != man.get("version"):
        raise ValueError("версия пакета изменилась")
    item = next((it for it in man.get("items") or [] if it.get("id") == aid), None)
    if not item:
        raise ValueError("карточка не найдена")
    stale = rev_refusal(rev, item)
    if stale:
        raise ValueError(stale)
    with _answers_lock(json_path):
        store = _read_answers(json_path, {"version": man["version"], "answers": {}})
        heard_before = copy.deepcopy(store.get("heard"))
        # первое событие после обновления переносит прежние audio_ended в heard (10.6): дальше доигрывание
        # клипа до конца (с перемоткой) прослушиванием не считается
        _heard_store(store, man)
        if event_type == "place_heard":
            # отрезок берётся из карточки (manifest), не со страницы: страница только сообщает, что он проигран
            _note_heard(store, man, item)
        event = {"id": aid, "version": version, "diagnostic_id": item.get("diagnostic_id"),
                 "type": event_type, "session": session, "source": "local", "ts": _now()}
        if card_rev(item) != 1:
            event["rev"] = card_rev(item)
        visible = event_type == "card_visible"
        if visible and item.get("place_uid"):
            event["place_uid"] = item["place_uid"]
        if visible and user_id is not None:
            event["user_id"] = user_id
        # повтор показа отсекается в той же транзакции, что и запись (событие до Р5 — без места и участника —
        # повтором нового не считается)
        same = ({key: event.get(key) for key in ("type", "id", "version", "rev", "session", "place_uid", "user_id")}
                if visible else None)
        # SQLite (Х1): событие — строка таблицы событий, без ревизии разбора; ревизия — только если изменились
        # прослушанные отрезки (heard), в той же транзакции. Автор операции показа — участник (Р5)
        import recordings
        with (recordings.operation_for_document(json_path, "human", user_id) if visible and user_id is not None
              else contextlib.nullcontext()):
            rep = recordings.append_review_event(
                json_path, event, store if store.get("heard") != heard_before else None, same=same)
        if rep.get("duplicate"):
            return {"stored": False, "duplicate": True, "seq": rep["seq"]}
        if not rep.get("stored"):
            # событие не записано (резерв перед обновлением базы не удался); heard_saved — записаны ли
            # прослушанные отрезки этого события
            return {"stored": False, "warning": rep["warning"], "heard_saved": bool(rep.get("heard_saved"))}
        return {"stored": True, "event": event, "seq": rep["seq"]}


def _heard_carried(old_store, new_man):
    """heard для пересобранного пакета: прежнее, с переходом 10.6 по прежнему пакету. Пакет до раздела 10 не
    знал отпечатка звука (ключ ""): это та же запись, поэтому его отрезки переходят под отпечаток нового пакета."""
    old_man = old_store.get("manifest") or {}
    heard = {k: copy.deepcopy(v) for k, v in _heard_store(dict(old_store), old_man).items() if v}
    key = _audio_key(new_man)
    if key and "audio_sha256" not in old_man and heard.get(""):
        heard[key] = _merge_spans((heard.get(key) or []) + heard.pop(""))
    heard.setdefault(key, [])
    return heard


class PortionRefused(RuntimeError):
    """Порция по минутам не собирается: прежняя не завершена (РАР-5.1, решение 7)."""


def portion_gate(store, man, data, adding=frozenset()):
    """Следующая порция по минутам — после «Применить» и ответа на каждую открытую карточку пакета (ответ,
    пропуск, «оставить человеку»; ответ, который внести не удалось, — тоже ответ: карточка с причиной остаётся на
    странице, место — в счётчике open_in_pack). -> текст отказа или None. adding — карточки этого вызова.
    Проверяется до резки клипов и ещё раз под замком ответов: параллельная сборка не расширяет пакет."""
    import transcript as T
    states = answer_states_of(store, man or {})
    waiting = [aid for aid, row in states.items() if rebuild_group(row["state"]) == "waiting"]
    if waiting:
        return f"Сначала примените сохранённые ответы ({len(waiting)}): следующая порция — после «Применить»."
    open_ids = {p.get("id") for p in data.get("review") or [] if T.place_unresolved(p)}
    unanswered = [it.get("id") for it in (man or {}).get("items") or []
                  if it.get("id") in open_ids and it.get("id") not in adding and it.get("id") not in states]
    if unanswered:
        return (f"Прежняя порция не завершена: {len(unanswered)} карточек без ответа. Ответьте, пропустите или "
                "оставьте их человеку, затем соберите следующую порцию.")
    return None


def pack_counters(json_path, man, store):
    """Объём работы по пакету (РАР-5.1, решение 7): открытый остаток вне пакета по уровням, отдельно одновременная
    речь без важного слова, карточки в пакете и сколько их мест ещё открыто, фактические показы (card_visible этой версии) и применённые
    ответы. Не проверка правильности стенограммы. store — состояние ответов до снятия событий."""
    import priority
    import transcript as T
    import vocab
    pack = {it.get("id") for it in (man or {}).get("items") or []}
    data = T.load(json_path)
    context = vocab.priority_context(data)
    remaining, overlap, open_in_pack = {level: 0 for level in priority.LEVELS}, 0, 0
    for place in data.get("review") or []:
        if not T.place_unresolved(place):
            continue
        if place.get("id") in pack:
            open_in_pack += 1
            continue
        a = priority.assess(place, context)
        if a["queue"] == priority.QUEUE_OVERLAP:
            overlap += 1
        else:
            remaining[a["level"]] += 1
    shown = {row.get("id") for row in store.get("interaction_events") or []
             if row.get("type") == "card_visible" and row.get("version") == (man or {}).get("version")}
    applied = sum(1 for row in answer_states_of(store, man).values() if rebuild_group(row["state"]) == "applied")
    return {"remaining_by_level": remaining, "overlap_without_important_word": overlap,
            "pack": {"cards": len(pack), "open": open_in_pack, "shown": len(shown & pack), "answers_applied": applied}}


def heard_ids(store, man):
    """Карточки пакета, место которых уже прослушано: страница сразу открывает их кнопки прослушивания."""
    return [it["id"] for it in (man or {}).get("items") or [] if "t1" in it and place_heard(store, man, it)]


def cloud_bundle(json_path, artifact_url=None):
    """Готовит пакет к публикации в облако (приватный артефакт Claude): папка <пакет>/cloud с index.html
    (страница карточек с названием записи) и manifest.json, в который добавлены последние ответы с ноутбука,
    отметка «применено» и есть ли ещё клипы. Карточки работают в облаке сами по себе — на любом устройстве,
    где открыта задача; ответы копятся в базе страницы и переносятся сюда через import_answers.
    artifact_url — запомнить адрес страницы (cloud.json), чтобы обновлять ту же страницу из любой сессии.
    -> {"base": папка пакета, "files": {путь на странице: путь относительно base}, "remove": [клипы, которых
    больше нет], "artifact_url"}"""
    pd = pack_dir(json_path)
    man = manifest(json_path)
    if not man:
        raise RuntimeError("пакет разбора не собран")
    store = _read_answers(json_path, {"answers": {}})
    meta = _read(pd / "cloud.json", {})
    if artifact_url:
        meta["artifact_url"] = artifact_url
    clips = {it["clip"]: pd / it["clip"] for it in man["items"] if it.get("clip")}
    have = {k: v for k, v in clips.items() if v.exists()}
    items = {it["id"]: it for it in man["items"]}
    # Копия применённого ответа (applied_answer) и отметка запроса (keep_request) нужны только ноутбуку:
    # странице хватает answer_states (keep: ts, source, accepted).
    # Отпечаток слов интервала паузы (listen_fp) нужен только сверке на ноутбуке (decisions): в облако не уходит.
    # Ответ прежней редакции карточки в облако не уходит: страница показывает его из истории карточки.
    out = dict(man, items=[_cloud_item(it) for it in man["items"]],
               answers={k: _cloud_answer(v) for k, v in store.get("answers", {}).items()
                        if v.get("version") == man["version"] and answer_is_current(v, items.get(k))},
               applied_answers={k: _cloud_answer(v) for k, v in (store.get("applied_answers") or {}).items()},
               answer_states=answer_states_of(store, man, outcome_details=False,
                                              stale=source_unavailable_ids(man, transcript_revisions(json_path))),
               conflicts=[{"id": c["id"]} for c in store.get("conflicts") or []],
               # облачный договор (план Р, TR-9): по каждой карточке — действующие ответы, исход места и метка;
               # облако их только показывает, на спорной карточке — «ответы расходятся, решите на ноутбуке»
               place_answers={aid: _cloud_place(place) for aid, place in (store.get("places") or {}).items()},
               applied=bool(store.get("applied_answers")),
               clips_removed=not have, artifact_url=meta.get("artifact_url"),
               heard_ids=heard_ids(store, man))
    out.pop("job_json", None)                        # пути ноутбука в облако не нужны
    out.pop("audio_sha256", None)                    # отпечаток звука нужен только ноутбуку
    out.pop("install_label", None)                   # имя папки данных — примета ноутбука
    out.pop("page_key", None)                        # O367-3: хэш пути — тоже; облаку цвет даёт page_color
    out = _without_people(out)                       # O377-1: имена и коды участников — только на ноутбуке
    cd = pd / "cloud"
    cd.mkdir(exist_ok=True)
    _write(cd / "manifest.json", out)
    stem = Path(man.get("audio") or "запись").stem
    title = re.sub(r"\s+", " ", re.sub(r"^_+", "", stem).replace("rus-transcriber", "")).strip(" ._-") or "запись"
    html = (HERE / "cards.html").read_text(encoding="utf-8")
    html = re.sub(r"<title>.*?</title>", f"<title>Разбор: {title}</title>", html, count=1)
    (cd / "index.html").write_text(html, encoding="utf-8")
    meta.update(version=man["version"], bundled=_now())
    _write(pd / "cloud.json", meta)
    # пути — относительно папки пакета (base): полный путь на каждый клип в ответе не нужен
    files = {"index.html": "cloud/index.html", "manifest.json": "cloud/manifest.json"}
    files.update({k: Path(v).relative_to(pd).as_posix() for k, v in have.items()})
    return {"base": str(pd), "files": files, "remove": sorted(set(clips) - set(have)),
            "artifact_url": meta.get("artifact_url"),
            "applied": out["applied"], "answered": len(out["answers"]), "items": len(man["items"])}


def _cloud_place(place):
    summary = place_summary(place)                   # без имён; коды участников убирает _without_people
    if summary["state"] == "diverged":
        summary["why"] = "ответы расходятся, решите на ноутбуке"
    return summary


def _cloud_answer(a):
    """Ответ для облака: без служебных полей ноутбука и без локального пути к голосовому файлу.
    Подпись применённого ответа (applied_answers — список) идёт как есть."""
    return {f: x for f, x in a.items() if f not in _ANSWER_LOCAL} if isinstance(a, dict) else a


def _cloud_item(it):
    """Карточка для облака: без отпечатка слов паузы, служебных полей и путей ответов в истории."""
    out = {f: x for f, x in it.items() if f not in ("listen_fp", "seen_fp")}
    if it.get("history"):
        out["history"] = [dict(h, answer=_cloud_answer(h["answer"])) if isinstance(h.get("answer"), dict)
                          else dict(h) for h in it["history"]]
    return out


def drop_audio(json_path):
    """После применения: удалить голосовые ответы и клипы (на ноутбуке остаётся manifest и answers)."""
    pd = pack_dir(json_path)
    n = 0
    for sub in ("clips", "voice"):
        root = pd / sub
        if not root.exists():
            continue
        for f in root.iterdir():
            if f.is_dir():
                shutil.rmtree(f)
            else:
                f.unlink()
            n += 1
        try:
            root.rmdir()
        except OSError:
            pass
    return n


# ---------- распознавание голосовых ответов ----------
_ASR = None


def _asr():
    global _ASR
    if _ASR is None:
        import onnx_asr
        import paths  # noqa: F401  (кэш моделей в папке программы)
        _ASR = onnx_asr.load_model("gigaam-v3-e2e-rnnt", providers=["CPUExecutionProvider"])
    return _ASR


def to_wav16(src, dst):
    subprocess.run([_ffmpeg(), "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", str(SR), str(dst)],
                   check=True)


def recognize_here(paths_):
    import soundfile as sf
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        for p in paths_:
            try:
                w = Path(tmp) / "a.wav"
                to_wav16(p, w)
                audio, _ = sf.read(w, dtype="float32")
                r = _asr().recognize(audio, sample_rate=SR)
                out[str(p)] = (r if isinstance(r, str) else getattr(r, "text", str(r))).strip()
            except Exception as ex:
                out[str(p)] = ""
                print(f"[recognize] {p}: {ex}", file=sys.stderr, flush=True)
    return out


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    if len(sys.argv) > 2 and sys.argv[1] == "recognize":
        print(json.dumps(recognize_here(sys.argv[2:]), ensure_ascii=False))
