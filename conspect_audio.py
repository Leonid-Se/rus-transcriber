"""Resolver «место свёртки → слова исходной ревизии → звук» (шаг D1, без UI).

Свёртка читается по явной ревизии самой свёртки, стенограмма — строго по
`source_revision` этой свёртки через `storage.get_revision`. Текущая ревизия
никогда не подставляется вместо исходной: отсутствующая ревизия, слово, время
или отпечаток аудио — структурированный отказ (`ResolveError` с кодом),
клип при отказе не строится. Аудио разрешается по текущему месту
(`recordings.audio_file` + root/relative той же привязки), старый абсолютный
путь из снимка не используется; отпечаток `audio_sha256` исходного снимка
обязателен и сверяется с текущим файлом. Нарезка — только
`review_pack.cut_clip` (он округляет границы до 0,01 с), через временный файл
с атомарной публикацией; повтор не меняет базу, аудио и документы.

Селекторы: `section_index` — `payload.evidence[index]["evidence"]` плюс
каждая отсылка `also` раздела отдельным списком слов,
`quote_id` — ключ `payload.quotes`, диапазоны строятся отдельно по каждой
части цитаты. Слова одного списка, идущие в исходной ревизии не подряд,
режутся отдельными клипами по связным частям — об этом говорит
предупреждение `noncontiguous_words`; `completeness: "complete"` означает,
что разрешены все выбранные слова, включая `also`.
"""
import contextlib
import hashlib
import math
import os
import shutil
import sqlite3
import tempfile
import uuid
from collections import Counter
from pathlib import Path

import recordings
import review_pack
import storage


class ResolveError(Exception):
    """Структурированный отказ resolver: код и ID, из-за которых отказано."""

    def __init__(self, code, message=None, *, missing_word_ids=(), duplicate_word_ids=(),
                 invalid_word_ids=()):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.missing_word_ids = list(missing_word_ids)
        self.duplicate_word_ids = list(duplicate_word_ids)
        self.invalid_word_ids = list(invalid_word_ids)

    def to_dict(self):
        return {"code": self.code, "message": self.message,
                "missing_word_ids": list(self.missing_word_ids),
                "duplicate_word_ids": list(self.duplicate_word_ids),
                "invalid_word_ids": list(self.invalid_word_ids)}


def _check_arguments(conspect_revision, section_index, quote_id):
    if (section_index is None) == (quote_id is None):
        raise ResolveError("invalid_selector", "нужен ровно один селектор: section_index или quote_id")
    if type(conspect_revision) is not int or conspect_revision < 1:
        raise ResolveError("invalid_request", "ревизия свёртки должна быть целым номером от 1")
    if section_index is not None and (type(section_index) is not int or section_index < 0):
        raise ResolveError("invalid_selector", "section_index должен быть индексом от 0")
    if quote_id is not None and (not isinstance(quote_id, str) or not quote_id):
        raise ResolveError("invalid_selector", "quote_id должен быть непустой строкой")


def _rounded(seconds):
    """Время клипа, как его нарезает `cut_clip`: форматирование до 0,01 с."""
    return float(f"{seconds:.2f}")


def _load_conspect(store, conspect_id, conspect_revision):
    try:
        conspect = store.get_conspect(conspect_id, conspect_revision)
    except KeyError:
        raise ResolveError("conspect_not_found",
                           f"свёртка {conspect_id} ревизии {conspect_revision} не найдена") from None
    except storage.StorageError as exc:
        raise ResolveError("conspect_damaged", f"свёртка повреждена: {exc}") from exc
    except ValueError as exc:
        raise ResolveError("invalid_request", f"некорректные аргументы свёртки: {exc}") from exc
    payload = conspect.get("payload") if isinstance(conspect, dict) else None
    recording_id = conspect.get("recording_id") if isinstance(conspect, dict) else None
    source_revision = conspect.get("source_revision") if isinstance(conspect, dict) else None
    if (not isinstance(payload, dict) or not isinstance(recording_id, str) or not recording_id
            or type(source_revision) is not int or source_revision < 1
            or payload.get("recording_id") != recording_id
            or payload.get("source_revision") != source_revision
            or conspect.get("revision") not in (None, conspect_revision)):
        raise ResolveError("conspect_metadata_mismatch",
                           "метаданные свёртки не совпадают с её содержимым")
    return conspect, payload, recording_id, source_revision


