"""Привязка мест разбора у записей, перенесённых из старых файлов (П7): сверка со временем (S24-1, S24-2).

Перенос старых файлов (`tools/import_legacy.py`, удалён в У-1) переводил ссылку места «реплика + номера слов»
(`seg/w1/w2`) в ID слов (`word_ids`). Два его допущения были неверны:
- S24-1: номера слов принимались без сверки со временем, хотя старый файловый режим их после правок человека не
  пересчитывал. Место получало ID чужих слов той же реплики, и пометки об этом нет;
- S24-2: по времени перенос искал слова, кончающиеся не позже `t2`, а в старых файлах `t2` — начало последнего
  слова. Последнее слово места выпадало из `word_ids`.

Нынешний код верит `word_ids` места. Сверять их с `t1/t2` можно только в ревизии переноса — первой ревизии
записи с `quality.migration` (`recordings.migration_info`): в ней правок ещё не было. Позже `_relink_places`
переносит `word_ids` на слова правки, а `t1/t2` места не меняет, поэтому сверка нынешних данных со временем
ложно отказала бы нормальным местам.

Правило слов по времени — то же, что у ответа (`transcript._find_span` без `word_ids`): начало слова в
`[t1 − 0,01; t2 + 0,01]`, реплика того же говорящего.

Проверка (`check_store`, `rt.py legacy-anchor-check`) только читает. Ремонт (`repair_store`,
`rt.py legacy-anchor-repair --apply`; решение владельца 28.11) — после подтверждения человека (confirm.py) и резерва
базы, по одной ревизии на запись, автор — агент (`model`):
- месту возвращаются слова по времени из ревизии переноса, если с переноса не менялись ни привязка места, ни сами
  эти слова; закрытое место, чьи слова правили (правкой отрезка по времени, O265-4), получает слова его времени
  сейчас; иначе место остаётся как есть и называется в отчёте;
- исправленное место получает отметку REPAIRED: защита его больше не держит, и правки слов переносят привязку как
  обычно (O265-3); цитаты свёрток сверяются с верными словами (O265-5), конспекты пересобираются;
- ответ человека, внесённый на чужие слова, снимается по своему снимку отмены (слова и отметки — как до ответа), место
  открывается; без снимка место не трогается — его решает человек;
- карточка открытого места в пакете получает новую редакцию по верным словам; прежний ответ человека не стирается, а
  остаётся в истории карточки с пометкой «не применён», и человек отвечает заново.
- ответ, подтвердивший не все слова места (неполная привязка), снимается так же (T270-1); внесённый и ждущий ответы
  карточки оба остаются в её истории (T270-2).
- подтверждение — только человеком (не confirm_mode: off, T270-5) и на точный план вместе с ревизиями записей:
  запись изменилась (новый ответ, отмена, правка) — ничего не пишется (T270-3), и резерв поэтому — состояние до
  ремонта (T270b-1);
- карточка снятого ответа не собралась заново — ответ не снимается, место не трогается (T270b-2);
- ремонт идёт по записям, общей транзакции на всю базу нет (T270-4, решение: критерий «по одной записи»): каждая
  запись — одной транзакцией, целиком или никак. Сбой или обрыв процесса посередине оставляет уже отремонтированные
  записи отремонтированными, остальные не тронутыми; повторный запуск доделывает (исправленные места в плане —
  «готово»). Файлы записи пишутся из очереди базы: не дописанные при обрыве допишет sync_recording_documents или
  экран. Вернуть всю базу к состоянию до ремонта — резерв.
"""
import copy

import transcript as T

FOREIGN, PARTIAL, OTHER = "foreign", "partial", "other"
KIND_RU = {FOREIGN: "чужие слова", PARTIAL: "не все слова места", OTHER: "другие слова"}

# Что видит человек под карточкой после «Применить» (уточнение к исходу «не применён»). Простыми словами, без
# внутренних имён; {text} — слова, которые звучат в это время по записи в том виде, в каком её перенесли.
ANCHOR_MISMATCH = ("это место перенесено из старых файлов с ошибкой: карточка указывает не на те слова, что стоят в "
                   "стенограмме в это время (по стенограмме здесь «{text}»). Этот ответ не внесён и слов не изменил. "
                   "Сначала нужно исправить привязку места и пересобрать карточку — скажите Claude; ответить на неё "
                   "нужно будет заново")
# T265b-1: место уже исправлено ремонтом, а карточка собрана до ремонта (по прежним словам)
ANCHOR_REBUILD = ("это место перенесено из старых файлов с ошибкой и уже исправлено, а эта карточка собрана до "
                  "исправления и указывает на прежние слова. Этот ответ не внесён и слов не изменил. Карточку нужно "
                  "пересобрать — скажите Claude; ответить на неё нужно будет заново")
