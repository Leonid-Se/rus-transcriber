"""Локальная страница карточек разбора с секретным адресом для каждого запуска.

Отдаёт cards.html (та же страница, что публикуется в облако), manifest пакета из базы и клипы,
принимает ответы касанием (POST /api/answer) и голосом (POST /api/voice — запись из браузера,
распознаётся здесь же GigaAM). Ответы сохраняются в базе записей с source=local.
Сама выключается после --hours часов без запросов.

    python review_page.py <...transcript.json> --status <файл статуса> [--port 8765] [--hours 3]
"""
import argparse
import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import paths  # noqa: E402,F401
import review_pack as P  # noqa: E402

SKELETON = ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<style>:root{color-scheme:light;padding-top:env(safe-area-inset-top,0px);'
            'padding-bottom:env(safe-area-inset-bottom,0px)}body{margin:0;font:14px system-ui,sans-serif}'
            'img{max-width:100%}[hidden]{display:none!important}</style></head><body>{BODY}</body></html>')
mimetypes.add_type("audio/mpeg", ".mp3")
MAX_ANSWER_BYTES = 64 * 1024
MAX_VOICE_BYTES = 16 * 1024 * 1024
MAX_DRAIN_BYTES = 1024 * 1024   # слишком большое, но не больше этого тело дочитывается и отбрасывается перед ответом 413
DRAIN_TIMEOUT = 2               # секунд на всё такое дочитывание вместе (общий срок, а не на одно чтение)
# Тот же приём — в workflow_page.py (там свои копии констант и _refuse): правя один, смотри и другой.

# Причины, которые страница может показать человеку дословно: в них нет путей, текста ответов и
# чужих данных. Сообщение с таким началом и подробностями после «:» показывается без подробностей.
SAFE_ERRORS = (
    "версия пакета изменилась",
    "версия стенограммы изменилась",
    "стенограмма изменилась после запроса подтверждения",
    "не выбран участник — обновите страницу и выберите, кто отвечает",
    P.REV_STALE,
    P.REV_UNKNOWN,
    "карточка не найдена",
    "неизвестное событие карточки",
    "неверный идентификатор сессии страницы",
    "пакет разбора не собран: сначала build_review_pack",
    "Ответ неизвестного происхождения нельзя применять как человеческий; необходимо явное подтверждение",
    "Ответы сохранены в БД; обновление документа не завершено",
    "Ответы сохранены, но конспекты не обновлены",
    "неверный список имён говорящих",
    "неизвестная метка говорящего",
    "имя говорящего пустое",
    "имя говорящего содержит недопустимые символы",
    "выберите действие для каждого говорящего",
)


GENERIC_ERROR = "не удалось обработать запрос"
NO_PARTICIPANT = "не выбран участник — обновите страницу и выберите, кто отвечает"
# T277b-2: записано частично — сервер называет такие случаи сам; страница пишет их как есть, без «Не удалось применить»
PARTIAL_WRITE = ("Записано в базу, но", "Ответы сохранены в БД;", "Ответы сохранены, но")