def _load_source(store, recording_id, source_revision):
    try:
        source = store.get_revision(recording_id, "transcript", source_revision)
    except KeyError:
        raise ResolveError("source_revision_missing",
                           f"исходная ревизия стенограммы {source_revision} не найдена") from None
    except (storage.StorageError, ValueError) as exc:
        raise ResolveError("source_revision_damaged",
                           f"исходная ревизия стенограммы повреждена: {exc}") from exc
    payload = source.get("payload") if isinstance(source, dict) else None
    if not isinstance(payload, dict):
        raise ResolveError("source_revision_damaged", "исходный снимок стенограммы повреждён")
    return payload


def _word_index(payload):
    """Индекс слов снимка: слово → (запись, позиция в стенограмме); дублоны снимка отдельно."""
    segments = payload.get("segments")
    if not isinstance(segments, list):
        raise ResolveError("source_revision_damaged", "в исходном снимке нет списка реплик")
    index, order, duplicates = {}, {}, set()
    position = 0
    for segment in segments:
        if not isinstance(segment, dict):
            raise ResolveError("source_revision_damaged", "реплика исходного снимка повреждена")
        words = segment.get("words", [])
        if not isinstance(words, list):
            raise ResolveError("source_revision_damaged", "слова реплики исходного снимка повреждены")
        for word in words:
            if not isinstance(word, dict):
                raise ResolveError("source_revision_damaged", "слово исходного снимка повреждено")
            word_id = word.get("word_id")
            if isinstance(word_id, str) and word_id:
                if word_id in index:
                    duplicates.add(word_id)
                else:
                    index[word_id] = word
                    order[word_id] = position
            position += 1
    return index, order, duplicates


def _selected_source_parts(payload, section_index, quote_id):
    """Исходные части выбора: раздел — основное evidence и каждая отсылка also,
    цитата — по части на элемент `parts`. Вид части хранится в её словаре."""
    if section_index is not None:
        evidence = payload.get("evidence")
        if not isinstance(evidence, list):
            raise ResolveError("evidence_missing", "у свёртки нет разделов evidence")
        if section_index >= len(evidence):
            raise ResolveError("section_not_found", f"раздела {section_index} в свёртке нет")
        section = evidence[section_index]
        word_ids = section.get("evidence") if isinstance(section, dict) else None
        if not isinstance(word_ids, list):
            raise ResolveError("evidence_missing", f"у раздела {section_index} нет списка слов")
        if not word_ids:
            raise ResolveError("evidence_empty", f"раздел {section_index} не ссылается ни на одно слово")
        source_parts = [{"kind": "evidence", "also_index": None, "word_ids": list(word_ids)}]
        also = section.get("also") if isinstance(section, dict) else None
        if also is not None:
            if not isinstance(also, list):
                raise ResolveError("also_malformed", f"у раздела {section_index} отсылки also не списком")
            for also_index, also_ids in enumerate(also):
                if not isinstance(also_ids, list) or not also_ids:
                    raise ResolveError("also_malformed",
                                       f"отсылка also №{also_index} раздела {section_index} без списка слов")
                source_parts.append({"kind": "also", "also_index": also_index,
                                     "word_ids": list(also_ids)})
        return source_parts
    quotes = payload.get("quotes")
    if not isinstance(quotes, dict) or quote_id not in quotes:
        unlinked = payload.get("unlinked") or []
        unlinked_ids = {str(item.get("id")) for item in unlinked if isinstance(item, dict)}
        if quote_id in unlinked_ids:
            raise ResolveError("quote_unlinked", f"цитата {quote_id} не привязана к словам")
        raise ResolveError("quote_not_found", f"цитаты {quote_id} в свёртке нет")
    quote = quotes[quote_id]
    parts = quote.get("parts") if isinstance(quote, dict) else None
    if not isinstance(parts, list) or not parts:
        raise ResolveError("quote_unlinked", f"цитата {quote_id} не привязана к словам")
    source_parts = []
    for part in parts:
        word_ids = part.get("word_ids") if isinstance(part, dict) else None
        if not isinstance(word_ids, list) or not word_ids:
            raise ResolveError("quote_unlinked",
                               f"часть цитаты {quote_id} не привязана к словам по ID")
        source_parts.append({"kind": "quote", "also_index": None, "word_ids": list(word_ids)})
    return source_parts