# Отметка места после ремонта привязки (ставит ремонт): дальше место сверяется как обычное.
REPAIRED = "anchor_repaired"


def _by_id(data):
    return {w.get("word_id"): w for seg in data.get("segments") or [] for w in seg.get("words") or []
            if w.get("word_id")}


def _text(by_id, ids):
    return " ".join(str(by_id[i].get("w", "")) for i in ids if i in by_id)


def place_mismatch(data, place):
    """Сверка одного места с его временем в стенограмме data (ревизия переноса).

    -> None, если место не проверяется (пропуск, нет `word_ids` или конечного времени, какого-то ID нет в data)
    или его слова совпадают со словами по времени; иначе {kind, bound, by_time, bound_text, by_time_text}."""
    if T.is_gap_place(place):
        return None
    ids = place.get("word_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and x for x in ids):
        return None
    times = T._place_time(place)
    if times is None:
        return None
    by_id = _by_id(data)
    if any(x not in by_id for x in ids):
        return None
    by_time = _by_time(data, place)
    if set(ids) == set(by_time):
        return None
    t1, t2 = times
    tol = T.WORD_PLACE_TOLERANCE
    if any(not t1 - tol <= by_id[x]["s"] <= t2 + tol for x in ids):
        kind = FOREIGN
    elif set(ids) < set(by_time):
        kind = PARTIAL
    else:
        kind = OTHER
    return {"kind": kind, "bound": list(ids), "by_time": by_time,
            "bound_text": _text(by_id, ids), "by_time_text": _text(by_id, by_time)}


def migration_mismatches(store, recording_id):
    """{id места: расхождение} по ревизии переноса записи; {} — запись не из переноса или расхождений нет."""
    import recordings
    import storage
    if not recordings.migration_info(store, recording_id):
        return {}
    try:
        transcript = store.get_revision(recording_id, "transcript", 1)["payload"]
        review = store.get_revision(recording_id, "review", 1)["payload"]
    except (KeyError, ValueError, storage.StorageError):
        return {}
    out = {}
    for place in review.get("review") or []:
        if isinstance(place, dict) and place.get("id"):
            found = place_mismatch(transcript, place)
            if found is not None:
                out[place["id"]] = found
    return out


def _card_before_repair(card, place, data):
    """T265b-1: карточка исправленного места несёт прежние слова — собрана до ремонта.

    Карточка без своих `word_ids` ложится на исправленную привязку места. Со своими — прежние, если они не равны
    нынешней привязке места, а слова из них есть в стенограмме: чужие слова, ошибочная неполная привязка переноса или
    её часть после правки человеком до ремонта (С265c-1: «в» → «во время», карточка [«во», «время»], ремонт
    [«во», «время», «срок»]). Слова, которых в стенограмме уже нет (удалены правкой после ремонта), не в счёт: их
    отказ — обычная сверка карточки. Карточка противоречия несёт слова предложения — часть места: если они равны
    нынешним словам противоречия внутри исправленной привязки, карточка нынешняя (T265c-3)."""
    ids = card.get("word_ids")
    if "word_ids" not in card or not ids:
        return False
    ids, bound_now = set(ids), set(place.get("word_ids") or [])
    if ids == bound_now or not ids & set(_by_id(data)):
        return False
    contradiction = set((place.get("contradiction") or {}).get("words") or [])
    return not (contradiction and ids == contradiction and ids <= bound_now)


def card_conflicts(mismatches, data, cards):
    """{id: причина} для ответов, которые легли бы не на те слова.

    mismatches — migration_mismatches; data — нынешняя стенограмма с разбором; cards — {id: карточка или решение}.
    Ответ ложится на `word_ids` карточки, а без них — на `word_ids` места сейчас (transcript.apply_review). Отказ —
    если эти слова не совпадают со словами по времени ни в ревизии переноса, ни в нынешних данных. Нет ID ни там, ни
    там — место ищется по времени, отказа нет. Место с отметкой ремонта (REPAIRED) по переносу не сверяется: после
    ремонта его слова правят как обычно, и `_relink_places` переносит привязку на слова правок (O265-3). Карточку,
    собранную до ремонта по прежним словам, — отказ ANCHOR_REBUILD (T265b-1, _card_before_repair)."""
    if not mismatches:
        return {}
    places = {r.get("id"): r for r in data.get("review") or [] if isinstance(r, dict)}
    out = {}
    for aid, card in cards.items():
        found = mismatches.get(aid)
        place = places.get(aid) or {}
        if found is None:
            continue
        card = card or {}
        if place.get(REPAIRED):
            if _card_before_repair(card, place, data):
                out[aid] = ANCHOR_REBUILD
            continue
        ids = card.get("word_ids") if "word_ids" in card else place.get("word_ids")
        if not ids or set(ids) == set(found["by_time"]):
            continue
        now = _by_time(data, place) if place else []
        if now and set(ids) == set(now):
            continue
        out[aid] = ANCHOR_MISMATCH.format(text=found["by_time_text"] or "—")
    return out


def _marked_by_card(word, aid):
    provenance = (word or {}).get("provenance") or {}
    return any((provenance.get(dim) or {}).get("by") == "human" and (provenance.get(dim) or {}).get("edit") == aid
               for dim in ("text", "speaker"))


def _repaired(place, found):
    # отметка ремонта — главный признак: после ремонта правки слов законно переносят привязку (_relink_places)
    return bool(place) and (bool(place.get(REPAIRED)) or bool(found["by_time"])
                            and set(place.get("word_ids") or []) == set(found["by_time"]))


def record_report(store, recording_id, *, texts=True):
    """Места записи с расхождением и их состояние сейчас; None — запись не из переноса.

    repaired — место исправлено ремонтом (отметка REPAIRED или привязка уже равна словам по времени, С265c-5);
    human_marked — слов места с отметкой человека от этой карточки (ответ «как есть» или вариант),
    human_marked_wrong — из них чужих (их нет среди слов по времени)."""
    import recordings
    if not recordings.migration_info(store, recording_id):
        return None
    mismatches = migration_mismatches(store, recording_id)
    rows = []
    if mismatches:
        current = store.get_current(recording_id)
        words_now = _by_id(current["transcript"]["payload"])
        places_now = {r.get("id"): r for r in current["review"]["payload"].get("review") or []
                      if isinstance(r, dict)}
        for aid, found in mismatches.items():
            place = places_now.get(aid)
            wrong = set(found["bound"]) - set(found["by_time"])
            candidates = set(found["bound"]) | set((place or {}).get("word_ids") or [])
            marked = {x for x in candidates if _marked_by_card(words_now.get(x), aid)}
            row = {"id": aid, "kind": found["kind"], "kind_ru": KIND_RU[found["kind"]],
                   "status": (place or {}).get("status", "open") if place else None,
                   "closed": bool(place) and not T.place_unresolved(place),
                   "repaired": _repaired(place, found),
                   "human_marked": len(marked), "human_marked_wrong": len(marked & wrong)}
            if texts:
                row.update(t=(place or {}).get("t"), speaker=(place or {}).get("speaker"),
                           bound_text=found["bound_text"], by_time_text=found["by_time_text"])
            rows.append(row)
    return {"recording_id": recording_id, "places": rows}


def resolve_recordings(store, recording_ids=None):
    """(ID записей, не найденные). None — все записи базы; иначе полный ID или его начало, подходящее к одной."""
    known = [r[0] for r in store.db.execute("SELECT recording_id FROM recordings ORDER BY recording_id")]
    if recording_ids is None:
        return known, []
    found, not_found = [], []
    for key in recording_ids:
        hits = [rid for rid in known if rid == key] or [rid for rid in known if rid.startswith(key)]
        if len(hits) == 1:
            found.append(hits[0])
        else:
            not_found.append(key)
    return found, not_found


def check_store(store, recording_ids=None, *, texts=True):
    """Сводка по базе (или по названным записям: полный ID или его начало). Только чтение: ничего не пишет.
    Записи, которых нет (или начало подходит к нескольким), — в not_found: опечатка не выглядит как «расхождений нет»."""
    recording_ids, not_found = resolve_recordings(store, recording_ids)
    migrated, records = 0, []
    for rid in recording_ids:
        report = record_report(store, rid, texts=texts)
        if report is None:
            continue
        migrated += 1
        if report["places"]:
            records.append(report)
    places = [row for rec in records for row in rec["places"]]
    by_kind = {}
    for row in places:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
    return {"recordings_checked": len(recording_ids), "migrated": migrated,
            "recordings_with_mismatch": len(records), "places": len(places), "by_kind": by_kind,
            "repaired": sum(1 for row in places if row["repaired"]),
            "closed": sum(1 for row in places if row["closed"]),
            "closed_with_human_marks": sum(1 for row in places if row["closed"] and row["human_marked"]),
            "human_marked_wrong_words": sum(row["human_marked_wrong"] for row in places),
            "records": records, "not_found": not_found, "writes": False}


# ---------- ремонт (решение владельца 28.11: «пусть войдет куда-либо») ----------
REPAIR_ACTION = "Ремонт мест записей, перенесённых из старых файлов"
# Почему у карточки новая редакция: видно человеку в истории карточки («Прежний вопрос (редакция N, …)»).
CARD_WHY = "место перенесено из старых файлов с ошибкой: прежняя карточка указывала не на те слова"
LEFT_NO_PLACE = "места больше нет в разборе"
LEFT_RELINKED = "привязку места меняли после переноса — какие слова верны, решает человек"
LEFT_WORDS_CHANGED = "слова этого времени правили после переноса — какие слова верны, решает человек"
LEFT_NO_TARGET = "по времени места слов не найдено — какие слова верны, решает человек"
LEFT_NO_SNAPSHOT = ("ответ человека внесён на чужие слова, а снять его нельзя: нет снимка отмены или участок с тех "
                    "пор меняли — решает человек")
LEFT_PARTIAL_NO_SNAPSHOT = ("ответ человека подтвердил не все слова места, а снять его нельзя: нет снимка отмены или "
                            "участок с тех пор меняли — решает человек")
# T270b-2: снятый ответ уходит в историю новой редакции карточки; не собралась — ответ не снимается, место не трогается
LEFT_CARD_NOT_REBUILT = ("карточку места не удалось собрать заново по верным словам, а без новой редакции снятый ответ "
                         "человека пропал бы из её истории — место не тронуто, решает человек")
# T270-3: план под замком записи не совпал с подтверждённым — ничего не записано
PLAN_CHANGED = ("запись изменилась после того, как ремонт показали на подтверждение: план ремонта стал другим. "
                "Ничего не записано; запустите ремонт заново — он покажет новый план")
# T270-5: ремонт данных — только по подтверждению человека, режим без подтверждения его не разрешает
OFF_REFUSED = ("Ремонт мест записей требует подтверждения человека, а в настройках подтверждение выключено "
               "(confirm_mode: off). Ничего не выполнено: включите подтверждение и запустите ремонт заново.")


class PlanChanged(RuntimeError):
    """T270-3: план ремонта записи под замком не совпал с подтверждённым."""
_CARD_FIELDS = ("question", "options", "recommended", "answer_mode", "note", "overlap_card")


def _unmark(row, old, aid):
    """Реплика row с отметками человека от карточки aid, возвращёнными к реплике old (до ответа)."""
    row = copy.deepcopy(row)
    words, before = row.get("words") or [], (old or {}).get("words") or []
    if len(words) != len(before):
        return row
    for word, was in zip(words, before):
        provenance = word.get("provenance")
        if not isinstance(provenance, dict):
            continue
        unmarked = False
        for dim in ("text", "speaker"):
            mark = provenance.get(dim) or {}
            if mark.get("by") == "human" and mark.get("edit") == aid:
                unmarked = True
                prior = (was.get("provenance") or {}).get(dim)
                if prior is None:
                    provenance.pop(dim)
                else:
                    provenance[dim] = copy.deepcopy(prior)
        if not provenance and "provenance" not in was:
            word.pop("provenance")
        if unmarked and word.get("by") == "human":       # «как есть» ставит и слову by=human (apply_review)
            if "by" in was:
                word["by"] = was["by"]
            else:
                word.pop("by")
    return row


def marks_only_undo(data, aid, snapshot):
    """Снять ответ по снимку формата 2, когда отмена программы его не снимает (запись менялась после ответа).

    Только если ответ лишь поставил отметки человека: журнал правок с ответа не рос, а реплики участка снимка с
    возвращёнными прежними отметками совпадают с репликами до ответа. -> реплики без ответа или None."""
    if not isinstance(snapshot, dict) or snapshot.get("format") != 2:
        return None
    if snapshot.get("edits_before") != len(data.get("edits") or []):
        return None
    segments = copy.deepcopy(data.get("segments") or [])
    patches = snapshot.get("segment_patches")
    if not isinstance(patches, list) or not patches:
        return None
    for patch in patches:
        start, remove, restore = (patch or {}).get("start"), (patch or {}).get("remove"), (patch or {}).get("restore")
        if (type(start) is not int or type(remove) is not int or not isinstance(restore, list)
                or remove != len(restore) or start < 0 or start + remove > len(segments)):
            return None
        for n, old in enumerate(restore):
            fixed = _unmark(segments[start + n], old, aid)
            if fixed != old:
                return None
            segments[start + n] = fixed
    return segments


def _by_time(data, place):
    """ID слов, что стоят во время места в data (правило ответа: transcript._find_span без word_ids)."""
    loc = T._find_span(data, {k: v for k, v in place.items() if k != "word_ids"})
    return [] if loc is None else \
        [w.get("word_id") for w in (data["segments"][loc[0]].get("words") or [])[loc[1]:loc[2]]]


def repair_plan(store, recording_id):
    """Что сделает ремонт записи; только чтение. None — запись не из переноса.

    -> {"recording_id", "fix": {id места: верные word_ids}, "reopen": [id: снять ответ человека по снимку и
    открыть], "cards": [id: новая редакция карточки], "done": [id: уже верно], "left": [{"id", "why"}]}"""
    import recordings
    if not recordings.migration_info(store, recording_id):
        return None
    plan = {"recording_id": recording_id, "fix": {}, "reopen": [], "cards": [], "done": [], "left": []}
    mismatches = migration_mismatches(store, recording_id)
    if not mismatches:
        return plan
    words_then = _by_id(store.get_revision(recording_id, "transcript", 1)["payload"])
    current = store.get_current(recording_id)
    # T270-3: план — для этих ревизий записи; новый ответ, отмена или правка дают новую ревизию разбора или стенограммы
    plan["revisions"] = {"source_revision": current["transcript"]["revision"],
                         "review_revision": current["review"]["revision"]}
    words_now = _by_id(current["transcript"]["payload"])
    review = current["review"]["payload"]
    places = [r for r in review.get("review") or [] if isinstance(r, dict) and r.get("id") in mismatches]
    pack = (review.get("undo") or {}).get("review_pack") or {}
    import review_answers
    state = review_answers.pack_state(store, recording_id)
    # ответ — строка review_answers, а не ревизия разбора (план Р): новый ответ меняет метку ответов записи
    plan["answer_seq"] = max((r["seq"] for r in state.get("_answer_rows") or []), default=0)
    applied, snapshots = state.get("applied_answers") or {}, state.get("undo_snapshots") or {}
    in_pack = {it.get("id") for it in (pack.get("manifest") or {}).get("items") or []}
    for aid in sorted(set(mismatches) - {p["id"] for p in places}):
        plan["left"].append({"id": aid, "why": LEFT_NO_PLACE})
    for place in places:
        aid, found = place["id"], mismatches[place["id"]]
        target = found["by_time"]
        if _repaired(place, found):
            plan["done"].append(aid)
            continue
        ids_now = list(place.get("word_ids") or [])
        # ответ человека лёг на чужие слова (как до S24): отметка этой карточки на словах вне времени места — на
        # прежних словах привязки или на словах, которые вписал вариант ответа (на них её перенёс _relink_places)
        wrong = any(_marked_by_card(words_now.get(x), aid) for x in (set(found["bound"]) | set(ids_now)) - set(target))
        # T270-1: ответ человека лёг не на все слова места (неполная привязка): он подтвердил часть слов, место
        # закрыто — после исправления привязки остальные слова выглядели бы подтверждёнными; ответ тоже снимается
        marked = {x for x in target if _marked_by_card(words_now.get(x), aid)}
        partial = not wrong and bool(marked) and marked != set(target)
        if (wrong or partial) and not (aid in applied and snapshots.get(aid)):
            plan["left"].append({"id": aid, "why": LEFT_PARTIAL_NO_SNAPSHOT if partial else LEFT_NO_SNAPSHOT})
            continue
        wrong = wrong or partial
        if not wrong and ids_now != found["bound"]:
            plan["left"].append({"id": aid, "why": LEFT_RELINKED})
            continue
        if not target or any(x not in words_now or words_now[x].get("w") != words_then[x].get("w") for x in target):
            # O265-4: место закрыто (правкой отрезка по времени или ответом до переноса), а слова этого времени с
            # переноса правили — верны слова, что стоят в его время сейчас; открытое место решает человек
            now = _by_time(current["transcript"]["payload"], place)
            if not wrong and now and not T.place_unresolved(place):
                plan["fix"][aid] = now
                continue
            plan["left"].append({"id": aid, "why": LEFT_WORDS_CHANGED if target else LEFT_NO_TARGET})
            continue
        plan["fix"][aid] = list(target)
        if wrong:
            plan["reopen"].append(aid)
        if aid in in_pack and (wrong or T.place_unresolved(place)):
            plan["cards"].append(aid)
    return plan


def _undo_marks(jp, aid, snapshot):
    """marks_only_undo и, как у transcript.undo_answer, место открыто, подсказки словаря от ответа сняты."""
    data = T.load(jp)
    segments = marks_only_undo(data, aid, snapshot)
    if segments is None:
        return False
    data["segments"] = segments
    for item in data.get("review") or []:
        if item.get("id") == aid:
            item["status"] = "open"
            item.pop("note", None)
    data["vocab_suggestions"] = [v for v in data.get("vocab_suggestions") or [] if v.get("card") != aid]
    data["review_done"] = T.review_finished(data)
    T.save(data, jp)
    return True


def plan_fingerprint(plan):
    """Что именно делает ремонт записи — для сверки с подтверждённым (T270-3) и отпечатка подтверждения. Ревизии
    записи входят в отпечаток: ответы, снимки отмены и карточки хранятся в ревизии разбора, и любое их изменение после
    показа плана (даже при тех же местах и словах) — другой план."""
    return {"recording_id": plan["recording_id"], "revisions": plan.get("revisions"),
            "answer_seq": plan.get("answer_seq"),
            "fix": {aid: sorted(ids) for aid, ids in plan["fix"].items()},
            "reopen": sorted(plan["reopen"]), "cards": sorted(plan["cards"]),
            "left": sorted(row["id"] for row in plan["left"])}


def _repair_recording(store, recording_id, actor, confirmed=None):
    """Ремонт одной записи одной ревизией (автор — actor). План пересчитывается под замком записи и сверяется с
    подтверждённым (confirmed — plan_fingerprint): другой — PlanChanged, ничего не записано (T270-3). Запись
    в базу — одна транзакция; сбой выгрузки файлов или пересборки конспектов после неё — в out["documents_error"]
    (T270-4): ремонт в базе есть, файлы записи не обновлены."""
    import conspect
    import documents
    import recordings
    import review_pack as P
    import storage
    binding = recordings.document_binding(store, recording_id)
    jp, md = str(binding["root"] / binding["paths"]["json"]), str(binding["root"] / binding["paths"]["md"])
    with conspect.write_lock(jp):
        plan = repair_plan(store, recording_id)
        if confirmed is not None and plan_fingerprint(plan) != confirmed:
            raise PlanChanged(PLAN_CHANGED)
        out = {"recording_id": recording_id, "fixed": [], "reopened": [], "cards": [], "done": plan["done"],
               "left": list(plan["left"]), "written": False}
        if not plan["fix"]:
            return out
        initial = recordings.load_recording(store, recording_id)
        import review_answers
        state = review_answers.read_pack_state(jp)
        expected = state["_expected_versions"]
        if expected != {"source_revision": initial["source_revision"],
                        "review_revision": initial["review_revision"]}:
            raise storage.Conflict("recording changed while repairing")
        seq_now = max((r["seq"] for r in state.get("_answer_rows") or []), default=0)
        if confirmed is not None and (expected != plan.get("revisions") or seq_now != plan.get("answer_seq")):
            raise PlanChanged(PLAN_CHANGED)      # T270-3: запись изменилась между планом под замком и её чтением
        context = recordings.operation_context(store, actor)

        def prepare(spared):
            """Подготовить ревизию ремонта (в черновике, без записи), не трогая места spared."""
            res = {"fixed": [], "reopened": [], "cards": [], "left": []}
            taken = {}          # снятые ответы: {id: (внесённый ответ, решение в силе)} — для решения reverted
            fix = {aid: ids for aid, ids in plan["fix"].items() if aid not in spared}
            cards = [aid for aid in plan["cards"] if aid not in spared]
            with recordings.operation_scope(store, actor), recordings.answer_draft(jp, initial, state, context) as draft:
                for aid in plan["reopen"]:
                    if aid in spared:
                        continue
                    snapshot = draft["state"]["undo_snapshots"][aid]
                    if not T.undo_answer(jp, md, aid, snapshot).get("reverted") and \
                            not _undo_marks(jp, aid, snapshot):
                        fix.pop(aid)
                        cards = [x for x in cards if x != aid]
                        res["left"].append({"id": aid, "why": LEFT_NO_SNAPSHOT})
                        continue
                    # ответ человека не стирается: он больше не внесён и уходит в историю новой редакции карточки.
                    # Отметку внесения и копию внесённого ответа (если поверх ждёт другой) снимает upsert_cards с
                    # reverted — так в истории остаются оба ответа (T270-2)
                    pack = draft["state"]
                    if isinstance(pack.get("outcome_details"), dict):
                        pack["outcome_details"].pop(aid, None)
                    taken[aid] = (P.in_force_answer(pack, aid), (pack.get("in_force") or {}).get(aid))
                    res["reopened"].append(aid)
                if fix:
                    data = T.load(jp)
                    for place in data.get("review") or []:
                        if place.get("id") in fix:
                            place["word_ids"] = list(fix[place["id"]])
                            place[REPAIRED] = True
                    T.save(data, jp)
                    res["fixed"] = list(fix)
                if cards:
                    items = {it.get("id"): it for it in (P.manifest(jp) or {}).get("items") or []}
                    questions = [{**{k: items[aid][k] for k in _CARD_FIELDS if items[aid].get(k) is not None},
                                  "id": aid} for aid in cards if aid in items]
                    rep = P.upsert_cards(jp, questions, why=CARD_WHY, actor=actor, reverted=res["reopened"])
                    res["cards"] = [row["id"] for row in rep.get("replaced") or []]
                    if rep.get("skipped"):
                        res["cards_skipped"] = rep["skipped"]
                # T270b-2: снятый ответ, чья карточка не получила новой редакции, — без истории он пропал бы со
                # страницы (и копия внесённого под ждущим ответом тоже): такое место ремонт не трогает
                lost = {aid for aid in res["reopened"] if aid in cards and aid not in res["cards"]}
                if lost:
                    return None, lost
                # решение reverted (план Р, раздел 4): ответ не правится, только снят. Пишется после новой редакции
                # карточки — её история берёт внесённый ответ из решения в силе (T270-2)
                pack = draft["state"]
                for aid in res["reopened"]:
                    answer, in_force = taken[aid]
                    if in_force:
                        pack.setdefault("in_force", {})[aid] = in_force     # ссылка supersedes на снятое решение
                    P.new_decision(pack, aid, "reverted", answer=answer, context=context)
                P.derive(pack)
                res["decisions"] = draft["state"].get("_new_decisions") or None
                # пакет не менялся (нет снятых ответов и новых карточек; у записи может не быть пакета вовсе) — его
                # поля в данных записи уже прежние: слияние с состоянием пакета не нужно
                res["candidate"] = (recordings.merge_answer_draft(draft["data"], draft["state"])
                                    if draft["state"] != state else draft["data"])
            return res, set()

        spared = set()
        while True:          # каждый проход щадит больше мест: не дольше, чем мест в плане
            res, lost = prepare(spared)
            if res is not None:
                break
            spared |= lost
        for aid in sorted(spared):
            out["left"].append({"id": aid, "why": LEFT_CARD_NOT_REBUILT})
        out["left"].extend(res["left"])
        out.update(fixed=res["fixed"], reopened=res["reopened"], cards=res["cards"])
        if res.get("cards_skipped"):
            out["cards_skipped"] = res["cards_skipped"]
        candidate = res["candidate"]
        if not res["fixed"]:
            return out

        def verify(transaction_store):
            head = recordings.recording_head(transaction_store, recording_id)
            if head is None or dict(head) != expected:
                raise storage.Conflict("recording changed while repairing")
        result = recordings.commit_recording_data(store, recording_id, candidate, expected, context=context,
                                                  precommit=verify, decisions=res.get("decisions"))
        out.update(committed=not result.get("unchanged"), source_revision=result["source_revision"],
                   review_revision=result["review_revision"])
        try:
            if not result.get("unchanged"):
                completed = recordings.materialize_recording(store, recording_id)
                documents.require_written(store, recording_id, result["document_revision"], completed)
                out["written"] = True
            out["conspects"] = recordings.refresh_conspects(store, recording_id, jp)
        except Exception as ex:      # ремонт в базе уже есть: сказать, что файлы не обновлены, а не потерять отчёт
            out["documents_error"] = f"{type(ex).__name__}: {ex}"
    return out


def _totals(plans):
    return {"recordings": sum(1 for p in plans if p["fix"]), "fix": sum(len(p["fix"]) for p in plans),
            "reopen": sum(len(p["reopen"]) for p in plans), "cards": sum(len(p["cards"]) for p in plans),
            "done": sum(len(p["done"]) for p in plans), "left": sum(len(p["left"]) for p in plans)}


def confirmation_lines(totals, backup_dir):
    """Что увидит человек в окне подтверждения: словами программы, без слов стенограмм."""
    return [f"Записей из переноса старых файлов с ошибочными местами: {totals['recordings']}.",
            f"Местам вернуть слова, которые стоят в стенограмме в их время: {totals['fix']}.",
            "Из них снять ответ человека, внесённый на чужие слова или не на все слова места, и открыть место: "
            f"{totals['reopen']} "
            "(ответ не стирается — он останется в истории карточки, ответить нужно заново).",
            f"Карточек с новой редакцией по верным словам: {totals['cards']}.",
            f"Мест, которые ремонт не трогает (их решает человек): {totals['left']}.",
            f"Перед ремонтом — резерв базы в папке {backup_dir}.",
            "Записи ремонтируются по одной, каждая — целиком или никак. Если ремонт прервётся, исправленные записи "
            "останутся исправленными, остальные — нетронутыми; повторный запуск доделает остальное.",
            "Правка записывается как действие агента; ответы человека за него не вносятся."]


def repair_store(recording_ids=None, *, apply=False, approve=None, actor="model"):
    """План ремонта по базе папки данных или — при apply — ремонт.

    apply: approve(lines, args) — подтверждение человека (confirm.require: 'dialog' или 'terminal'; бросает
    confirm.NotConfirmed). Ответ 'off' (подтверждение выключено) ремонт не разрешает — NotConfirmed(OFF_REFUSED)
    (T270-5). args — отпечаток точного плана: по нему одобряется ремонт в терминале, и тот же план сверяется перед
    резервом и под замком каждой записи — другой план (в том числе та же запись в другой ревизии) ничего не пишет
    (T270-3). Затем резерв базы в db-backups (не удался — ничего не пишется), затем по записи одной ревизией. Сбой на
    записи останавливает ремонт: записи до неё отремонтированы целиком, она и следующие не тронуты — report["stopped"],
    повторный запуск доделает (T270-4: транзакция — на запись, не на всю базу)."""
    import confirm
    import recordings
    from datetime import datetime, timezone
    store = recordings.open_store(readonly=not apply)
    try:
        recording_ids, not_found = resolve_recordings(store, recording_ids)
        plans = [p for p in (repair_plan(store, rid) for rid in recording_ids) if p is not None]
        plans = [p for p in plans if p["fix"] or p["left"] or p["done"]]
        totals = _totals(plans)
        report = {"apply": bool(apply), "totals": totals, "plans": plans, "not_found": not_found}
        if not apply or not totals["fix"] or not_found:
            return report
        folder = recordings.review_events_backup_dir(store)
        todo = [p for p in plans if p["fix"]]
        args = {"plans": [plan_fingerprint(p) for p in todo]}
        if approve(confirmation_lines(totals, folder), args) not in ("dialog", "terminal"):
            raise confirm.NotConfirmed(OFF_REFUSED)
        # T270-3: пока человек отвечал, запись могли изменить — до резерва и записей план должен быть тем же
        if [plan_fingerprint(repair_plan(store, p["recording_id"])) for p in todo] != args["plans"]:
            raise PlanChanged(PLAN_CHANGED)
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = folder / f"state-before-legacy-anchor-repair-{stamp}.sqlite3"
        n = 1
        while target.exists():          # повторный запуск в ту же секунду: прежний резерв не затирается
            n += 1
            target = folder / f"state-before-legacy-anchor-repair-{stamp}-{n}.sqlite3"
        store.backup(target, allow_damaged_copies=True)
        report["backup"] = str(target)
        report["results"] = []
        for n, (p, confirmed) in enumerate(zip(todo, args["plans"])):
            try:
                result = _repair_recording(store, p["recording_id"], actor, confirmed)
            except Exception as ex:      # запись не тронута (одна транзакция); остальные — не начаты
                report["stopped"] = {"recording_id": p["recording_id"], "error": f"{type(ex).__name__}: {ex}",
                                     "not_started": [q["recording_id"] for q in todo[n + 1:]]}
                break
            report["results"].append(result)
            if result.get("documents_error"):
                report["stopped"] = {"recording_id": p["recording_id"], "documents_error": result["documents_error"],
                                     "not_started": [q["recording_id"] for q in todo[n + 1:]]}
                break
        return report
    finally:
        store.close()


def stopped_text(report):
    """Строка человеку об остановленном ремонте (T270-4); None — ремонт не останавливался."""
    stop = report.get("stopped")
    if not stop:
        return None
    done = sum(1 for r in report.get("results") or [] if r.get("committed"))
    total = done + (0 if stop.get("documents_error") else 1) + len(stop.get("not_started") or [])
    head = f"Ремонт остановлен на записи {stop['recording_id']}"
    if stop.get("documents_error"):
        head += (f": ремонт этой записи внесён в базу, но её файлы (стенограмма, конспекты) не обновлены — "
                 f"{stop['documents_error']}. Обновить их можно sync_recording_documents или на экране программы")
    else:
        head += f": {stop['error']}. Эта запись не изменена"
    return (f"{head}. Отремонтировано записей: {done} из {total}; каждая запись пишется одной ревизией — целиком "
            f"или никак. Повторный запуск ремонта доделает остальное. Резерв базы до ремонта: {report.get('backup')}")