def safe_error(ex):
    """Причина ошибки запроса по-русски для страницы: известная причина или общая фраза с кодом.
    Текст исключения, пути и ответы на страницу не попадают."""
    code = type(ex).__name__
    import core
    import documents
    import storage
    if isinstance(ex, storage.Refused):
        return str(ex)       # отказ с текстом для человека (участник: пустое имя, повтор, не найден)
    if isinstance(ex, (documents.NotWritten, documents.NotSynced)):
        return str(ex)       # исход записи по-русски: имя файла и следующий шаг, пути и текст ответов в нём нет
    if code == "Conflict" and type(ex).__module__ == "storage" and str(ex) in (
            "unresolved document conflict", "unresolved conspect conflict"):
        return core.say_error(ex)
    if code == "CoreError" and ex.args and isinstance(ex.args[0], str) and ex.args[0].startswith("Записано в базу, но"):
        return ex.args[0]
    if code == "Conflict" and type(ex).__module__ == "storage":
        return ("запись изменилась, пока применялись ответы; ничего не применено — обновите страницу "
                f"и повторите (код: {code})")
    if isinstance(ex, json.JSONDecodeError):
        return f"запрос повреждён: неверный JSON (код: {code})"
    if (isinstance(ex, (ValueError, RuntimeError)) or code == "CoreError") and ex.args and isinstance(ex.args[0], str):
        message = ex.args[0]
        for known in SAFE_ERRORS:
            if message == known or message.startswith(known + ":"):
                return known
    return f"{GENERIC_ERROR} (код: {code})"


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Сервер, который не делит порт с другим процессом.

    HTTPServer включает SO_REUSEADDR, а на Windows с ним второй сервер молча занимает порт,
    который уже слушает прежняя страница: новый адрес «открыт», но запросы уходят старой.
    Без него и с SO_EXCLUSIVEADDRUSE занятый порт даёт OSError, и main() берёт следующий.
    """
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def answers_payload(json_path):
    """Ответ api/answers: состояние пакета и то, что по нему считает Python для страницы."""
    store = P.answers_state(json_path, {"answers": {}})
    store["applied_answers"] = store.get("applied_answers") or {}
    man = P.manifest(json_path) or {}
    # Состояние каждого ответа считает Python; страница его только показывает.
    # Э292-1: карточки без версии стенограммы в базе — у их отказа первая строка «не удалось сверить»
    store["answer_states"] = P.answer_states_of(store, man,
                                                stale=P.source_unavailable_ids(man, P.transcript_revisions(json_path)))
    # места, уже прослушанные целиком (раздел 10): их кнопки прослушивания доступны сразу
    store["heard_ids"] = P.heard_ids(store, man)
    # 9.3: место открыто; ответ на карточке не внесётся (версии стенограммы карточки нет в базе) — только чтение
    store["card_conditions"] = P.card_conditions(json_path, man)
    # По ним страница узнаёт, что карточки заменены или дописаны, и перечитывает manifest.json.
    store["pack_version"], store["pack_rev"] = man.get("version"), man.get("pack_rev", 0)
    store["transcript_mark"] = transcript_mark(json_path)
    if man.get("portion"):
        # РАР-5.1, решение 7: пакет собран порциями по минутам — счётчики объёма работы для строки над списком
        store["portion"] = {**man["portion"], **P.pack_counters(json_path, man, store)}
    if "_expected_versions" in store:
        # SQLite (Х1): события карточек странице не нужны, а у таблицы событий нет предела 2000
        store.pop("interaction_events", None)
        store.pop("interaction_events_dropped", None)
    # блок Р: исход каждого места (готово, расхождение, ждёт подтверждения), ответы и метка — для показа и выбора
    names, store["default_participant"] = P.participants(json_path)
    store["places"] = {aid: P.place_summary(place, names=names) for aid, place in (store.get("places") or {}).items()}
    # Р4: «Кто отвечает?» — участники базы (по имени); по умолчанию — пользователь установки
    store["participants"] = [{"user_id": k, "name": v} for k, v in names.items()]
    for key in [k for k in store if k.startswith("_") and k != "_expected_versions"] + [
            "decisions", "in_force", "undo_snapshots", "application_events"]:
        store.pop(key, None)
    return store


def transcript_mark(json_path):
    """T257-5: метка нынешней стенограммы для страницы — сменилась, значит список перед «Применить» устарел
    (правка агента или человека вне карточек меняет его, не меняя ответов)."""
    import transcript as T
    try:
        data = T.load(json_path)
    except (OSError, ValueError):
        return None
    return [data.get("source_revision"), data.get("review_revision"), len(data.get("edits") or [])]


TRANSCRIPT_UI_MARKER = "<!-- TRANSCRIPT_UI -->"


def local_page(name):
    """Корневая HTML-страница для локального просмотра с общим фрагментом стенограммы.

    Фрагмент подставляется только сервером review_page: облачная карточка (cards.html из репозитория)
    остаётся без него и без локальных кнопок."""
    html = (HERE / name).read_text(encoding="utf-8")
    if TRANSCRIPT_UI_MARKER in html:
        try:
            fragment = (HERE / "transcript_ui.html").read_text(encoding="utf-8")
        except OSError:
            fragment = ""
        html = html.replace(TRANSCRIPT_UI_MARKER, fragment)
    return html


def _finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number_or_none(value):
    return float(value) if _finite_number(value) else None


def _speaker_identity(data, label, fallback=None):
    """(отображаемое имя, статус): label — оставлена метка; auto — имя без подтверждения; confirmed — подтверждено."""
    label = label if isinstance(label, str) else ""
    names = data.get("speaker_names") if isinstance(data.get("speaker_names"), dict) else {}
    naming = data.get("speaker_naming") if isinstance(data.get("speaker_naming"), dict) else {}
    saved = names.get(label)
    shown = saved if isinstance(saved, str) and saved.strip() else fallback if isinstance(fallback, str) and fallback.strip() else None
    if not shown or shown == label:
        return label, "label"
    row = naming.get(label) if isinstance(naming.get(label), dict) else {}
    if isinstance(row.get("confirmed"), bool):
        confirmed = row["confirmed"] is True
    else:
        confirmed = data.get("names_confirmed") is True and bool(saved)
    return shown, "confirmed" if confirmed else "auto"


def _overlap_zones(data):
    """Зоны наложения из слоя признаков разговора; слой мог не считаться или быть повреждён."""
    quality = data.get("quality") if isinstance(data.get("quality"), dict) else {}
    layer = quality.get("interaction") if isinstance(quality.get("interaction"), dict) else None
    overlaps = layer.get("overlaps") if isinstance(layer, dict) else None
    if not isinstance(overlaps, dict):
        return {"available": False, "zones": []}
    starts, ends = overlaps.get("s"), overlaps.get("e")
    if not isinstance(starts, list) or not isinstance(ends, list) or len(starts) != len(ends):
        return {"available": False, "zones": []}
    zones = [{"s": float(s), "e": float(e)} for s, e in zip(starts, ends)
             if _finite_number(s) and _finite_number(e) and e > s]
    return {"available": True, "zones": zones}


def _anchor_time(card, place):
    for row in (card, place):
        if not isinstance(row, dict):
            continue
        for key in ("t1", "t", "t2"):
            if _finite_number(row.get(key)):
                return float(row[key])
    return None


def _card_binding(data, manifest, card, place, live_ids, current_source):
    """Привязка карточки к нынешней стенограмме для подсветки: words | gap | anchor | none.

    Точные слова — только у карточки, собранной по нынешней ревизии стенограммы, и по правилам transcript.place_words.
    Пропуск старых word_ids не читает; нет точной привязки — только время (якорь), без обводки соседних слов."""
    import transcript as T
    rev = card.get("rev", 1)
    if not isinstance(rev, int) or isinstance(rev, bool):
        rev = 1
    binding = {"rev": rev}
    tracks = []
    zone = place.get("overlap_zone") if isinstance(place, dict) else None
    if isinstance(zone, dict) and isinstance(zone.get("tracks"), list):
        for row in zone["tracks"]:
            if isinstance(row, dict) and isinstance(row.get("label"), str) \
                    and _finite_number(row.get("start")) and _finite_number(row.get("end")):
                name, status = _speaker_identity(data, row["label"])
                tracks.append({"label": row["label"], "name": name, "name_status": status,
                               "start": float(row["start"]), "end": float(row["end"])})
    if tracks:
        binding["tracks"] = tracks
    source_ok = P.card_source_revision(card, manifest) == current_source
    gap_place = T.is_gap_place(card) or (isinstance(place, dict) and T.is_gap_place(place))
    if source_ok and gap_place:
        interval = T.gap_interval(place) if isinstance(place, dict) else None
        if interval is None:
            interval = T.gap_interval(card)
        if interval is None and _finite_number(card.get("t1")) and _finite_number(card.get("t2")) \
                and card["t1"] < card["t2"]:
            interval = (card["t1"], card["t2"])
        if interval is not None:
            binding.update(kind="gap", interval=[float(interval[0]), float(interval[1])])
            return binding
    elif source_ok and not gap_place:
        ids = card.get("word_ids")
        valid_ids = isinstance(ids, list) and bool(ids) and all(isinstance(x, str) and x for x in ids) \
            and len(ids) == len(set(ids))
        if valid_ids:
            result = T.place_words(data, card)
            if result and result[0] and not result[1] and all(x in live_ids for x in result[0]):
                binding.update(kind="words", word_ids=list(result[0]))
                return binding
    at = _anchor_time(card, place)
    if at is not None:
        binding.update(kind="anchor", t=at)
    else:
        binding.update(kind="none")
    return binding


def transcript_view_payload(data):
    """Данные полной стенограммы для локальной страницы разбора (только чтение, без путей и ответов)."""
    segments = []
    live_ids = set()
    for segment in data.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        label = segment.get("label") if isinstance(segment.get("label"), str) else segment.get("speaker")
        label = label if isinstance(label, str) and label else ""
        name, name_status = _speaker_identity(data, label, segment.get("speaker"))
        words = []
        for word in segment.get("words") or []:
            if not isinstance(word, dict):
                continue
            wid = word.get("word_id")
            wid = wid if isinstance(wid, str) and wid else None
            if wid:
                live_ids.add(wid)
            words.append({"word_id": wid, "w": word.get("w") if isinstance(word.get("w"), str) else "",
                          "s": _number_or_none(word.get("s")), "e": _number_or_none(word.get("e"))})
        inserts = []
        for ins in segment.get("inserts") or []:
            if not isinstance(ins, dict):
                continue
            ilabel = ins.get("label") if isinstance(ins.get("label"), str) else ins.get("speaker")
            ilabel = ilabel if isinstance(ilabel, str) and ilabel else ""
            iname, istatus = _speaker_identity(data, ilabel, ins.get("speaker"))
            inserts.append({"t": _number_or_none(ins.get("t")), "label": ilabel, "name": iname,
                            "name_status": istatus, "text": ins.get("text") if isinstance(ins.get("text"), str) else ""})
        text = segment.get("text") if isinstance(segment.get("text"), str) else " ".join(w["w"] for w in words)
        segments.append({"start": _number_or_none(segment.get("start")), "end": _number_or_none(segment.get("end")),
                         "text": text, "label": label, "name": name, "name_status": name_status,
                         "words": words, "inserts": inserts})
    manifest = None
    undo = data.get("undo") if isinstance(data.get("undo"), dict) else {}
    pack = undo.get("review_pack") if isinstance(undo.get("review_pack"), dict) else {}
    if isinstance(pack.get("manifest"), dict):
        manifest = pack["manifest"]
    bindings = {}
    if manifest is not None:
        places = {p.get("id"): p for p in data.get("review") or [] if isinstance(p, dict) and isinstance(p.get("id"), str)}
        current_source = data.get("source_revision")
        for card in manifest.get("items") or []:
            if not isinstance(card, dict) or not isinstance(card.get("id"), str) or not card["id"]:
                continue
            bindings[card["id"]] = _card_binding(data, manifest, card, places.get(card["id"]), live_ids, current_source)
    pack_version = manifest.get("version") if manifest is not None and isinstance(manifest.get("version"), str) else None
    pack_rev = manifest.get("pack_rev", 0) if manifest is not None else 0
    if not isinstance(pack_rev, int) or isinstance(pack_rev, bool):
        pack_rev = 0
    return {"pack_version": pack_version, "pack_rev": pack_rev,
            "transcript_mark": [data.get("source_revision"), data.get("review_revision"),
                                len(data.get("edits") or [])],
            "segments": segments, "overlaps": _overlap_zones(data), "bindings": bindings}


def transcript_payload(json_path):
    """GET api/transcript: снимок стенограммы и привязки карточек; база открывается только на чтение."""
    import recordings
    store, binding = recordings.open_for_document(json_path, readonly=True)
    try:
        data = recordings.load_recording(store, binding["recording_id"])
    finally:
        store.close()
    return transcript_view_payload(data)


def preview_answer(json_path, markdown, aid, text):
    """Ответ api/preview на свой текст text карточки aid, без записи (вызывать под замком страницы).
    КН-14: сначала те же проверки, что у «Применить» (answer_guard: версия стенограммы, слова вне карточки) —
    {"cards": [], "guard": причина}; затем пересечение с другими сохранёнными ответами — preflight_conflicts;
    иначе — изменение apply_free без записи."""
    guard = P.answer_guard(json_path, markdown, aid, {"kind": "free", "text": text})
    if guard:
        return {"cards": [], "guard": guard}
    free = P.free_answers(json_path)
    free[aid] = {"text": text}
    decisions, _ = P.decisions(json_path)
    decisions = [d for d in decisions if d.get("id") != aid]
    conflicts = [c for c in P.preflight_answers(json_path, markdown, decisions, free) if aid in c["cards"]]
    if conflicts:
        return {"cards": [], "preflight_conflicts": conflicts}
    result = P.apply_free(json_path, markdown, {aid: free[aid]}, dry_run=True)
    one = (result.get("cards") or [{}])[0]
    if one.get("was_now") and " → " in one["was_now"]:     # Н-9, п. 5: три слова до и после места
        import transcript as T
        data = T.load(json_path)
        place = next((r for r in data.get("review") or [] if r.get("id") == aid), None)
        if place is not None:
            result["context"] = _context(data, place, one["was_now"].split(" → ", 1)[1], _place_ids(data, place),
                                         dry=True)
    return result


PLAN_WAITING = ("saved", "pending_new", "revert_pending", "skipped")
# T257-2: ответ не вписался прошлым «Применить», но следующее «Применить» попробует снова (он в decisions или
# free_answers) — в списке он тоже нужен; отрицание и подсказка стенограмму не меняют и строки не получают
PLAN_RETRY = ("blocked_preflight", "apply_conflict", "source_conflict", "not_found", "not_applied",
              "listen_mismatch", "pause_refused", "undo_conflict", "not_heard")
CONTEXT_WORDS = 3


def _split(data, item, extra=()):
    """Слова нынешней стенограммы относительно места: (все до, на месте, все после) словами-словарями или None.
    extra — ID слов, которые считаются словами места при любом времени (их заменяет ответ)."""
    import transcript as T
    times = T._place_time(item)
    if times is None:
        return None
    t1, t2 = times
    words = sorted((w for seg in data.get("segments") or [] for w in seg.get("words") or []
                    if isinstance(w.get("s"), (int, float))), key=lambda w: w["s"])
    own = (set(item.get("word_ids") or []) if not T.is_gap_place(item) else set()) | set(extra)
    before, middle, after = [], [], []
    for w in words:
        if w.get("word_id") in own:
            middle.append(w)
        elif w["s"] < t1 - 0.005:
            before.append(w)
        elif w["s"] >= t2 - 0.005 and w["s"] > t1:
            after.append(w)
        else:
            middle.append(w)
    return before, middle, after


def _window(data, item):
    """Слова нынешней стенограммы вокруг места: (CONTEXT_WORDS до, CONTEXT_WORDS после) словами-словарями или None."""
    parts = _split(data, item)
    return None if parts is None else (parts[0][-CONTEXT_WORDS:], parts[2][:CONTEXT_WORDS])


# окно «стало» пробного прогона своего ответа (transcript, журнал правки): слова любого говорящего с началом от
# t1 − 0,01 до t2 + 0,01 (+0,05 для вставленных) правленых слов уже в нём
DRY_BEFORE, DRY_AFTER = 0.01, 0.06


def _context(data, item, center=None, ids=(), dry=False):
    """«в тексте будет»: по CONTEXT_WORDS слов нынешней стенограммы до и после места, между ними — слова на месте,
    где слова ids заменены на center (там, где стояло первое из них; ids пусто — все слова места; ids нет в тексте — center перед ними).

    center=None — ответ слов не меняет: на месте все его нынешние слова. П2-11: у места «модели расходятся» и сбоя
    прохода нет word_ids, а кнопка прослушивания слова оставляет — показ «∅» был неверен. T368-5: слова внутри
    места, не входящие в ids (наложение другого говорящего), «Применить» не трогает — и показ их не теряет.
    dry — center взят из «стало» пробного прогона своего ответа: слова в его окне (DRY_*) уже в center, второй раз
    их не добавлять (O368-1)."""
    ids = set(ids) if center is not None else set()
    parts = _split(data, item, ids)
    if parts is None:
        return None
    before, middle, after = parts
    if center is not None and not ids:      # слова места не названы — «Применить» ищет их по времени: заменяются все
        ids = {w.get("word_id") for w in middle}
    starts = [w["s"] for w in middle if w.get("word_id") in ids]
    if dry and starts:
        lo, hi = min(starts) - DRY_BEFORE, max(starts) + DRY_AFTER
        ids |= {w.get("word_id") for w in middle if lo <= w["s"] <= hi}
    shown, placed = [], False
    for w in middle:
        if w.get("word_id") in ids:
            if not placed and center:
                shown.append(center)
            placed = True
        else:
            shown.append(str(w.get("w", "")))
    if center and not placed:
        shown.insert(0, center)
    return {"before": " ".join(w["w"] for w in before[-CONTEXT_WORDS:]), "center": " ".join(shown),
            "after": " ".join(w["w"] for w in after[:CONTEXT_WORDS])}


def _place_ids(data, place):
    """ID слов места, которые заменяет ответ: у пропуска — слова паузы, иначе _place_words (как _words)."""
    import transcript as T
    if T.is_gap_place(place or {}):
        found = T.place_words(data, place)
        return list(found[0]) if found else []
    return [w.get("word_id") for w in P._place_words(data, place)]


def _words(data, place):
    """Слова места текстом; у пропуска — слова паузы (transcript.place_words), а не word_ids пакета."""
    by_id = {w.get("word_id"): w for seg in data.get("segments") or [] for w in seg.get("words") or []}
    return " ".join(by_id[i].get("w", "") for i in _place_ids(data, place) if i in by_id)


def _free_dry(json_path, markdown, aid, answer, restored):
    """Свободный ответ без записи: на нынешней стенограмме или (restored, T257b-1) — на месте после снятия
    прежнего ответа. Восстановленный текст подставляется черновиком ответов (recordings.answer_draft): его же
    читают transcript.load и пакет."""
    if restored is None:
        return P.apply_free(json_path, markdown, {aid: answer}, dry_run=True)
    import recordings
    state = P.read_pack_state(json_path)
    with recordings.answer_draft(json_path, restored, state, {}):
        return P.apply_free(json_path, markdown, {aid: answer}, dry_run=True)


def apply_plan(json_path, markdown):
    """Н-9, PR В (эскиз 7, слово владельца 28.11): список перед «Применить» — что изменится, что останется как
    было, что не впишется. Без записи; те же проверки, что у «Применить» и предпросмотра (answer_guard,
    preflight_answers, apply_free с dry_run). -> {"rows": [{id, group, …}]}; group: change | keep | refresh |
    blocked. refresh — слова места изменились: после «Применить» по месту будет новая редакция карточки
    (core.refresh_unapplicable_cards, только хранение в базе); blocked — нужно действие человека (ответ за словами места, ответы двух
    карточек на одни слова: не впишется ни один)."""
    import transcript as T
    import vocab
    man = P.manifest(json_path) or {}
    items = {it.get("id"): it for it in man.get("items") or []}
    store = P.answers_state(json_path, {"answers": {}})
    states = P.answer_states_of(store, man)
    applied = P._applied_map(store)
    free = P.free_answers(json_path)
    decisions, drep = P.decisions(json_path)
    retry = {d.get("id") for d in decisions} | set(free)
    replace = set(drep.get("replace") or [])
    numbers = P.card_order(man)
    # T257b-4: решения нет не по выбору человека, а по отказу проверки decisions — та же причина, что даст «Применить»
    refused = {aid: (drep.get("source_conflict_why") or {}).get(aid) or drep.get("source_conflict")
               or P.OUTCOME_REASONS["source_conflict"] for aid in drep.get("source_conflict_ids") or []}
    refused.update({aid: P.OUTCOME_REASONS["not_heard"] for aid in drep.get("not_heard") or []})
    refused.update({u.get("id"): u.get("why") or P.OUTCOME_REASONS["undo_conflict"]
                    for u in drep.get("undo_conflicts") or [] if u.get("id")})
    retry |= set(refused)                   # T257c-1: повторный отказ — в списке с причиной, а не пропадает

    def listed(aid):
        state = (states.get(aid) or {}).get("state")
        if aid not in store.get("answers", {}):
            return False
        if state == "skipped":      # пропуск, уже прошедший «Применить», в списке не нужен: отметка та же
            return applied.get(aid) != P._sig(store["answers"][aid])
        return state in PLAN_WAITING or (state in PLAN_RETRY and aid in retry)
    waiting = [it["id"] for it in man.get("items") or [] if listed(it["id"])]
    # блок Р: метки всех мест — страница передаёт их обратно в api/apply (OR-1); спорное и ждущее место — в списке
    # с причиной, хотя выбранного ответа у него нет (SR-8)
    labels = {aid: place["place_seq"] for aid, place in (store.get("places") or {}).items()}
    disputed = [{"id": aid, "group": "blocked", "why": P.place_skip_why(place["state"]), "state": place["state"]}
                for aid, place in (store.get("places") or {}).items() if P.place_skip_why(place["state"])]
    if not waiting:
        return {"rows": disputed, "labels": labels}
    data = T.load(json_path)
    priority_context = vocab.priority_context(data)
    places = {r.get("id"): r for r in data.get("review") or []}
    partners = {}
    for conflict in P.preflight_answers(json_path, markdown, decisions, free):
        for aid in conflict["cards"]:
            partners.setdefault(aid, set()).update(c for c in conflict["cards"] if c != aid)
    rows = []
    windows = {}        # К29-1: id слов вокруг места у каждой строки «в тексте будет»

    def context(aid, view, spot, center, dry=False):
        window = _window(view, spot)
        windows[aid] = {w.get("word_id") for part in window or () for w in part} - {None}
        return _context(view, spot, center, _place_ids(view, spot), dry)
    for aid in waiting:
        answer = store["answers"][aid]
        place = places.get(aid) or items[aid]
        row = {"id": aid}
        if answer.get("kind") == "skip":
            rows.append({**row, "group": "keep", "kind": "skip"})
            continue
        guard = P.answer_guard(json_path, markdown, aid, answer) if answer.get("kind") != "revert" else None
        if not guard and aid in replace and answer.get("kind") == "free" and P.free_outside_card(
                json_path, markdown, items[aid], places.get(aid) or {}, data, aid, answer, replacing=True):
            guard = P.FREE_OUTSIDE              # T257b-1: как в «Применить» — замена проверяется до снятия прежнего
        if guard:
            renew = False
            if guard != P.FREE_OUTSIDE and aid in places:   # будет ли новая редакция (append_cards)
                q = {k: items[aid].get(k) for k in ("question", "options", "recommended", "answer_mode", "note",
                                                    "overlap_card")
                     if items[aid].get(k) is not None}
                new, _ = P._card(T, data, places[aid], {**q, "id": aid}, priority_context)
                renew = new is not None and not P._same_question(items[aid], new)
            rows.append({**row, "group": "refresh" if renew else "blocked", "why": guard})
            continue
        if aid in partners:
            rows.append({**row, "group": "blocked", "partners": sorted(partners[aid])})
            continue
        view, spot, undone = data, place, None
        if aid in replace:
            # T257b-1: «Применить» сначала снимает прежний ответ по снимку, новый вносит в восстановленное место
            undone = T.undo_preview(json_path, aid, (store.get("undo_snapshots") or {}).get(aid))
            if not undone.get("reverted"):
                rows.append({**row, "group": "blocked", "why": P.REPLACE_REFUSED.format(n=numbers.get(aid, "?"))})
                continue
            view = {**data, "segments": undone["segments"], "review": undone["review"]}
            spot = next((r for r in undone["review"] if r.get("id") == aid), place)
        if aid in free:
            dry = _free_dry(json_path, markdown, aid, free[aid], view if undone else None)
            human = [h["why"] for h in dry.get("left_to_human") or [] if h.get("id") == aid]
            failed = bool(human or dry.get("not_found") or (undone and aid not in (dry.get("successful_ids") or [])))
            if failed:                                # программа не впишет ответ сама: место останется человеку
                rows.append({**row, "group": "blocked", "why": human[0] if human else
                             "слова этой карточки не найдены в нынешнем тексте" if dry.get("not_found") else
                             P.OUTCOME_REASONS["not_applied"]})
                continue
            one = (dry.get("cards") or [{}])[0]
            was_now = one.get("was_now") or ""
            if not was_now and aid in (dry.get("confirm_as_is") or []):
                # T257c-2: ответ совпал со словами места — они остаются, место закрывается «как есть»
                was_now = f"{_words(data, place)} → {_words(view, spot)}"
            dry = " → " in (one.get("was_now") or "")       # «стало» пробного прогона, не слова места (T257c-2)
            center = was_now.split(" → ", 1)[1] if " → " in was_now else free[aid].get("text", "")
            rows.append({**row, "group": "change", "was_now": was_now, "warnings": one.get("warnings") or [],
                         "context": context(aid, view, spot, center, dry)})
            continue
        decision = next((d for d in decisions if d.get("id") == aid), None)
        if decision is None and aid in drep.get("pending_new", []):
            # T257-3: новый выбор поверх внесённого, а снимка для снятия прежнего нет — не впишется
            rows.append({**row, "group": "blocked", "why": P.OUTCOME_REASONS["pending_new"]})
            continue
        if decision is not None and "_undo_snapshot" in decision:
            # T257-6: отмена — удастся ли восстановление сейчас и что будет в тексте после неё
            undo = T.undo_preview(json_path, aid, decision["_undo_snapshot"])
            if not undo.get("reverted"):
                why = undo.get("conflict") or ""
                rows.append({**row, "group": "blocked", "why": P.UNDO_LATER_EDIT
                             if decision["_undo_snapshot"] and why.startswith("нет снимка или после ответа") else why})
                continue
            after = {**data, "segments": undo["segments"], "review": undo["review"]}
            back = next((r for r in undo["review"] if r.get("id") == aid), place)
            was = " ".join(w.get("w", "") for w in P._place_words(data, place))
            now = " ".join(w.get("w", "") for w in P._place_words(after, back))
            rows.append({**row, "group": "change", "was_now": f"{was} → {now}",
                         "context": context(aid, after, back, now)})
            continue
        if decision is None and aid in refused:     # T257b-4: выбор человека не принят — не «оставили прежнее»
            rows.append({**row, "group": "blocked", "why": refused[aid]})
            continue
        if decision is None:                      # ответ не меняет стенограмму (отрицание, «оставить как есть»)
            rows.append({**row, "group": "keep", "kind": "kept"})
            continue
        # решение без текста слова места не меняет: в строке — все нынешние слова места (П2-11, T368-5)
        center = decision.get("text") or None
        rows.append({**row, "group": "change", "context": context(aid, view, spot, center)})
    # К29-1: соседние слова строки взяты из текста до «Применить»; если их место меняет другая карточка списка,
    # строка называет её номер — страница не обещает «в тексте будет» без оговорки
    mine = {r["id"]: set((places.get(r["id"]) or items.get(r["id"]) or {}).get("word_ids") or []) for r in rows if r["group"] == "change"}
    for r in rows:
        if r["group"] == "change" and r.get("context"):
            near = [o for o in mine if o != r["id"] and mine[o] & windows.get(r["id"], set())]
            if near:
                r["near"] = near
    return {"rows": rows + disputed, "labels": labels}


def _is_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _clip_rel(rel):
    """Ссылка на клип из адреса страницы: clips/….mp3 без «..», обратной косой черты и корня, или None."""
    rel = unquote(rel)
    p = PurePosixPath(rel)
    if "\\" in rel or p.is_absolute() or ".." in p.parts or p.suffix.lower() != ".mp3" or p.parts[:1] != ("clips",):
        return None
    return rel


def _old_packs(json_path, man):
    """Прежние папки пакета, собранного в другом месте: перенос П7 (legacy_job_json) и сборка по другому пути
    стенограммы (job_json — восстановление базы в новые корни). Пакет, собранный здесь же, их не имеет: его клипы,
    удалённые apply_answers с drop_audio, нигде не ищутся и заново не режутся."""
    here = os.path.normcase(os.path.abspath(str(json_path)))
    out = []
    for old in (man.get("legacy_job_json"), man.get("job_json")):
        if isinstance(old, str) and old and os.path.normcase(os.path.abspath(old)) != here and old not in out:
            out.append(old)
    return out


def legacy_clip(json_path, rel, man=None):
    """Клип карточки из прежней папки пакета (рядом со стенограммой, по которой пакет собран) или None.

    Перенос и восстановление клипы не копируют (Р-3): ссылка clips/<id>.mp3 указывает в новую папку пакета, а файл
    остался в прежней. Только чтение: путь должен быть клипом карточки или её истории в текущем manifest, .mp3 без
    «..», и после resolve() — внутри <прежняя папка пакета>/clips. Прежние папки — только по manifest (_old_packs)."""
    rel = _clip_rel(rel)
    if rel is None:
        return None
    man = (P.manifest(json_path) or {}) if man is None else man
    listed = set()
    for it in man.get("items") or []:
        if isinstance(it, dict):
            listed.update(ref.get("clip") for ref in [it] + [h for h in it.get("history") or [] if isinstance(h, dict)])
    ref = next((c for c in listed if c == rel), None)       # путь — из manifest, не из адреса запроса
    if ref is None:
        return None
    for old_json in _old_packs(json_path, man):
        clips = os.path.realpath(P.pack_dir(old_json) / "clips")
        f = os.path.realpath(os.path.join(clips, *PurePosixPath(ref).parts[1:]))
        if f.startswith(clips + os.sep) and os.path.isfile(f):
            return Path(f)
    return None


# П2-10: звука места нет — что видит человек на карточке вместо плеера
NO_AUDIO = ("Звука этого места нет: файл записи не найден{where}. Положите запись туда под прежним именем и обновите "
            "страницу — звук появится; до этого можно ответить своим текстом.")
# T368-3: по месту аудио лежит другая запись (или сверить её не с чем) — клип не режется: чужой звук хуже, чем никакого
OTHER_AUDIO = ("Звука этого места нет: файл «{src}» — не та запись, по которой собраны карточки. Положите на это "
               "место исходную запись и обновите страницу — звук появится; до этого можно ответить своим текстом.")
UNREADABLE_AUDIO = ("Звука этого места нет: файл записи «{src}» не удалось прочитать. Проверьте, что он доступен "
                    "(не занят другой программой, есть права на чтение), и обновите страницу; до этого можно ответить "
                    "своим текстом.")
# O368-3: сверить запись не с чем — звук не восстановится, не обещать
NO_FINGERPRINT = ("Звука этого места нет: клипа нет, а нарезать его заново нельзя — у записи нет отпечатка, по "
                  "которому можно проверить, что файл записи тот же. Ответьте своим текстом.")
_RECUT = threading.Lock()
_DIGESTS = {}       # путь аудио → (размер, время изменения, SHA-256): страница не считает хэш большой записи заново


def _audio(data, man):
    """Аудио записи для повторной нарезки: (путь, состояние). Состояние: "ok" — файл по месту аудио записи совпал
    с отпечатком (audio_sha256 пакета или записи); "unverified" — отпечатка нет, сверить не с чем; "missing" — файла
    нет или место не указано; "unreadable" — файл не прочитался (не кэшируется: может пройти); "other" — хэш другой."""
    src = data.get("file") or ""
    want = man.get("audio_sha256") or data.get("audio_sha256")
    if not want:
        return src, "unverified"
    if not (src and Path(src).is_absolute() and Path(src).is_file()):
        return src, "missing"
    try:
        st = os.stat(src)
    except OSError:
        return src, "unreadable"
    key = (st.st_size, st.st_mtime_ns)
    known = _DIGESTS.get(src)
    if not known or known[0] != key:
        import runinfo
        digest = runinfo.sha256_file(src)
        if digest is None:
            return src, "unreadable"
        known = _DIGESTS[src] = (key, digest)
    return src, "ok" if known[1] == want else "other"


def _own_clips_dir(pd):
    """<папка пакета>/clips для записи нового клипа или None, если clips — ссылка или junction (её разрешённый путь
    не совпадает с ней самой): иначе новый файл ушёл бы за пределы папки пакета (T368-4)."""
    clips = os.path.join(os.path.realpath(pd), "clips")
    return clips if os.path.normcase(os.path.realpath(clips)) == os.path.normcase(clips) else None


LEGACY_PAD_AFTER = 1.5      # запас после места у клипов пакетов до П2-9 (без clip_len)


def recut_clip(json_path, rel):
    """П2-10: клип карточки, нарезанный заново из нынешнего аудио записи, или None.

    Клип — производное звука записи. Пакет собран в другом месте (_old_packs), файла клипа нет ни в нынешней, ни в
    прежней папке (другой компьютер) — клип режется заново из аудио по месту аудио записи, только если его хэш
    совпал с отпечатком пакета (audio_sha256), с тем же началом (clip_t1/clip_t2 карточки остаются верны) и той же
    длиной (clip_len, П2-9: запас по причинам места, общий звук соседей). У карточек без clip_len (пакеты до П2-9) —
    до конца звучания места (слова, начатые в нём, не дальше MAX_WORD_TAIL) и прежних 1,5 с после. Только клип карточки
    текущего manifest; файл пишется во временный и переименовывается, чтобы страница не отдала недорезанный."""
    rel = _clip_rel(rel)
    man = P.manifest(json_path) or {}
    if rel is None or not _old_packs(json_path, man):
        return None
    items = [it for it in man.get("items") or [] if isinstance(it, dict) and it.get("clip") == rel]
    clips = _own_clips_dir(P.pack_dir(json_path))
    if not items or clips is None:
        return None
    # путь — из manifest (ссылка карточки), не из адреса запроса; и он только внутри <папка пакета>/clips
    out = os.path.realpath(os.path.join(clips, *PurePosixPath(items[0]["clip"]).parts[1:]))
    if not out.startswith(clips + os.sep):
        return None
    out = Path(out)
    import transcript as T
    data = T.load(json_path)
    src, state = _audio(data, man)
    if state != "ok":
        return None
    words = [w for seg in data.get("segments") or [] for w in seg.get("words") or []
             if isinstance(w.get("s"), (int, float)) and isinstance(w.get("e"), (int, float))]
    tail = getattr(P, "MAX_WORD_TAIL", 5.0)
    try:
        start = max(0.0, min(float(it["t1"]) - float(it["clip_t1"]) for it in items))
        stops = []
        for it in items:
            if it.get("clip_len") is not None:
                stops.append(float(it["t1"]) - float(it["clip_t1"]) + float(it["clip_len"]))
                continue
            t1, t2 = float(it["t1"]), float(it["t2"])
            sound = max([t2] + [w["e"] for w in words if t1 - 0.005 <= w["s"] <= t2 + 0.005])
            stops.append(min(sound, t2 + tail) + LEGACY_PAD_AFTER)
    except (KeyError, TypeError, ValueError):
        return None
    with _RECUT:
        if out.is_file():
            return out.resolve()
        tmp = out.with_name(f"{out.stem}.{uuid.uuid4().hex}.part.mp3")
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            exe = shutil.which("ffmpeg")
            if not exe:
                raise RuntimeError("ffmpeg не найден в PATH")
            subprocess.run([exe, "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-to", f"{max(stops):.2f}",
                            "-i", str(src), "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "64k", str(tmp)],
                           check=True, capture_output=True, timeout=120)
            os.replace(tmp, out)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            print("[page] клип не нарезан заново из записи", file=sys.stderr, flush=True)
            Path(tmp).unlink(missing_ok=True)
            return None
    return out.resolve()


def clip_notes(json_path, man):
    """П2-10: {id карточки: надпись} для карточек, у которых файла клипа нет ни в папке пакета, ни в прежней, а
    нарезка заново (recut_clip) сейчас невозможна — с тем, что сделать. Звук «появится» обещается, только если
    нарезка станет возможной: пакет собран в другом месте и у записи есть отпечаток (O368-3, O368-4). Пакет,
    собранный здесь (клипы удалены drop_audio), надписи не получает: страница скажет об ошибке загрузки звука."""
    pd = P.pack_dir(json_path)
    absent = [it["id"] for it in man.get("items") or [] if isinstance(it, dict) and it.get("clip")
              and not (pd / str(it["clip"])).is_file() and legacy_clip(json_path, it["clip"], man) is None]
    if not absent or not _old_packs(json_path, man):
        return {}
    import transcript as T
    src, state = _audio(T.load(json_path), man)
    if state == "ok":
        return {}
    if state == "missing":
        where = f" — «{src}»" if src and Path(src).is_absolute() else " (у записи не указано место аудио)"
        text = NO_AUDIO.format(where=where)
    elif state == "other":
        text = OTHER_AUDIO.format(src=src)
    elif state == "unreadable":
        text = UNREADABLE_AUDIO.format(src=src)
    else:
        text = NO_FINGERPRINT
    return dict.fromkeys(absent, text)


def page_manifest(json_path):
    """Локальный manifest: актуальные подписи говорящих в карточках и заголовке, плюс clip_missing."""
    manifest = P.manifest(json_path)
    if manifest is None:
        return None
    import transcript as T
    data = T.load(json_path)
    speaker_names = data.get("speaker_names")
    if not isinstance(speaker_names, dict):
        speaker_names = {}
    current_source = manifest.get("source_revision") == data.get("source_revision")
    items = []
    for item in manifest.get("items") or []:
        if not isinstance(item, dict):
            items.append(item)
            continue
        row = dict(item)
        label = _speaker_label_for_card(data, row) if current_source else None
        if label:
            row["speaker"] = speaker_names.get(label) or label
        items.append(row)
    current = dict(manifest, items=items, speakers=data.get("speakers") or [],
                   speaker_names=speaker_names)
    try:
        notes = clip_notes(json_path, manifest)
    except Exception as ex:
        print(f"[page] надписи о звуке не собраны: {type(ex).__name__}", file=sys.stderr, flush=True)
        notes = {}
    if notes:
        current["items"] = [dict(it, clip_missing=notes[it["id"]]) if isinstance(it, dict)
                            and it.get("id") in notes else it for it in items]
    return current


def _segment_label(segment):
    label = segment.get("label") or segment.get("speaker")
    return label if isinstance(label, str) and label.strip() else None


def _time_number(value, default=0.0):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return value if isinstance(value, float) and math.isfinite(value) else default


def _speaker_label_for_card(data, item):
    """Определить метку ближайшего сегмента к месту карточки, в том числе при одинаковых именах кластеров."""
    at = _time_number(item.get("t1", item.get("t")))
    speaker = item.get("speaker")
    names = data.get("speaker_names")
    if not isinstance(names, dict):
        names = {}
    candidates = []
    for order, segment in enumerate(data.get("segments") or []):
        if not isinstance(segment, dict):
            continue
        rows = [(segment, _time_number(segment.get("start")), _time_number(segment.get("end")), 0)]
        rows.extend((insert, _time_number(insert.get("t", segment.get("start"))),
                     _time_number(insert.get("t", segment.get("start"))), insert_index + 1)
                    for insert_index, insert in enumerate(segment.get("inserts") or [])
                    if isinstance(insert, dict))
        for row, start, end, suborder in rows:
            label = _segment_label(row)
            if not label:
                continue
            if end < start:
                start, end = end, start
            distance = start - at if at < start else at - end if at > end else 0.0
            matches = speaker in (label, row.get("speaker"), names.get(label))
            candidates.append((not matches, distance, order, suborder, label))
    return min(candidates)[4] if candidates else None


def _speaker_version(data):
    """Отпечаток ревизий стенограммы; проверка записи всё равно выполняется в transcript.rename."""
    revision = [data.get("source_revision"), data.get("review_revision")]
    raw = json.dumps(revision, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def speaker_names_payload(json_path, manifest=None):
    """Имена и первые фразы кластеров для локального экрана подтверждения."""
    import transcript as T
    data = T.load(json_path)
    segments = [s for s in data.get("segments") or [] if isinstance(s, dict)]
    clusters = {}

    def add(label, start, end, text, order):
        if not label:
            return
        row = clusters.setdefault(label, {"label": label, "duration": 0.0, "first": float("inf"),
                                          "samples": [], "order": order})
        start, end = _time_number(start), _time_number(end)
        row["duration"] += max(0.0, end - start)
        row["first"] = min(row["first"], start)
        if isinstance(text, str) and text.strip():
            row["samples"].append((start, order, " ".join(text.split())[:240]))

    for order, segment in enumerate(segments):
        add(_segment_label(segment), segment.get("start"), segment.get("end"), segment.get("text"), order)
        for insert_index, insert in enumerate(segment.get("inserts") or []):
            if isinstance(insert, dict):
                at = insert.get("t", segment.get("start"))
                add(_segment_label(insert), at, at, insert.get("text"), order + insert_index + 1)

    rows = sorted(clusters.values(), key=lambda row: (-row["duration"], row["first"], row["order"]))
    if len(rows) <= 1:
        return {"version": _speaker_version(data), "speakers": []}

    suggestions = []
    try:
        participants, _ = P.participants(json_path)
        suggestions.extend(participants.values())
    except (OSError, ValueError, RuntimeError):
        pass
    try:
        import vocab
        binding = vocab.transcript_binding(data)
        if binding.get("vocab_status") == "valid" and not binding.get("conflict"):
            _, dictionary = vocab.inspect(binding["vocab_path"], "quality.vocab")
            if isinstance(dictionary, dict):
                suggestions.extend(person.get("name") for person in dictionary.get("participants") or []
                                   if isinstance(person, dict))
    except (OSError, ValueError, RuntimeError):
        pass
    saved_names = data.get("speaker_names") or {}
    if isinstance(saved_names, dict):
        suggestions.extend(saved_names.values())
    suggestions.extend(segment.get("speaker") for segment in segments
                       if isinstance(segment.get("speaker"), str))
    labels = set(clusters)
    suggestions = list(dict.fromkeys(
        name.strip() for name in suggestions if isinstance(name, str) and name.strip()
        and name.strip() not in labels
        and len(name.strip()) <= 80 and not any(unicodedata.category(ch).startswith("C") for ch in name)
    ))

    man = manifest if manifest is not None else (P.manifest(json_path) or {})
    cards = sorted((item for item in man.get("items") or [] if isinstance(item, dict))
                   if man.get("source_revision") == data.get("source_revision") else [],
                   key=lambda item: _time_number(item.get("t1", item.get("t"))))
    clip_by_label = {}
    for item in cards:
        label = _speaker_label_for_card(data, item)
        clip = item.get("clip")
        if label and label not in clip_by_label and isinstance(clip, str) and _clip_rel(clip):
            clip_by_label[label] = _clip_rel(clip)

    result = []
    for row in rows:
        label = row["label"]
        samples = [text for _, _, text in sorted(row["samples"])[:2]]
        current_name = saved_names.get(label) if isinstance(saved_names, dict) else None
        if not isinstance(current_name, str) or not current_name.strip():
            current_name = next((segment.get("speaker") for segment in segments
                                 if _segment_label(segment) == label and isinstance(segment.get("speaker"), str)), label)
        result.append({"label": label, "name": current_name, "sample": "\n".join(samples),
                       "clip": clip_by_label.get(label), "suggestions": suggestions})
    return {"version": _speaker_version(data), "speakers": result}


def apply_speaker_names(json_path, obj):
    """Записать только выбранные имена как действие выбранного человека."""
    import recordings
    import transcript as T

    if not isinstance(obj, dict) or not isinstance(obj.get("names"), dict):
        raise ValueError("неверный список имён говорящих")
    participant = obj.get("participant")
    if not isinstance(participant, str) or not participant.strip():
        raise ValueError(NO_PARTICIPANT)
    names = obj["names"]
    with recordings.operation_for_document(json_path, "human", user_id=participant):
        data = T.load(json_path)
        labels = set()
        for segment in data.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            label = _segment_label(segment)
            if label:
                labels.add(label)
            for insert in segment.get("inserts") or []:
                if isinstance(insert, dict):
                    label = _segment_label(insert)
                    if label:
                        labels.add(label)
        if any(not isinstance(label, str) or label not in labels for label in names):
            raise ValueError("неизвестная метка говорящего")
        if set(names) != labels:
            raise ValueError("выберите действие для каждого говорящего")

        clean = {}
        for label, name in names.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("имя говорящего пустое")
            name = name.strip()
            if len(label) > 80 or len(name) > 80 or any(
                    unicodedata.category(char).startswith("C") for char in label + name):
                raise ValueError("имя говорящего содержит недопустимые символы")
            clean[label] = name

        current = data.get("speaker_names") or {}
        naming_rows = data.get("speaker_naming") if isinstance(data.get("speaker_naming"), dict) else {}
        naming_ok = all(not isinstance(item, dict) or item.get("confirmed") is True
                        for item in naming_rows.values())
        same = bool(clean) and data.get("names_source") == "rename" and data.get("names_confirmed") is True \
            and naming_ok and all(current.get(label) == name for label, name in clean.items())
        if obj.get("version") != _speaker_version(data):
            if same:
                return {"unchanged": True, "mapping": current}
            raise ValueError("версия стенограммы изменилась: обновите страницу и повторите")
        if not clean or same:
            return {"unchanged": True, "mapping": current}
        expected = {"source_revision": data.get("source_revision"),
                    "review_revision": data.get("review_revision")}
        renamed, unknown = T.rename(json_path, data.get("markdown"), clean,
                                    expected_versions=expected, user_id=participant, confirm_naming=True)
        result = {"unchanged": False, "speakers": renamed.get("speakers"),
                  "mapping": renamed.get("speaker_names")}
        if unknown:
            result["warning"] = f"таких меток нет в расшифровке: {unknown}"
        return result


def byte_range(header, size):
    """Один диапазон заголовка Range (bytes=a-b, a-, -n) -> (начало, конец включительно); None — отдать файл
    целиком (заголовка нет, он непонятен, несколько диапазонов или конец раньше начала); False — диапазон
    за концом файла (ответ 416)."""
    m = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", (header or "").strip())
    if not m or not (m[1] or m[2]):
        return None
    if not m[1]:
        n = int(m[2])
        return (max(0, size - n), size - 1) if n and size else False
    start = int(m[1])
    if start >= size:
        return False
    end = min(int(m[2]), size - 1) if m[2] else size - 1
    return (start, end) if end >= start else None


def bind_free_port(start, handler, attempts=20):
    """Первый свободный порт начиная с start -> (сервер, порт) или (None, None)."""
    for port in range(start, start + attempts):
        try:
            return ExclusiveHTTPServer(("127.0.0.1", port), handler), port
        except OSError:
            continue
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("json_path")
    ap.add_argument("--status")
    ap.add_argument("--markdown")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--hours", type=float, default=3.0)
    a = ap.parse_args()
    pd = P.pack_dir(a.json_path)
    last = [time.time()]
    lock = threading.Lock()
    token = secrets.token_urlsafe(32)
    prefix = f"/{token}/"

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # URL содержит секрет сессии: не записывать запрос целиком в журнал.
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8", close=False, headers=None):
            b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b)

        def _length(self):
            """Объявленная длина тела POST или None, если заголовок неверен или тело идёт частями."""
            length = self.headers.get("Content-Length", "")
            if len(length) > 12 or not length.isascii() or not length.isdecimal() or self.headers.get("Transfer-Encoding"):
                return None
            return int(length)

        def _refuse(self, code, body):
            """Ранний отказ на POST, пока тело ещё не прочитано. Закрытие соединения с непрочитанным телом в Windows
            даёт клиенту сброс (WinError 10053) вместо ответа: браузер видит обрыв, а не отказ. Поэтому объявленное
            тело до MAX_DRAIN_BYTES дочитывается и отбрасывается, всё вместе не дольше DRAIN_TIMEOUT от начала (общий
            срок: перед каждым куском сокету ставится остаток), потом идёт ответ; больше, без длины или не пришедшее
            в срок — отвечаем сразу, соединение закрывается. Тот же приём — в workflow_page.py."""
            n = self._length()
            if n and n <= MAX_DRAIN_BYTES:
                deadline = time.monotonic() + DRAIN_TIMEOUT
                left = n
                try:
                    while left > 0:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.connection.settimeout(remaining)
                        chunk = self.rfile.read1(min(65536, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                except OSError:
                    pass
                self.connection.settimeout(DRAIN_TIMEOUT)     # запись ответа — со своим запасом, не с остатком срока
            self._send(code, body, close=True)

        def _path(self, post=False):
            refuse = self._refuse if post else self._send
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != host:
                refuse(403, {"error": "недопустимый адрес"})
                return None
            if post and self.headers.get("Origin") != f"http://{host}":
                refuse(403, {"error": "недопустимый источник"})
                return None
            u = urlparse(self.path)
            if not u.path.startswith(prefix):
                refuse(403, {"error": "недействительная сессия"})
                return None
            return u.path[len(prefix):]

        def do_GET(self):
            try:
                u = self._path()
                if u is None:
                    return
                last[0] = time.time()
                if u in ("", "index.html"):
                    html = local_page("cards.html")
                    return self._send(200, SKELETON.replace("{BODY}", html).encode("utf-8"), "text/html; charset=utf-8")
                if u == "transcript.html":
                    html = local_page("transcript.html")
                    return self._send(200, SKELETON.replace("{BODY}", html).encode("utf-8"), "text/html; charset=utf-8")
                if u == "api/answers":
                    return self._send(200, answers_payload(a.json_path))
                if u == "api/transcript":
                    return self._send(200, transcript_payload(a.json_path))
                if u == "api/speakers":
                    return self._send(200, speaker_names_payload(a.json_path, P.manifest(a.json_path)))
                if u == "manifest.json":
                    manifest = page_manifest(a.json_path)
                    if manifest is None:
                        return self._send(404, {"error": "пакет разбора не найден"})
                    return self._send(200, manifest)
                f = (pd / u).resolve()
                if pd.resolve() in f.parents and f.is_file() and (f.parent == pd.resolve() or
                        (pd / "clips").resolve() in f.parents) \
                        and f.name != "answers.json":
                    return self._send_file(f)
                # клип старой карточки перенесённого пакета — из прежней папки пакета, только чтение (Р-3)
                f = legacy_clip(a.json_path, u)
                if f is None:           # П2-10: клипа нет и в прежней папке — нарезать заново из записи
                    f = recut_clip(a.json_path, u)
                if f is not None:
                    return self._send_file(f)
                self._send(404, {"error": "не найдено"})
            except Exception as ex:
                print(f"[page] ошибка запроса: {type(ex).__name__}", file=sys.stderr, flush=True)
                return self._send(500, {"error": safe_error(ex)})

        def _send_file(self, f):
            """Файл пакета; с Range — его часть (206): без этого Chromium не перематывает клип."""
            data = f.read_bytes()
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            rng = byte_range(self.headers.get("Range"), len(data))
            if rng is False:
                return self._send(416, b"", ctype, headers={"Content-Range": f"bytes */{len(data)}",
                                                            "Accept-Ranges": "bytes"})
            if rng is None:
                return self._send(200, data, ctype, headers={"Accept-Ranges": "bytes"})
            start, end = rng
            return self._send(206, data[start:end + 1], ctype, headers={
                "Content-Range": f"bytes {start}-{end}/{len(data)}", "Accept-Ranges": "bytes"})

        def do_POST(self):
            u = self._path(post=True)
            if u is None:
                return
            if u not in ("api/answer", "api/voice", "api/apply", "api/preview", "api/plan", "api/event",
                         "api/participant", "api/speaker-names"):
                return self._refuse(404, {"error": "не найдено"})
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            types = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/wav": "wav"}
            if (u != "api/voice" and ctype != "application/json") or (u == "api/voice" and ctype not in types):
                return self._refuse(415, {"error": "недопустимый тип данных"})
            n = self._length()
            if n is None:
                return self._refuse(400, {"error": "неверная длина запроса"})
            if n <= 0 or n > (MAX_VOICE_BYTES if u == "api/voice" else MAX_ANSWER_BYTES):
                return self._refuse(413, {"error": "недопустимый размер запроса"})
            self.connection.settimeout(30)
            try:
                body = self.rfile.read(n)
                if len(body) != n:
                    return self._send(400, {"error": "неполный запрос"})
                last[0] = time.time()
                if u == "api/preview":
                    obj = json.loads(body.decode("utf-8"))
                    man = P.manifest(a.json_path) or {}
                    item = next((it for it in man.get("items", []) if isinstance(obj, dict)
                                 and it.get("id") == obj.get("id")), None)
                    if not isinstance(obj, dict) or obj.get("version") != man.get("version") or item is None \
                            or not isinstance(obj.get("text"), str) or not obj["text"].strip():
                        return self._send(400, {"error": "неверная карточка, версия или текст"})
                    stale = P.rev_refusal(obj.get("rev"), item)
                    if stale:
                        return self._send(400, {"error": stale})
                    with lock:
                        result = preview_answer(a.json_path, a.markdown, obj["id"], obj["text"])
                    return self._send(200, result)
                if u == "api/plan":                 # Н-9, PR В: список перед «Применить», без записи
                    obj = json.loads(body.decode("utf-8"))
                    if not isinstance(obj, dict) or obj.get("version") != (P.manifest(a.json_path) or {}).get("version"):
                        return self._send(400, {"error": "версия пакета изменилась"})
                    if not a.markdown:
                        return self._send(400, {"error": "путь к Markdown не указан; запустите страницу через review-page"})
                    with lock:
                        return self._send(200, apply_plan(a.json_path, a.markdown))
                if u == "api/apply":
                    obj = json.loads(body.decode("utf-8"))
                    if not isinstance(obj, dict) or obj.get("version") != (P.manifest(a.json_path) or {}).get("version"):
                        return self._send(400, {"error": "версия пакета изменилась"})
                    if not a.markdown:
                        return self._send(400, {"error": "путь к Markdown не указан; запустите страницу через review-page"})
                    seen = obj.get("seen")
                    if not isinstance(seen, dict) or any(type(v) is not int for v in seen.values()):
                        return self._send(400, {"error": "нет меток мест: обновите список перед «Применить»"})
                    if not isinstance(obj.get("participant"), str):
                        return self._send(400, {"error": NO_PARTICIPANT})
                    import core
                    import core_apply
                    with lock:     # автор решения — участник, выбранный на странице (Р4, А1)
                        rep = core_apply.apply_answers(a.json_path, a.markdown, seen=seen,
                                                       user_id=obj["participant"])
                        # Н-9, PR В: слова места изменились — по месту сразу новая редакция карточки
                        rep = core.refresh_unapplicable_cards(a.json_path, rep)
                    return self._send(200, rep)
                if u == "api/answer":
                    ans = json.loads(body.decode("utf-8"))
                    if not isinstance(ans, dict):
                        return self._send(400, {"error": "ожидается объект ответа"})
                    # Браузер не должен указывать произвольный путь к аудиофайлу.
                    ans.pop("audio", None)
                    submit_id = ans.pop("submit_id", None)      # ключ нажатия (план Р, 2.3): повтор — прежний итог
                    if submit_id is not None and not _is_uuid(submit_id):
                        return self._send(400, {"error": "неверный ключ отправки"})
                    participant = ans.pop("participant", None)  # автор ответа — выбранный участник (Р4, А1)
                    if not isinstance(participant, str):
                        return self._send(400, {"error": NO_PARTICIPANT})
                    with lock:
                        rep = P.add_answers(a.json_path, [ans], "local", trusted_actor="human",
                                            submission_id=submit_id, user_id=participant)
                    return self._send(200, rep)
                if u == "api/participant":                  # Р4, OR-2: «Добавить участника»; ролей нет
                    obj = json.loads(body.decode("utf-8"))
                    with lock:
                        user = P.add_participant(a.json_path, obj.get("name") if isinstance(obj, dict) else None)
                    return self._send(200, {"user_id": user["user_id"], "name": user["display_name"]})
                if u == "api/speaker-names":
                    obj = json.loads(body.decode("utf-8"))
                    with lock:
                        result = apply_speaker_names(a.json_path, obj)
                    return self._send(200, result)
                if u == "api/event":
                    event = json.loads(body.decode("utf-8"))
                    if not isinstance(event, dict):
                        return self._send(400, {"error": "ожидается объект события"})
                    # показ несёт участника (Р5, TR-8); вкладка, открытая до обновления, поля не шлёт — её показ
                    # пишется без участника и с ответом не связывается. Присланный пустой — отказ как неизвестному
                    participant = event.get("participant")
                    if participant is not None and not isinstance(participant, str):
                        return self._send(400, {"error": NO_PARTICIPANT})
                    with lock:
                        rep = P.add_interaction_event(
                            a.json_path, event.get("id"), event.get("version"),
                            event.get("type"), event.get("session"), event.get("rev"), user_id=participant)
                    return self._send(200, rep)
                if u == "api/voice":
                    q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                    man = P.manifest(a.json_path) or {}
                    item = next((it for it in man.get("items", []) if it.get("id") == q.get("id")), None)
                    if q.get("version") != man.get("version") or item is None:
                        return self._send(400, {"error": "неизвестная карточка или версия"})
                    rev = q.get("rev")
                    stale = P.rev_refusal(int(rev) if rev is not None and rev.isdecimal() and rev.isascii()
                                          else rev, item)
                    if stale:
                        return self._send(400, {"error": stale})
                    f = pd / "voice" / f"page-{uuid.uuid4().hex}.{types[ctype]}"
                    f.parent.mkdir(exist_ok=True)
                    f.write_bytes(body)
                    text = P.recognize_here([f]).get(str(f), "")
                    return self._send(200, {"heard": text, "match": P.match(text, item)})
            except Exception as ex:
                print(f"[page] ошибка запроса: {type(ex).__name__}", file=sys.stderr, flush=True)
                error = safe_error(ex)
                # T277-2: общая фраза — исключение могло случиться и после записи; страница скажет «неизвестно»
                flag = {"unknown": True} if error.startswith(GENERIC_ERROR) else (
                    {"partial": True} if error.startswith(PARTIAL_WRITE) else {})
                return self._send(400, {"error": error, **flag})
            self._send(404, {"error": "не найдено"})

    srv, port = bind_free_port(a.port, H)
    if srv is None:
        raise SystemExit("нет свободного порта")
    url = f"http://127.0.0.1:{port}{prefix}"
    st = {"state": "running", "kind": "review_page", "stage": "страница открыта", "url": url, "progress": 0,
          "started_ts": round(time.time(), 1), "stage_started_ts": round(time.time(), 1),
          "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    if a.status:
        P._write(a.status, st)

    def idle():
        while time.time() - last[0] < a.hours * 3600:
            time.sleep(30)
        srv.shutdown()

    threading.Thread(target=idle, daemon=True).start()
    # При прямом запуске без файла статуса адрес больше негде получить.
    print(f"[page] сервер запущен на порту {port}" if a.status else f"[page] {url}",
          file=sys.stderr, flush=True)
    srv.serve_forever()
    if a.status:
        P._write(a.status, {**st, "state": "done", "stage": "страница закрыта (простой)",
                            "updated": time.strftime("%Y-%m-%d %H:%M:%S")})


if __name__ == "__main__":
    main()