def _split_runs(word_ids, order):
    """Связные отрезки списка по порядку слов снимка: разрыв — где следующее слово не идёт сразу за предыдущим."""
    runs = [[word_ids[0]]]
    for word_id in word_ids[1:]:
        if order[word_id] == order[runs[-1][-1]] + 1:
            runs[-1].append(word_id)
        else:
            runs.append([word_id])
    return runs


def _build_parts(source_parts, index, order):
    """Диапазоны клипов: один на связный отрезок каждой исходной части, с предупреждениями о разрывах."""
    by_position = {position: word_id for word_id, position in order.items()}
    parts, warnings = [], []
    for source_index, source in enumerate(source_parts):
        runs = _split_runs(source["word_ids"], order)
        positions = sorted(order[word_id] for word_id in source["word_ids"])
        selected = set(source["word_ids"])
        intervening_ids = [by_position[position] for position in range(positions[0], positions[-1] + 1)
                           if position in by_position and by_position[position] not in selected]
        invalid_intervening_ids = [word_id for word_id in intervening_ids if not _valid_word(index[word_id])]
        if invalid_intervening_ids:
            raise ResolveError(
                "word_invalid",
                "у промежуточных слов исходной ревизии нет текста или корректного времени",
                invalid_word_ids=invalid_intervening_ids)
        if len(runs) > 1 or intervening_ids:
            warnings.append({"code": "noncontiguous_words", "kind": source["kind"],
                             "also_index": source["also_index"], "source_index": source_index,
                             "word_ids": list(source["word_ids"]),
                             "intervening_word_ids": intervening_ids,
                             "intervening_words": [{"word_id": word_id, "w": index[word_id]["w"]}
                                                    for word_id in intervening_ids],
                             "part_indices": list(range(len(parts), len(parts) + len(runs)))})
        for run in runs:
            words = [{"word_id": word_id, "w": index[word_id]["w"],
                      "s": float(index[word_id]["s"]), "e": float(index[word_id]["e"])} for word_id in run]
            t1 = min(item["s"] for item in words)
            t2 = max(item["e"] for item in words)
            parts.append({"index": len(parts), "kind": source["kind"],
                          "also_index": source["also_index"], "source_index": source_index,
                          "word_ids": list(run), "words": words,
                          "text": " ".join(item["w"] for item in words),
                          "t1": t1, "t2": t2, "clip_t1": _rounded(t1), "clip_t2": _rounded(t2)})
    return parts, warnings


def _valid_word(word):
    if not isinstance(word.get("w"), str):
        return False
    times = []
    for key in ("s", "e"):
        value = word.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return False
        times.append(value)
    return times[0] < times[1]


def _resolve_words(word_lists, index, source_duplicates):
    flat = [word_id for part in word_lists for word_id in part]
    text_ids, invalid = [], []
    for word_id in flat:
        if isinstance(word_id, str) and word_id:
            text_ids.append(word_id)
        else:
            invalid.append(repr(word_id))
    counts = Counter(text_ids)
    duplicates = []
    for word_id in text_ids:
        if (counts[word_id] > 1 or word_id in source_duplicates) and word_id not in duplicates:
            duplicates.append(word_id)
    missing = []
    for word_id in text_ids:
        if word_id not in index and word_id not in missing:
            missing.append(word_id)
    for word_id in dict.fromkeys(text_ids):
        if word_id in index and word_id not in duplicates and not _valid_word(index[word_id]):
            invalid.append(word_id)
    if duplicates:
        raise ResolveError("duplicate_word_id", "word_id повторяется в выборе или в исходном снимке",
                           missing_word_ids=missing, duplicate_word_ids=duplicates,
                           invalid_word_ids=invalid)
    if missing:
        raise ResolveError("word_not_found", "слова исходной ревизии не найдены",
                           missing_word_ids=missing, invalid_word_ids=invalid)
    if invalid:
        raise ResolveError("word_invalid", "у слов исходной ревизии нет текста или корректного времени",
                           invalid_word_ids=invalid)
    return text_ids


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _current_audio(store, recording_id, source_payload, audio_cache=None):
    """Текущее место аудио и проверка отпечатка; старый абсолютный путь не участвует."""
    try:
        binding = store.db.execute(
            "SELECT r.audio_root_id, r.audio_relative FROM recordings r "
            "JOIN audio_places a ON a.place_id=r.audio_root_id "
            "WHERE r.recording_id=? AND (SELECT locked FROM restore_guard WHERE id=1)=0",
            (recording_id,)).fetchone()
    except sqlite3.Error as exc:
        raise ResolveError("audio_unavailable", f"место аудио недоступно: {exc}") from exc
    if binding is None or not binding["audio_relative"]:
        raise ResolveError("audio_unavailable", "текущая привязка аудио недоступна")
    try:
        audio_path = recordings.audio_file(store, recording_id)
    except (storage.StorageError, ValueError, OSError) as exc:
        raise ResolveError("audio_unavailable", f"текущее место аудио недоступно: {exc}") from exc
    if audio_path is None:
        raise ResolveError("audio_unavailable", "текущая привязка аудио недоступна")
    path = Path(audio_path)
    if not path.is_file():
        raise ResolveError("audio_missing", "файл аудио по текущему месту не найден")
    expected = source_payload.get("audio_sha256")
    if not isinstance(expected, str) or not expected.strip():
        raise ResolveError("audio_fingerprint_missing",
                           "у исходного снимка нет отпечатка audio_sha256")
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if audio_cache is not None and key in audio_cache:
            actual = audio_cache[key]
        else:
            actual = _sha256(path)
            after = path.stat()
            if audio_cache is not None and (after.st_mtime_ns, after.st_size) == (stat.st_mtime_ns, stat.st_size):
                audio_cache[key] = actual
    except OSError as exc:
        raise ResolveError("audio_unavailable", f"аудио не читается: {exc}") from exc
    if actual != expected.strip().lower():
        raise ResolveError("audio_fingerprint_mismatch", "текущий файл не совпадает с исходным отпечатком")
    return {"audio_root_id": binding["audio_root_id"], "audio_relative": binding["audio_relative"],
            "audio_path": str(path), "audio_status": "ok", "audio_sha256_status": "ok",
            "audio_sha256": actual}


def resolve(store, conspect_id, conspect_revision, *, section_index=None, quote_id=None):
    """Строго разрешить место свёртки в слова исходной ревизии и проверенное аудио.

    Успех — словарь с `word_ids`/`words`/`parts` (диапазон и округлённое время
    клипа по каждой связной части, включая `also`), охватывающим `t1`/`t2`,
    текущими `audio_root_id`/`audio_relative`/`audio_path`,
    `completeness: "complete"` и предупреждениями. Отказ — `ResolveError`.
    """
    _check_arguments(conspect_revision, section_index, quote_id)
    conspect, payload, recording_id, source_revision = _load_conspect(
        store, conspect_id, conspect_revision)
    source_payload = _load_source(store, recording_id, source_revision)
    index, order, source_duplicates = _word_index(source_payload)
    source_parts = _selected_source_parts(payload, section_index, quote_id)
    _resolve_words([part["word_ids"] for part in source_parts], index, source_duplicates)
    audio = _current_audio(store, recording_id, source_payload)

    parts, warnings = _build_parts(source_parts, index, order)
    flat_words = [word for part in parts for word in part["words"]]
    return {"conspect_id": conspect_id, "conspect_revision": conspect_revision,
            "recording_id": recording_id, "source_revision": source_revision,
            "section_index": section_index, "quote_id": quote_id,
            "word_ids": [item["word_id"] for item in flat_words], "words": flat_words,
            "also_word_ids": [word_id for part in source_parts if part["kind"] == "also"
                              for word_id in part["word_ids"]],
            "text": " ".join(item["w"] for item in flat_words), "parts": parts,
            "t1": min(part["t1"] for part in parts), "t2": max(part["t2"] for part in parts),
            **audio, "completeness": "complete", "warnings": warnings}


def preview_places(store, conspect_id, conspect_revision):
    """Места свёртки для экрана одной явной ревизии: разделы и цитаты с селекторами.

    Селектор места — (`conspect_id`, `conspect_revision`, `section_index` или
    `quote_id`); индекс места в `payload.evidence`/ключах `payload.quotes`, а не
    номер экранного абзаца. Каждое место помечено `complete`, только если все
    его слова (включая `also`) есть в исходной ревизии и аудио по текущему
    месту совпало по отпечатку; иначе `incomplete` с причиной отказа — экран
    такое место показывает без кнопки звука. Пути аудио в предпросмотр не
    попадают. Не найденная или повреждённая свёртка — `ResolveError` вызывающему.
    """
    if type(conspect_revision) is not int or conspect_revision < 1:
        raise ResolveError("invalid_request", "ревизия свёртки должна быть целым номером от 1")
    _conspect, payload, recording_id, source_revision = _load_conspect(
        store, conspect_id, conspect_revision)
    return _preview_places(payload, recording_id, source_revision, conspect_id,
                           conspect_revision, store)


def preview_places_for_payload(payload, recording_id, source_revision, *, conspect_id,
                               conspect_revision, store, audio_cache=None):
    """Предпросмотр по уже загруженному payload свёртки (список конспектов экрана).

    Свёртка второй раз не читается; расхождение payload с заданными записью и
    исходной ревизией — тот же отказ метаданных, что в `resolve`.
    """
    if type(conspect_revision) is not int or conspect_revision < 1:
        raise ResolveError("invalid_request", "ревизия свёртки должна быть целым номером от 1")
    if not isinstance(payload, dict):
        raise ResolveError("conspect_damaged", "содержимое свёртки повреждено")
    if payload.get("recording_id") not in (None, recording_id) \
            or payload.get("source_revision") not in (None, source_revision):
        raise ResolveError("conspect_metadata_mismatch",
                           "метаданные свёртки не совпадают с её содержимым")
    return _preview_places(payload, recording_id, source_revision, conspect_id,
                           conspect_revision, store, audio_cache)


def _preview_places(payload, recording_id, source_revision, conspect_id, conspect_revision, store, audio_cache=None):
    if not ((isinstance(payload.get("evidence"), list) and payload["evidence"])
            or (isinstance(payload.get("quotes"), dict) and payload["quotes"])
            or (isinstance(payload.get("unlinked"), list) and payload["unlinked"])):
        return {"conspect_id": conspect_id, "conspect_revision": conspect_revision,
                "recording_id": recording_id, "source_revision": source_revision, "places": []}
    index = order = source_duplicates = None
    blocked = None
    try:
        source_payload = _load_source(store, recording_id, source_revision)
        index, order, source_duplicates = _word_index(source_payload)
    except ResolveError as exc:
        blocked = exc
        source_payload = None
    if blocked is None:
        try:
            _current_audio(store, recording_id, source_payload, audio_cache)
        except ResolveError as exc:
            blocked = exc

    def place(kind, title, **selector):
        result = {"kind": kind, "title": title, "conspect_id": conspect_id,
                  "conspect_revision": conspect_revision, "source_revision": source_revision,
                  "section_index": selector.get("section_index"), "quote_id": selector.get("quote_id"),
                  "completeness": "incomplete", "error": None, "parts": [], "words": [],
                  "text": "", "warnings": []}
        if blocked is not None and index is None:
            result["error"] = blocked.to_dict()
            return result
        try:
            source_parts = _selected_source_parts(payload, section_index=selector.get("section_index"),
                                                  quote_id=selector.get("quote_id"))
            _resolve_words([part["word_ids"] for part in source_parts], index, source_duplicates)
        except ResolveError as exc:
            result["error"] = exc.to_dict()
            return result
        parts, warnings = _build_parts(source_parts, index, order)
        result["parts"] = parts
        result["words"] = [word for part in parts for word in part["words"]]
        result["text"] = " ".join(word["w"] for word in result["words"])
        result["warnings"] = warnings
        if blocked is not None:
            result["error"] = blocked.to_dict()
        else:
            result["completeness"] = "complete"
        return result

    places = []
    evidence = payload.get("evidence")
    if isinstance(evidence, list):
        for section_index, section in enumerate(evidence):
            title = section.get("text") if isinstance(section, dict) else None
            places.append(place("section", title if isinstance(title, str) else "",
                                section_index=section_index))
    quotes = payload.get("quotes")
    seen_quotes = set()
    if isinstance(quotes, dict):
        for quote_id, quote in quotes.items():
            seen_quotes.add(str(quote_id))
            title = ""
            if isinstance(quote, dict):
                for key in ("author", "base"):
                    if isinstance(quote.get(key), str) and quote[key]:
                        title = quote[key]
                        break
            places.append(place("quote", title, quote_id=str(quote_id)))
    unlinked = payload.get("unlinked")
    if isinstance(unlinked, list):
        for item in unlinked:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            quote_id = str(item["id"])
            if quote_id in seen_quotes:
                continue
            seen_quotes.add(quote_id)
            title = item.get("quote") if isinstance(item.get("quote"), str) else ""
            places.append(place("quote", title, quote_id=quote_id))
    return {"conspect_id": conspect_id, "conspect_revision": conspect_revision,
            "recording_id": recording_id, "source_revision": source_revision, "places": places}


def _remove(paths):
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def build_clip(store, conspect_id, conspect_revision, *, section_index=None, quote_id=None,
               out_dir=None, cut_clip=None):
    """Построить клип(ы) по свежему `resolve`: один файл на часть, публикация атомарная.

    Нарезка — только `cut_clip` по умолчанию `review_pack.cut_clip`; подмена
    нужна тестам. Временные файлы лежат в `out_dir` и публикуются `os.replace`
    лишь после успешной нарезки всех частей. Возврат: `resolved` и `clips`
    с `part_index`, `t1`, `t2`, `path` по каждой части.
    """
    resolved = resolve(store, conspect_id, conspect_revision,
                       section_index=section_index, quote_id=quote_id)
    directory = Path(out_dir) if out_dir is not None else Path(
        tempfile.mkdtemp(prefix="conspect-audio-"))
    backend = cut_clip if cut_clip is not None else review_pack.cut_clip
    temporaries = []
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for part in resolved["parts"]:
            fd, temporary_name = tempfile.mkstemp(prefix=".tmp-", suffix=".mp3", dir=str(directory))
            os.close(fd)
            temporary = Path(temporary_name)
            temporaries.append(temporary)
            backend(resolved["audio_path"], part["t1"], part["t2"], str(temporary))
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise RuntimeError("backend нарезки не создал файл клипа")
    except Exception as exc:
        _remove(temporaries)
        raise ResolveError("clip_failed", f"нарезка не выполнена: {exc}") from exc
    clips = []
    try:
        for part, temporary in zip(resolved["parts"], temporaries):
            published = directory / f"conspect-clip-{uuid.uuid4().hex}.mp3"
            os.replace(temporary, published)
            clips.append({"part_index": part["index"], "kind": part["kind"],
                          "also_index": part["also_index"], "t1": part["t1"], "t2": part["t2"],
                          "clip_t1": part["clip_t1"], "clip_t2": part["clip_t2"],
                          "path": str(published)})
    except OSError as exc:
        _remove(temporaries)
        _remove([item["path"] for item in clips])
        raise ResolveError("clip_failed", f"публикация клипа не выполнена: {exc}") from exc
    return {"resolved": resolved, "clips": clips}


@contextlib.contextmanager
def clip_request(store, conspect_id, conspect_revision, *, section_index=None, quote_id=None,
                 cut_clip=None):
    """Один запрос звука: свой временный каталог клипов и уборка в конце блока.

    Внутри блока файлы клипов из `build_clip` читаемы; после блока каталог
    запроса удалён целиком, в том числе при отказе и ошибке чтения. Параллельные
    запросы получают разные каталоги (`tempfile.mkdtemp`) и не пересекаются.
    """
    directory = Path(tempfile.mkdtemp(prefix="conspect-audio-request-"))
    try:
        yield build_clip(store, conspect_id, conspect_revision, section_index=section_index,
                         quote_id=quote_id, out_dir=directory, cut_clip=cut_clip)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
