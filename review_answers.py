"""Сопоставление, хранение и учёт ответов на карточки."""
import copy
import hashlib
import json
import re
import time
from contextlib import contextmanager
from pathlib import Path

import storage
from voice_io import recognize_files


MAX_INTERACTION_EVENTS = 2000


HEARD_TOLERANCE = 0.2   # с: допуск покрытия отрезка места прослушанными кусками (раздел 10)


# Исход каждого сохранённого ответа после «Применить» — он же состояние, которое видит человек на странице.
# Один словарь для отчёта применения, журнала и страницы карточек.
OUTCOME_REASONS = {
    "saved": "ответ сохранён, ещё не применён",
    "revert_pending": ("отмена подготовлена: нажмите «Применить сохранённые ответы»; до этого прежний ответ "
                       "на месте. Передумали — «Не отменять»"),
    "applied": "ответ применён к стенограмме",
    # КН-8: кнопки прослушивания может не быть на виду — путь «вписать услышанное» назван тоже
    "applied_open": ("ответ применён, но место осталось открытым: прослушайте отрезок и отметьте, что услышали, "
                     "на обновлённой карточке — или впишите услышанное"),
    "reverted": "ответ отменён, место снова открыто",
    # К-В3: со снимком прежнего «Применить» заменяет его (страница говорит это сама); после «Применить» этот исход
    # остаётся только у ответа без снимка (В-1) — шаг в уточнении
    "pending_new": "новый ответ сохранён, но не внесён: прежний ответ остаётся в стенограмме",
    "kept_previous": "применённый ответ оставлен: пропуск и отрицание его не меняют",
    "skipped": "пропущено, стенограмма не менялась",
    "negative": "отрицание: правка не применена, место осталось открытым",
    "left_for_human": "оставлено вам: место не подтверждено — выберите ответ",
    # КН-6: у ответов, помеченных переносом (Р-4), вид любой — не только «Оставить человеку»
    "already_decided": "место было решено раньше; этот ответ не вносился",
    "apply_conflict": ("не применён: слова этого места изменились после того, как собрали карточку, "
                       "или их уже исправила другая правка"),
    "blocked_preflight": "не применён: ответ затрагивает те же слова, что и ответ другой карточки",
    # общий текст отказа по привязке перенесённого места — ANCHOR_CONFLICT_WHY ниже (S24, T265b-2)
    "undo_conflict": "отмена не выполнена: место изменилось после ответа или этот ответ нельзя отменить",
    "source_conflict": ("не применён: стенограмма изменилась после того, как собрали карточки, "
                        "или карточки от другой записи"),
    "not_found": "не применён: место карточки не найдено в стенограмме",
    "not_applied": "не применён: автоматическое изменение не получилось",
    "pause_refused": ("не применён: паузу так не закрыть — нажмите кнопку прослушивания паузы "
                      "или впишите услышанное"),
    "hint": "не применён: короткий ответ не понят как слова, место осталось открытым — подсказка ниже",
    # К-23: ответы ноутбука и облака на место расходились, применён более поздний — его проверяет человек
    "applied_check": ("ответ применён к стенограмме, но раньше на это место был другой ответ — проверьте: "
                      "если ответ верен, нажмите «Ответ верен — оставить», иначе — «Изменить ответ»"),
    # К-3/К-4: кнопка прослушивания противоречит словам стенограммы в интервале
    "listen_mismatch": ("не применён: выбранный ответ прослушивания не совпадает со словами стенограммы "
                        "в этом отрезке — исправьте слова или выберите другой ответ"),
    # раздел 10: кнопка «Я прослушал…» — только после того, как весь отрезок места хотя бы раз проигран
    "not_heard": ("не применён: место не прослушано целиком — проиграйте отрезок места до конца (можно частями, "
                  "перемотка не в счёт) и выберите кнопку прослушивания снова"),
    # блок Р: пропуски «Применить» по исходу места (SV-3: выводятся из строк ответов, не хранятся)
    "diverged": "не применена: ответы расходятся — выберите ответ на странице карточек на ноутбуке",
    "waiting_confirmation": "не применена: ждёт подтверждения человеком — ответ без автора",
    "place_changed": "не применена: пришёл новый ответ после просмотра — проверьте выбор",
}


# S24, T265b-2: у отказа по ошибочной привязке места из переноса (уточнение legacy_anchors.ANCHOR_MISMATCH/
# ANCHOR_REBUILD начинается с ANCHOR_DETAIL_PREFIX) первая строка — не «слова изменились»: слов никто не менял
ANCHOR_DETAIL_PREFIX = "это место перенесено из старых файлов с ошибкой"


ANCHOR_CONFLICT_WHY = "не применён: карточка этого места указывает не на те слова"


# Э292-1: у отказа по карточке, которую не сверить с нынешними словами (её версии стенограммы нет в базе или снимок
# повреждён; уточнение начинается с SOURCE_UNAVAILABLE ниже), первая строка — не «слова изменились»: их не сверяли
SOURCE_CONFLICT_WHY = "не применён: карточку не удалось сверить с нынешними словами места"


# T295-4: у отказа по ответу, задевающему слова вне карточки (уточнение FREE_OUTSIDE ниже), первая строка — не
# «слова изменились»: слова на месте, ответ шире карточки
FREE_OUTSIDE_WHY = "не применён: ответ меняет слова за пределами места карточки"


# коды этих причин рядом с уточнениями (remember_outcome_details): облако уточнений не получает, а код — получает
SOURCE_UNAVAILABLE_CAUSE = "source_unavailable"


ANCHOR_CAUSE = "anchor"


FREE_OUTSIDE_CAUSE = "free_outside"


CAUSE_WHY = {ANCHOR_CAUSE: ANCHOR_CONFLICT_WHY, SOURCE_UNAVAILABLE_CAUSE: SOURCE_CONFLICT_WHY,
             FREE_OUTSIDE_CAUSE: FREE_OUTSIDE_WHY}


def detail_cause(details, stale=False):
    """Код причины отказа apply_conflict по тексту уточнений (нынешнему или прежнему) — или None: причина
    «слова изменились» (WORDS_CHANGED) и отказ без уточнения — общая строка OUTCOME_REASONS["apply_conflict"].
    O295-1: прежние тексты до PR №216 тоже узнаются; двусмысленный OLD_AMBIGUOUS_DETAIL («изменились или
    недоступна») — «не сверить», только если карточку и сейчас не сверить (stale), иначе общая строка."""
    texts = [str(x) for x in details or ()]
    if any(x.startswith(ANCHOR_DETAIL_PREFIX) for x in texts):
        return ANCHOR_CAUSE
    if any(x.startswith((SOURCE_UNAVAILABLE, PREV_SOURCE_UNAVAILABLE, OLD_SOURCE_DETAIL)) for x in texts):
        return SOURCE_UNAVAILABLE_CAUSE
    if stale and any(x.startswith(OLD_AMBIGUOUS_DETAIL) for x in texts):
        return SOURCE_UNAVAILABLE_CAUSE
    if any(x.startswith((FREE_OUTSIDE, OLD_FREE_OUTSIDE)) for x in texts):
        return FREE_OUTSIDE_CAUSE
    return None


def outcome_why(outcome, details, cause=None):
    """Первая строка исхода: OUTCOME_REASONS; у отказа apply_conflict с особой причиной (по уточнениям или коду
    cause) — CAUSE_WHY: привязка перенесённого места, карточка, которую не сверить, ответ за словами карточки."""
    if outcome == "apply_conflict":
        return CAUSE_WHY.get(detail_cause(details) or cause, OUTCOME_REASONS[outcome])
    return OUTCOME_REASONS[outcome]


# Уточнение к применённому ответу, у которого нет снимка для отмены (например, изменение слишком большое).
# В-1: страница у такого ответа кнопок не показывает — только эту строку с шагом; {n} — номер карточки.
UNDO_UNAVAILABLE = ("Этот ответ со страницы не отменить и не заменить: изменение было слишком большим. "
                    "Если он неверен — скажите Claude: «исправь место карточки {n}»")


# то же у ответа, перенесённого из старых данных (снимки не переносятся, Р-1; origin ставит перенос)
UNDO_LEGACY = ("Ответ внесён до переноса в новую версию программы; со страницы его не заменить. "
               "Если он неверен — скажите Claude: «исправь место карточки {n}»")


LEGACY_ORIGIN = "legacy_review_pack:"


# Ф234-2: оговорки об открытом месте в причинах и подсказках нового ответа — убираются целиком (заголовок карточки
# уже говорит «прежний ответ на месте»: без повторов)
_OPEN_PLACE_CLAUSES = (", место осталось открытым", "место осталось открытым; ")


def previous_kept_text(text):
    """К-В4: новый ответ не внесён, прежний на месте — причины исхода нового («…место осталось открытым», подсказки)
    говорят об открытом месте, а оно закрыто прежним ответом (найдено на приёмке). Оговорка убирается; иная форма
    той же оговорки (если появится) заменяется на «прежний ответ на месте»."""
    if not isinstance(text, str):
        return text
    for clause in _OPEN_PLACE_CLAUSES:
        text = text.replace(clause, "")
    return text.replace("место осталось открытым", "прежний ответ на месте")


# К-12: голос «повтори» и такой же текст из облака
REPEAT_NOT_STORED = "просьба повторить вопрос не сохраняется как ответ"


# ответ совпал со словами места (паузы) или подтвердил их, но вложенное «как есть» человека отказало
# (например, нужно прослушивание)
PAUSE_CONFIRM_REFUSAL = ("слова места совпали с ответом, но место не закрылось: {why}; "
                         "прослушайте паузу или место и подтвердите отдельно")


# годность кнопки прослушивания паузы — по словам её интервала, а не по ревизии всей стенограммы
LISTEN_STALE = ("слова в отрезке прослушивания изменились после того, как собрали карточки; "
                "скажите Claude: «дособери карточки»")


CONTRADICTION_STALE = ("слова места изменились после показа карточки противоречия; ответ не применён, "
                       "карточка обновлена — выберите заново")


# PR 17-Б: что пересборка пакета (build) делает с ответом в каждом состоянии. «Ждёт» — пересборка отказывает:
# она потеряла бы ответ, ещё не применённый к стенограмме. «Применён» и «закончен» не блокируют (применённые
# после пересборки не отменить со страницы — undo_lost в отчёте). «Неприменим» не блокирует и перечисляется в
# отчёте. applied_check и listen_mismatch — исходы К-а1 («применён — проверить человеку», «прослушанное не
# совпало со словами места»). Состояние вне таблицы считается ждущим.
REBUILD_GROUPS = {
    "waiting": frozenset({"saved", "revert_pending", "pending_new"}),
    "applied": frozenset({"applied", "applied_open", "kept_previous", "applied_check"}),
    "finished": frozenset({"reverted", "skipped", "already_decided", "left_for_human"}),
    "unapplicable": frozenset({"negative", "hint", "pause_refused", "blocked_preflight", "apply_conflict",
                               "source_conflict", "not_found", "not_applied", "undo_conflict", "listen_mismatch",
                               "not_heard", "diverged", "waiting_confirmation", "place_changed"}),
}


# КН-4, КН-15: ответ карточки не внести — карточку собрали по версии стенограммы, которой нет в базе (у
# перенесённых — версия 0) или снимок которой повреждён. Шаг зависит от того, открыто ли место сейчас; {n} — номер
# карточки. Э292-1: текст не называет причину недоступности и не говорит, что слова изменились, — их не сверить.
SOURCE_UNAVAILABLE = "программа не смогла сверить эту карточку с нынешними словами места — ответ здесь не внести"


# Э292-1: прежний текст того же уточнения — неверный («слова изменились», хотя их не сверяли). В уточнениях, записанных
# до этой версии, при показе его начало заменяется SOURCE_UNAVAILABLE (решение владельца 30.11.2026 «Заменить при
# показе»; исключение из К-22 только для этого текста), запись в базе не переписывается.
PREV_SOURCE_UNAVAILABLE = ("карточку собрала прежняя версия программы, слова места с тех пор изменились — "
                           "ответ здесь уже не внести")


FREE_OUTSIDE = "ваш ответ меняет слова за пределами места карточки — впишите только слова этого места"


# прежние тексты тех же уточнений: они остаются в уточнениях, записанных до этой версии (К-22). Под «Пропустить»
# (КН-5) убирается уточнение, которое начинается с любого из них: к сохранённому тексту дописан шаг (with_next_step).
# O295-1: тексты тех же причин в уточнениях, записанных до PR №216 (26.11.2026, 12818dc; core.py до него)
OLD_SOURCE_DETAIL = "недоступна исходная ревизия карточки"


OLD_AMBIGUOUS_DETAIL = "слова карточки изменились или недоступна исходная ревизия"


OLD_FREE_OUTSIDE = "свободный ответ затрагивает слова вне карточки"


OLD_SOURCE_TEXTS = (OLD_SOURCE_DETAIL, OLD_AMBIGUOUS_DETAIL, PREV_SOURCE_UNAVAILABLE, SOURCE_UNAVAILABLE)


def shown_detail(text):
    """Э292-1: уточнение для показа — прежний неверный текст отказа заменён нынешним, шаг после него сохранён."""
    text = str(text)
    if text.startswith(PREV_SOURCE_UNAVAILABLE):
        return SOURCE_UNAVAILABLE + text[len(PREV_SOURCE_UNAVAILABLE):]
    return text


# Исходы, после которых в журнал не пишется попытка применения: успех пишется своим событием,
# «пропущено» и «сохранено» ничего не пробовали менять.
_QUIET_OUTCOMES = {"applied", "reverted", "replaced", "skipped", "saved"}


def pack_dir(json_path):
    jp = Path(json_path)
    stem = jp.name[:-len(".transcript.json")] if jp.name.endswith(".transcript.json") else jp.stem
    return jp.with_name(f"{stem}.review")


def _now():
    """Время ответа в UTC — как пишет облачная страница (иначе «более поздний» сравнивался бы по разным поясам)."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


@contextmanager
def _answers_lock(json_path):
    """Сериализует read-modify-write ответов между страницей и отдельными MCP-процессами."""
    import jobslots
    lock_path = pack_dir(json_path) / "answers.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as f:
        while not jobslots.try_lock(f):
            time.sleep(0.05)
        yield


# ---------- сборка пакета ----------
# Ответ на редакцию карточки, которая уже заменена (upsert_cards): страница показывает новую, текст остаётся в поле.
REV_STALE = "вопрос обновлён"


REV_UNKNOWN = "нет такой редакции вопроса"


def card_rev(item):
    """Номер редакции карточки; у карточек до PR 13а его нет — первая редакция."""
    return (item or {}).get("rev", 1)


def rev_refusal(rev, item):
    """Почему ответ (событие, голос, предпросмотр) с номером редакции rev не относится к карточке item.
    Без номера (старая страница, облако до обновления, import_answers) — только к неизменённой карточке."""
    current = card_rev(item)
    if rev is None:
        return None if current == 1 else REV_STALE
    if isinstance(rev, bool) or not isinstance(rev, int):
        return REV_UNKNOWN
    if rev < current:
        return REV_STALE
    return REV_UNKNOWN if rev > current else None


def card_source_revision(item, man):
    """Ревизия стенограммы, по которой собрана карточка: своя, если карточка собрана позже пакета (upsert_cards),
    иначе — ревизия пакета (и у карточек до PR 13а). Своя ревизия не новее пакетной — ошибка данных или та же
    ревизия: проверяется по ревизии пакета, как раньше."""
    own, base = (item or {}).get("source_revision"), (man or {}).get("source_revision")
    if all(isinstance(x, int) and not isinstance(x, bool) for x in (own, base)) and own > base:
        return own
    return base


def answer_is_current(answer, item):
    """Сохранённый ответ относится к текущей редакции карточки (ответ без rev — к первой)."""
    return bool(answer) and answer.get("rev", 1) == card_rev(item)


def _place_words(data, it):
    """Слова места: у противоречия — те, о которых предложение (их видел человек), иначе word_ids."""
    ids = (it.get("contradiction") or {}).get("words") or it.get("word_ids") or []
    by_id = {w.get("word_id"): w for seg in data.get("segments") or [] for w in seg.get("words") or []}
    return [by_id[wid] for wid in ids if wid in by_id]


def _seen_fp(data, it):
    """Отпечаток слов, которые человек видел на карточке противоречия: ID и текст слов противоречия
    (_place_words). Строится при сборке и сверяется в decisions одной функцией. Время слов не входит: вопрос
    и варианты от него не зависят, и смена одного времени не делает выбор устаревшим."""
    content = [[w.get("word_id"), w.get("w")] for w in _place_words(data, it)]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def transcript_revisions(json_path):
    """Номера версий стенограммы записи в базе."""
    import recordings
    store, binding = recordings.open_for_document(json_path, readonly=True)
    try:
        return set(store.list_revisions(binding["recording_id"], "transcript"))
    finally:
        store.close()


def source_unavailable_ids(man, revisions):
    """Карточки, версии стенограммы которых (card_source_revision) нет среди revisions. «Применить» ещё и
    повреждённый снимок версии считает недоступным — такой случай здесь не виден, отказ скажет «Применить»."""
    return {it.get("id") for it in (man or {}).get("items") or []
            if card_source_revision(it, man) not in revisions}


def manifest(json_path):
    import recordings
    state = read_pack_state(json_path)
    return state.get("manifest")


def _read_answers(json_path, default):
    import recordings
    state = read_pack_state(json_path)
    if state.get("version") is None:
        return {**default, "_expected_versions": state["_expected_versions"]}
    return state


def _write_answers(json_path, state):
    import recordings
    return recordings.write_review_pack_state(json_path, state)


# ---------- прослушанные отрезки записи (раздел 10) ----------
# heard = {audio_sha256 записи или "": [[s, e], …]} — слитые отрезки исходной записи (секунды), проигранные
# человеком хотя бы раз. Хранится в состоянии пакета, переживает пересборку и замену карточек; другой звук
# (другой audio_sha256) не засчитывается.
# Поля карточки, по которым «тот же вопрос» (review_pack._same_question) и отпечаток места в строке ответа.
CARD_FP_FIELDS = ("question", "options", "recommended", "answer_mode", "word_ids", "listen_fp", "t1", "t2",
                  "speaker", "text", "overlap_card")


def card_fp(item, skip=()):
    return json.dumps({k: item.get(k) for k in CARD_FP_FIELDS if k not in skip}, ensure_ascii=False, sort_keys=True)


def read_pack_state(json_path):
    """Состояние review-пакета записи: итог снимка, строки ответов и решений (план Р) и выведенные из них поля
    прежнего вида (derive). Идёт «Применить» этой записи — его черновик. Базы нет или запись не в ней —
    StorageError/Conflict (open_for_document): файлового режима больше нет (У-2б)."""
    import recordings
    draft = recordings.answer_draft_for(json_path)
    if draft is not None:
        return copy.deepcopy(draft["state"])
    store, binding = recordings.open_for_document(json_path)
    try:
        return pack_state(store, binding["recording_id"])
    finally:
        store.close()


def pack_state(store, recording_id, *, seen=None):
    """Состояние пакета записи из открытой базы (см. read_pack_state). seen {rN: метка} — метки мест, которые видел
    вход «Применить»: место, чья метка с тех пор изменилась, в черновик не входит (state["_skip"], OR-1)."""
    import recordings
    state = recordings.pack_rows(store, recording_id)
    rows = {r["answer_id"]: r for r in state["_answer_rows"]}
    items = (state.get("manifest") or {}).get("items") or []
    for item in items:
        for row in item.get("history") or []:      # история карточек хранит answer_id (план Р, раздел 4)
            if row.get("answer_id") in rows:
                row["answer"] = row_answer(rows[row["answer_id"]])
    if seen:
        labels = {it.get("id"): place_seq(state["_answer_rows"], it) for it in items}
        state["_skip"] = sorted(aid for aid, label in seen.items() if aid in labels and label != labels[aid])
    return derive(state)


def _audio_key(man):
    return (man or {}).get("audio_sha256") or ""


def _merge_spans(spans, tol=0.0):
    out = []
    for s, e in sorted((float(s), float(e)) for s, e in spans if float(e) >= float(s)):
        if out and s <= out[-1][1] + tol:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def _legacy_heard(store, man):
    """10.6: до раздела 10 прослушивание отмечалось событием audio_ended текущего пакета — оно засчитывает место
    карточки (её отрезок лежит внутри клипа)."""
    items = {it.get("id"): it for it in (man or {}).get("items") or []}
    spans = []
    for e in store.get("interaction_events") or []:
        it = items.get(e.get("id"))
        if it and "t1" in it and e.get("type") == "audio_ended" and e.get("version") == man.get("version") \
                and e.get("rev", 1) == card_rev(it):
            spans.append([it["t1"], it["t2"]])
    return spans


def _heard_store(store, man):
    """heard состояния; при первом обращении — из прежних audio_ended (10.6), один раз."""
    if not isinstance(store.get("heard"), dict):
        store["heard"] = {_audio_key(man): _merge_spans(_legacy_heard(store, man))}
    return store["heard"]


def _note_heard(store, man, it):
    heard = _heard_store(store, man)
    key = _audio_key(man)
    heard[key] = [[round(s, 2), round(e, 2)] for s, e in
                  _merge_spans((heard.get(key) or []) + [[it["t1"], it["t2"]]])]


def place_heard(store, man, it):
    """Весь отрезок места карточки [t1, t2] покрыт прослушанными отрезками той же записи (допуск HEARD_TOLERANCE).
    Без heard в состоянии (пакет до раздела 10, событий после обновления не было) — по audio_ended (10.6)."""
    heard = store.get("heard")
    spans = (heard.get(_audio_key(man)) or []) if isinstance(heard, dict) else _legacy_heard(store, man)
    t1, t2 = float(it["t1"]), float(it["t2"])
    return any(s <= t1 + HEARD_TOLERANCE and e >= t2 - HEARD_TOLERANCE
               for s, e in _merge_spans(spans, HEARD_TOLERANCE))


# ---------- сопоставление голосового/текстового ответа с вариантами ----------
_ORD = [("перв", 0), ("один", 0), ("перый", 0), ("втор", 1), ("два", 1), ("трет", 2), ("три", 2),
        ("четв", 3), ("четыр", 3)]


def _norm(s):
    return re.sub(r"[^\wё ]+", " ", (s or "").lower().replace("ё", "е")).split()


def match(text, item):
    """-> {"kind": option|recommended|human|skip|repeat|free, "option": n?}"""
    w = _norm(text)
    j = " ".join(w)
    if not w:
        return {"kind": "skip", "why": "пустой ответ"}
    import freeform
    if freeform.negative_answer(text):     # закрытый список отрицаний: ничего не подтверждает
        return {"kind": "free"}
    if re.search(r"повтор|еще раз|не расслыша|не понял", j):
        return {"kind": "repeat"}
    if re.search(r"человек|оставь|оставить|не знаю|не уверен", j):
        return {"kind": "human"}
    if re.search(r"пропус|дальше|следующ", j) and len(w) <= 3:
        return {"kind": "skip"}
    opts = item.get("options") or []
    if len(w) <= 4:
        # номер варианта выбирает вариант и рядом со словом подтверждения или оценки: «верно, второй», «да 2»
        for x in w:
            if x.isdigit() and 1 <= int(x) <= len(opts):
                return {"kind": "option", "option": int(x) - 1}
        for x in w:
            for stem, n in _ORD:
                if x.startswith(stem) and n < len(opts):
                    return {"kind": "option", "option": n}
    if freeform.classify(text, [])["kind"] in freeform.SHORT_KINDS:
        # голос = текст (В8): «да», «верно», «согласен» без номера разбирает таблица слов, рекомендацию они не выбирают
        return {"kind": "free"}
    # совпадение по словам варианта (имена, слова текста): берём вариант с наибольшим числом
    # отличительных слов — тех, что есть только в нём
    sets = [set(_norm(o["label"])) for o in opts]
    best, hits = None, 0
    for n, s in enumerate(sets):
        own = s - set().union(*(x for k, x in enumerate(sets) if k != n)) if len(sets) > 1 else s
        h = sum(1 for x in w if any(x[:5] == y[:5] for y in own if len(y) > 2))
        if h > hits:
            best, hits = n, h
        elif h == hits and h:
            best = None
    if best is not None and hits and len(w) <= 6:
        return {"kind": "option", "option": best}
    return {"kind": "free"}


# ---------- ответы ----------
def _same(a, b):
    return (a.get("kind"), a.get("option"), (a.get("text") or "").strip() if a.get("kind") == "free" else None) == \
           (b.get("kind"), b.get("option"), (b.get("text") or "").strip() if b.get("kind") == "free" else None)


def add_answers(json_path, answers, source, *, trusted_actor="unknown", submission_id=None, user_id=None):
    """Одна отправка ответов (план Р, 2.3): строки review_answers одной транзакцией. submission_id — ключ отправки,
    который создаёт отправитель до первой попытки (страница — submit_id, MCP — submission_id): повтор с ним —
    прежний результат. Без ключа у импорта он выводится из записи и списка ответов, иначе — новый. user_id —
    участник-автор ответа человека (страница, голосовой разбор; Р4), без него — пользователь установки."""
    import recordings
    if trusted_actor not in ("human", "unknown"):
        raise ValueError("invalid answer actor")
    with recordings.operation_for_document(json_path, trusted_actor, user_id):
        with _answers_lock(json_path):
            return _add_answers(json_path, answers, source, trusted_actor, submission_id)


def _answer_time(answer):
    """Время ответа для «Не отменять»: у ответа, возвращённого по «Не отменять», — время запроса."""
    return max(answer.get("ts", ""), (answer.get("keep_request") or {}).get("ts", ""))


def _newer(old, ans):
    """Сохранённый ответ old новее пришедшего ans."""
    return bool(old) and _answer_time(old) > ans["ts"]


def submission_key(recording_id, answers):
    """Ключ отправки без ключа отправителя (MCP import_answers): uuid5 из записи и SHA-256 нормализованного
    списка — повтор того же списка — повтор, другой список — новая отправка."""
    import uuid
    raw = json.dumps(answers, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(uuid.uuid5(uuid.UUID(recording_id), "answers:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()))


def _add_answers(json_path, answers, source, trusted_actor="unknown", submission_id=None):
    """Сохраняет ответы на карточки строками review_answers. answers: [{id, version, rev, place_uid, kind|option|
    text|audio, ts?, played?, page_id?, cloud_answer_uid?, seen_place_seq?}]. Голосовые ответы без текста
    распознаются GigaAM (отдельный процесс) и сопоставляются с вариантами — до транзакции; хэш повтора — по
    исходному запросу (SV-2), проверки по текущему снимку и ссылки — внутри транзакции."""
    import recordings
    import uuid
    if not isinstance(answers, list):
        raise ValueError("answers must be a list")
    request = copy.deepcopy(answers)
    context = recordings.context_for_document(json_path)
    man = manifest(json_path)
    if not man:
        raise RuntimeError("пакет разбора не собран: сначала build_review_pack")
    items = {it["id"]: it for it in man["items"]}
    if any(isinstance(a, dict) and a.get("id") in items and (not a.get("place_uid") or not items[a["id"]].get(
            "place_uid")) for a in answers):
        raise ValueError(PACK_BEFORE_R)        # SV-1: код места идёт от показа; сервер его не достраивает
    answers = copy.deepcopy(answers)
    need_asr = [a for a in answers if a.get("audio") and not a.get("text")]
    if need_asr:
        heard = recognize_files([a["audio"] for a in need_asr])
        for a in need_asr:
            a["text"] = heard.get(str(a["audio"]), "")
            a["heard"] = True
    store, binding = recordings.open_for_document(json_path)
    try:
        recording_id = binding["recording_id"]
        if submission_id is None:
            submission_id = (submission_key(recording_id, request) if source in ("cloud", "import")
                             else str(uuid.uuid4()))

        def build(tx):
            current = tx.current_in_transaction(recording_id)["review"]["payload"]
            pack = (current.get("undo") or {}).get("review_pack") or {}
            rows = tx.review_answer_rows(recording_id)
            decisions = {d["decision_id"]: d for d in tx.review_decision_rows(recording_id)}
            names = {u["user_id"]: u["display_name"] for u in tx.list_users()}
            shows = {a["show_seq"]: tx.review_event(recording_id, a["show_seq"]) for a in answers
                     if isinstance(a, dict) and type(a.get("show_seq")) is int and
                     1 <= a["show_seq"] <= SQLITE_MAX_INT}
            rows_out, rep = answer_rows(answers, pack.get("manifest") or {}, rows, decisions,
                                        pack.get("in_force") or {}, source, context, submission_id, names=names,
                                        shows=shows)
            return rows_out, {"report": rep}

        result = store.submit_review_answers(recording_id, request, submission_id, context, build=build)
    finally:
        store.close()
    rep = copy.deepcopy(result["report"])
    rep["submission_id"] = submission_id
    state = _read_answers(json_path, {"answers": {}})
    rep["answered"] = sum(1 for place in (state.get("places") or {}).values() if place["state"] != PLACE_NONE)
    rep["total"] = len(man["items"])
    return rep


SQLITE_MAX_INT = 2 ** 63 - 1       # номер показа больше — не номер строки: связи нет (NULL), ответ принимается


def show_link(a, it, shows, context):
    """show_seq ответа (Р5, TR-8): номер показа карточки, после которого дан ответ, — только если показ той же
    карточки, места (place_uid), версии пакета и редакции, той же вкладки и того же участника, что автор ответа.
    Иначе None: связь не пишется, ответ не отклоняется. У ответа не человека (MCP, облако, импорт) связи нет."""
    user = context["author_ref"].get("user_id") if context["actor_kind"] == "human" else None
    seq = a.get("show_seq")
    event = (shows or {}).get(seq) if type(seq) is int else None
    if not event or not user or not isinstance(a.get("session"), str):
        return None
    rev = a.get("rev") if a.get("rev") is not None else 1
    if (event.get("type") == "card_visible" and event.get("id") == it["id"] and
            event.get("place_uid") == it["place_uid"] and event.get("version") == a.get("version") and
            event.get("rev", 1) == rev and event.get("session") == a["session"] and event.get("user_id") == user):
        return seq
    return None


def answer_rows(answers, man, rows, decisions, in_force, source, context, operation_id, *, names=None, shows=None):
    """Строки одной отправки по текущему снимку (внутри транзакции): проверки кода места, редакции, метки выбора,
    ссылки supersedes и chooses, связь с показом (shows — события показа по номерам из запроса, Р5).
    -> (строки для записи, отчёт)."""
    items = {it["id"]: it for it in man.get("items") or []}
    cards = card_order(man)
    by_id = {r["answer_id"]: r for r in rows}
    rep = {"accepted": [], "rejected": [], "conflicts": [], "free": []}
    out = []
    author_key = ("user:" + context["author_ref"]["user_id"] if context["actor_kind"] == "human" and
                  context["author_ref"].get("user_id") else None)

    def base(a, it, rev, version):
        row = {"place_key": it["id"], "place_uid": it["place_uid"], "pack_version": version, "card_rev": rev,
               "card_fp": hashlib.sha256(card_fp(it).encode("utf-8")).hexdigest(), "source": source}
        show = show_link(a, it, shows, context)
        if show is not None:
            row["show_seq"] = show
        return row

    def reject(a, it, why, rev, version, payload=None, kind=None):
        rep["rejected"].append({"id": it["id"], "why": why, **({"version": a.get("version")} if version else {}),
                                **({"rev": a.get("rev")} if a.get("rev") is not None else {})})
        if type(rev) is int and rev >= 1 and isinstance(version, str) and version:
            out.append({**base(a, it, rev, version), "state": "rejected", "reject_reason": why,
                        "payload": payload or {"kind": kind or a.get("kind") or "answer", "ts": a.get("ts") or _now()}})

    for a in answers:
        aid = a.get("id") if isinstance(a, dict) else None
        it = items.get(aid)
        if not it:
            rep["rejected"].append({"id": aid, "why": "нет в пакете"})
            continue
        n = cards.get(aid, "?")
        if a.get("place_uid") != it.get("place_uid"):
            # место пересоздано после показа (SV-1): ответ не пишется и возвращается отправителю
            rep["rejected"].append({"id": aid, "why": PLACE_CHANGED.format(n=n)})
            continue
        rev = a.get("rev") if a.get("rev") is not None else 1
        if a.get("version") != man.get("version"):
            reject(a, it, "ответ на прежнюю версию вопросов", rev, a.get("version"))
            continue
        stale = rev_refusal(a.get("rev"), it)
        if stale:
            reject(a, it, stale, rev, a.get("version"))
            continue
        uid_rows = [r for r in rows if r["place_uid"] == it["place_uid"]]
        in_force_row = decisions.get(in_force.get(aid))
        current = place_answers(rows, it, in_force_row, version=man.get("version"), by_id=by_id)
        # метка выбора — только у ответа человека (страница ноутбука, раздел 3, А10): у импорта, MCP и облака её нет,
        # их ответ на спорную карточку — обычный ответ и расхождение не снимает
        seen = a.get("seen_place_seq") if context["actor_kind"] == "human" else None
        ans = {"version": a["version"], "ts": a.get("ts") or _now(), "actor_kind": context["actor_kind"],
               "author_ref": context["author_ref"], "initiated_by": context["initiated_by"]}
        if it.get("diagnostic_id"):
            ans["diagnostic_id"] = it["diagnostic_id"]
        if isinstance(a.get("text"), str):          # пометки сомнения ⟦…⟧ из скопированной стенограммы
            a["text"] = a["text"].replace("⟦", "").replace("⟧", "")
        for k in ("text", "heard", "by", "page_id", "cloud_answer_uid"):
            if a.get(k) is not None:
                ans[k] = a[k]
        if a.get("played") is True:
            ans["played"] = True       # страница проиграла весь отрезок места (10.5): отметка — в строке (OR-5)
        uid = a.get("cloud_answer_uid")
        if uid and any((r.get("payload") or {}).get("cloud_answer_uid") == uid for r in uid_rows):
            rep["accepted"].append({"id": aid, "stored": False, "note": "уже загружен"})
            continue
        note = a.get("human_note")
        note = note.strip()[:2000] if isinstance(note, str) and note.strip() and "seen_fp" in it else None
        applied_row = by_id.get(((in_force_row or {}).get("outcome") or {}).get("answer_id"))
        applied_answer = row_answer(applied_row) if applied_row else None
        applied_sig = _sig(applied_answer) if applied_answer else None
        effective = row_answer(current["effective"]) if current.get("effective") else None
        if a.get("kind") == "keep":
            # «Не отменять»: вернуться к применённому ответу места — строка keep, решение kept пишет «Применить»
            why = ("нет применённого ответа, к которому можно вернуться" if applied_row is None else
                   "есть более поздний ответ" if _newer(effective, ans) else None)
            if why:
                reject(a, it, why, rev, a["version"], payload={"kind": "keep", "ts": ans["ts"]})
                continue
            ans["kind"] = "keep"
        elif a.get("kind") == "overlap" or (a.get("kind") is None and a.get("option") is None
                                            and isinstance(a.get("overlap"), dict)):
            # «Наложение»: разметка страницы (или решение MCP/импорта без kind) — payload как есть;
            # окно, реплику и живость слов проверит apply_review при «Применить» (PR-2, последний рубеж)
            ov = _overlap_payload(a.get("overlap"))
            if ov is None:
                rep["rejected"].append({"id": aid, "why": "неверный формат решения «Наложение»"})
                continue
            ans.update(kind="overlap", overlap=ov)
            if a.get("listened") in ("words", "silence", "interjections"):
                # карточка наложения на месте сбоя прохода: разметка едет с подтверждением прослушивания
                ans["listened"] = a["listened"]
        elif a.get("kind") in ("human", "skip", "recommended", "free", "repeat", "revert"):
            ans["kind"] = a["kind"]
            if a["kind"] == "recommended":
                ans["option"] = it.get("recommended")
        elif a.get("option") is not None:
            ans.update(kind="option", option=int(a["option"]))
        elif a.get("heard"):                     # голос: «второй», «да», имя из варианта…
            ans.update(match(a.get("text"), it))
        else:                                     # набранный текст: вариант — только при точном совпадении
            t = " ".join(_norm(a.get("text")))
            hit = [k for k, o in enumerate(it.get("options") or []) if " ".join(_norm(o["label"])) == t and t]
            ans.update({"kind": "option", "option": hit[0]} if hit else {"kind": "free"})
        # вариант — номер в карточке; «рекомендованный» без рекомендации и карточка без вариантов — тоже отказ
        if ans["kind"] in ("option", "recommended") and not (
                type(ans.get("option")) is int and 0 <= ans["option"] < len(it.get("options") or [])):
            rep["rejected"].append({"id": aid, "why": "нет такого варианта"})
            continue
        if ans["kind"] == "repeat":
            # К-12: просьба повторить вопрос — не ответ: не сохраняется и с текстом (голос, облако)
            rep["accepted"].append({"id": aid, "kind": "repeat", "stored": False, "note": REPEAT_NOT_STORED})
            continue
        if ans["kind"] == "skip" and not ans.get("text"):
            rep["accepted"].append({"id": aid, "kind": "skip", "stored": False})
            continue
        if ans["kind"] == "skip" and over_applied(ans, applied_sig) == "kept_previous":
            rep["accepted"].append({"id": aid, "kind": "skip", "stored": False,
                                    "note": "пропуск не меняет применённый ответ — он остаётся"})
            continue
        # «пропуск» ответом не считается (SR-8) и потому не выбор: он снимает только прежний ответ своего автора
        choosing = seen is not None and ans["kind"] != "skip"
        if choosing and seen != current["place_seq"]:
            newest = max((r for r in uid_rows if r["seq"] > seen), key=lambda r: r["seq"], default=None)
            who = author_label(newest, names) if newest else "другого участника"
            rep["rejected"].append({"id": aid, "why": CHOICE_STALE.format(n=n, who=who)})
            continue
        row = {**base(a, it, rev, a["version"]), "payload": ans}
        if note:
            row["note"] = note
        key = author_key or ("page:" + ans["page_id"] if ans.get("page_id") else "op:" + operation_id)
        previous = [r for r in _place_rows(rows, it, man.get("version"), _in_force_keep_ids(in_force_row))
                    if r["state"] == "submitted" and not r.get("confirms_answer_id") and answer_author(r) == key]
        if previous:
            row["supersedes_answer_id"] = previous[-1]["answer_id"]
        # O373-2: ответ человека на месте с чужим ответом (расходятся или ждёт подтверждения) — выбор; совпавший с
        # единственным неподтверждённым ответом — его подтверждение (строка подтверждения, SV-4), а не второй голос
        waiting = [by_id[ident] for ident in current["unconfirmed"]] if choosing else []
        if (choosing and current["state"] == PLACE_WAITING and len(waiting) == 1
                and _cmp_sig(ans, applied_answer) == _cmp_sig(row_answer(waiting[0]), applied_answer)):
            row = {**base(a, it, rev, a["version"]), "confirms_answer_id": waiting[0]["answer_id"],
                   "payload": {"kind": "confirm", "ts": ans["ts"]}, **({"note": note} if note else {})}
            out.append(row)
            rep["accepted"].append({"id": aid, "kind": ans["kind"], "answer": _desc(ans, it), "confirmed": True})
            continue
        if choosing and current["state"] in (PLACE_DIVERGED, PLACE_WAITING) and current["answer_ids"]:
            row["chooses_answer_ids"] = list(current["answer_ids"])   # выбор: что видел выбравший (раздел 3)
        out.append(row)
        if current["state"] == PLACE_DIVERGED and not choosing:
            rep["conflicts"].append({"id": aid, "why": DIVERGED_WHY})
        if ans["kind"] == "keep":
            # «Не отменять»: страница показывает возвращённый применённый ответ (решение kept — при «Применить»)
            kept = row_answer(applied_row)
            rep["accepted"].append({"id": aid, "kind": kept.get("kind"), "answer": _desc(kept, it), "restored": True})
        else:
            rep["accepted"].append({"id": aid, "kind": ans["kind"], "answer": _desc(ans, it),
                                    **({"choice": True} if row.get("chooses_answer_ids") else {})})
        if ans["kind"] == "free":
            rep["free"].append({"id": aid, "text": ans.get("text")})
    return out, rep


def _overlap_payload(raw):
    """Нормализация решения «Наложение» ответа: {word_ids, speaker, drop_word_ids} или None, если форма не та.
    Смысл (окно зоны, одна реплика, живость слов) проверяет только apply_review — последний рубеж (PR-2);
    здесь — только тип, чтобы в строку ответа не лёг мусор."""
    if not isinstance(raw, dict):
        return None
    ids, drop, speaker = raw.get("word_ids"), raw.get("drop_word_ids"), raw.get("speaker")
    if ids is None:
        ids = []
    if drop is None:
        drop = []
    if not isinstance(ids, list) or not isinstance(drop, list) \
            or not all(isinstance(x, str) and x for x in ids + drop) \
            or not (speaker is None or isinstance(speaker, str)):
        return None
    return {"word_ids": list(ids), "speaker": speaker.strip() if isinstance(speaker, str) else speaker,
            "drop_word_ids": list(drop)}


def _overlap_desc(ov):
    if not ov or not ov.get("word_ids"):
        return "наложение: один говорящий"
    text = f"наложение: вставка — {ov.get('speaker') or 'говорящий не указан'} ({len(ov['word_ids'])} слов)"
    if ov.get("drop_word_ids"):
        text += f", дубль убрать ({len(ov['drop_word_ids'])})"
    return text


def _desc(a, it):
    k = a.get("kind")
    if k in ("option", "recommended") and a.get("option") is not None:
        return f"{a['option'] + 1}: {it['options'][a['option']]['label']}"
    if k == "overlap":
        text = _overlap_desc(a.get("overlap") or {})
        return text + (f", прослушано: {a['listened']}" if a.get("listened") else "")
    return {"human": "оставить человеку", "skip": "пропущено", "revert": "ответ отменён",
            "free": f"свой ответ: {a.get('text')}"}.get(k, k)


def _sig(a):
    if a.get("kind") == "overlap":
        # заголовок подписи прежнего вида [kind, option, text]; разметка с прослушиванием — четвёртым:
        # без неё две разные разметки одного говорящего выглядели бы одним применённым ответом
        return ["overlap", None, _desc(a, {}),
                {"overlap": a.get("overlap") or {}, "listened": a.get("listened")}]
    return [a.get("kind"), a.get("option"), (a.get("text") or "").strip() if a.get("kind") == "free" else None]


def answer_touches_words(answer, item):
    """Ложится ли ответ на слова места. Нет: «Оставить человеку», пропуск, «повторить», отмена внесённого и вариант,
    решение которого — только status human (S24: такие ответы защита привязки не держит, O265-6)."""
    kind = (answer or {}).get("kind")
    if kind in ("human", "skip", "repeat", "revert"):
        return False
    if kind in ("option", "recommended"):
        options = (item or {}).get("options") or []
        n = answer.get("option") if kind == "option" else (item or {}).get("recommended")
        decision = (options[n].get("decision") or {}) if isinstance(n, int) and 0 <= n < len(options) else {}
        if decision.get("status") == "human" and not ({"text", "speaker", "word_ids"} & set(decision)):
            return False
    return True


def over_applied(answer, applied_sig):
    """Правило замены применённого ответа (одно на сохранение, применение и страницу). -> None, если
    применённого ответа на месте нет; «applied» — это он и есть; «revert» — отменить его; «kept_previous» —
    пропуск или отрицание его не меняют; «pending_new» — новый ответ ждёт «Применить»: при снимке отмены
    прежнего «Применить» заменяет его (К-В3, decisions → replace), без снимка — не заменяет (В-1)."""
    import freeform
    if applied_sig is None:
        return None
    kind = answer.get("kind")
    if applied_sig == _sig(answer):
        return "applied"
    if kind == "revert":
        return "revert"
    if kind in ("skip", "repeat") or (kind == "free" and freeform.negative_answer(answer.get("text"))):
        return "kept_previous"
    return "pending_new"


def _applied_map(store):
    """{id: подпись применённого ответа}. Для пакетов до появления этой записи — ответы не позже applied_at."""
    m = dict(store.get("applied_answers") or {})
    if "applied_answers" not in store and store.get("applied_at"):
        for aid, a in store.get("answers", {}).items():
            if (a.get("ts") or "") <= store["applied_at"]:
                m[aid] = _sig(a)
    return m


def decisions(json_path):
    """Ответы пакета -> решения для apply_review. -> (decisions, отчёт).
    Уже применённый и не изменившийся ответ повторно не применяется. Новый ответ поверх применённого (К-В3):
    есть снимок отмены прежнего — решение строится как обычно, а id попадает в replace: «Применить» сначала
    снимает прежний по снимку; снимка нет — новый ждёт (pending_new, В-1). Пропуск и отрицание оставляют
    прежний (kept_previous). Только ответ «отменить» откатывает правку по структурному
    снимку и снова открывает место; без снимка отмена блокируется конфликтом."""
    import freeform
    import transcript as T
    pd = pack_dir(json_path)
    man = manifest(json_path)
    store = _read_answers(json_path, {"answers": {}})
    data = T.load(json_path)
    applied = _applied_map(store)
    by_id = {it["id"]: it for it in man["items"]}
    places = {r.get("id"): r for r in data.get("review") or []}
    conflicted = {c["id"] for c in store.get("conflicts") or []}
    out, rep = [], {"applied_from_answers": 0, "human": [], "free": [], "skipped": [], "unanswered": [],
                    "unchanged": [], "changed": [], "reverted": [], "kept_previous": [], "pending_new": [],
                    "replace": [], "source_conflict_ids": [], "human_after": [], "confirmed": []}
    events = store.get("application_events") or []
    if man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        rep["source_conflict"] = "пакет относится к другой стенограмме"
        rep["source_conflict_ids"] = [aid for aid in by_id if store["answers"].get(aid)]
        return out, rep

    def listened_blocked(aid, it, listened):
        """Гарды кнопки прослушивания (общие для listened-варианта и разметки с прослушиванием):
        отпечаток интервала/версия стенограммы и фактическое прослушивание места (раздел 10)."""
        if not listened:
            return False
        if "listen_fp" in it:
            gap = T.gap_interval(places.get(aid) or {})
            if not gap or T.listening_fingerprint(T.words_in_interval(data, *gap)) != it["listen_fp"]:
                rep.setdefault("source_conflict", LISTEN_STALE)
                rep["source_conflict_ids"].append(aid)
                rep.setdefault("source_conflict_why", {})[aid] = LISTEN_STALE
                return True
        elif card_source_revision(it, man) != data.get("source_revision"):
            rep.setdefault("source_conflict", "стенограмма изменилась после создания карточек; пересоберите пакет")
            rep["source_conflict_ids"].append(aid)
            return True
        if not place_heard(store, man, it):
            rep.setdefault("not_heard", []).append(aid)
            return True
        return False

    for aid, it in by_id.items():
        a = store["answers"].get(aid)
        if not answer_is_current(a, it):       # ответ прежней редакции карточки к новому вопросу не применяется
            rep["unanswered"].append(aid)
            continue
        if legacy_decided(store, aid, a):
            # Р-4: место решено до переноса — ответ неизвестного автора не применяется от имени человека;
            # исход already_decided в отчёте «Применить» берётся из сохранённого состояния ответа
            continue
        relation = over_applied(a, applied.get(aid))
        if relation == "applied" and confirms_check(a, events):
            # К-23: человек на ноутбуке подтвердил ответ, применённый с отметкой «проверьте» (тот же ответ или
            # кнопка «Ответ верен — оставить»): место закрывается его действием, слова не меняются
            out.append({"id": aid, "confirm_applied": True,
                        "note": f"разбор ({a['source']}, {a['ts']}): человек проверил применённый ответ"})
            rep["confirmed"].append(aid)
            continue
        if relation == "applied":
            rep["unchanged"].append(aid)
            continue
        src = f"разбор ({a['source']}, {a['ts']})"
        k = a["kind"]
        if k == "free" and freeform.negative_answer(a.get("text")):
            # отрицание не отменяет и ранее применённый ответ; подсказку даёт разбор свободного ответа
            rep["free"].append({"id": aid, "text": a.get("text")})
            if relation == "kept_previous":
                rep["kept_previous"].append(aid)
            continue
        # К-В3: дальше — как обычный ответ; в replace — только если решение построено (проверки ниже прошли)
        replacing = relation == "pending_new" and replaceable(store, aid, a, applied.get(aid))
        if relation in ("kept_previous", "pending_new") and not replacing:
            # Старый пакет мог сохранить пропуск поверх применённого ответа; ответ без снимка прежнего ждёт.
            rep[relation].append(aid)
            continue
        if relation == "revert":
            snapshot = (store.get("undo_snapshots") or {}).get(aid)
            if not snapshot:
                rep.setdefault("undo_conflicts", []).append({"id": aid, "why":
                    "для безопасной отмены нет проверенного структурного снимка"})
                continue
            # Прежний ответ снимается структурно, а не по тексту отображения.
            out.append({"id": aid, "_undo_snapshot": snapshot})
            continue
        if "seen_fp" in it and T.contradiction_pending(places.get(aid) or {}) and \
                _seen_fp(data, places[aid]) != it["seen_fp"]:
            rep.setdefault("source_conflict", CONTRADICTION_STALE)
            rep["source_conflict_ids"].append(aid)
            rep.setdefault("source_conflict_why", {})[aid] = CONTRADICTION_STALE
            continue
        if k in ("option", "recommended"):
            d = dict(it["options"][a["option"]]["decision"] or {})
            if listened_blocked(aid, it, d.get("listened")):
                continue
            if "word_ids" in it and not T.is_gap_place(it):     # у пропуска старый пакет нёс ID соседа
                d["word_ids"] = it["word_ids"]
            note = f"{src}: {it['options'][a['option']]['label']}"
            if aid in conflicted:
                was = next((c["was"] for c in reversed(store["conflicts"]) if c["id"] == aid), {})
                note += (f" — ответы двух режимов расходились (раньше: {_desc(was, it)}), взят более поздний;"
                         " проверить человеку")
                d["human_after"] = True
                rep["human_after"].append(aid)     # применяется и учитывается как применённый (К-23)
            d["note"] = (d.get("note") + "; " if d.get("note") else "") + note
            if a.get("human_note"):
                d["human_note"] = a["human_note"]
            if d.get("status") == "human":
                # К-10: вариант агента «оставить человеку» — как кнопка «Оставить человеку»: решённое место
                # не возвращается человеку, кроме карточек подтверждения говорящего
                if it.get("answer_mode") != "speaker":
                    d["if_open"] = True
                rep["human"].append(aid)
            rep["applied_from_answers"] += 1
        elif k == "human":
            # Только статус места: «Оставить человеку» ничего не подтверждает (слова без отметок человека).
            # Решённое место не возвращается человеку; кроме карточек подтверждения говорящего — они
            # строятся по уже решённым местам.
            d = {"status": "human", "note": f"{src}: оставлено человеку"
                 + (f" («{a['text']}»)" if a.get("text") else "")}
            if a.get("text"):
                d["comment"] = a["text"]            # комментарий человека — и к месту, уже оставленному ему
            if a.get("human_note"):
                d["human_note"] = a["human_note"]   # К-2: в историю противоречия, если статус записан
            if it.get("answer_mode") != "speaker":
                d["if_open"] = True
            rep["human"].append(aid)
        elif k == "overlap":
            # разметка карточки «Наложение» едет в apply_review как есть (проверки окна — там, PR-2);
            # прослушивание при нём — теми же гардами, что кнопка прослушивания выше
            ov = _overlap_payload(a.get("overlap"))
            if ov is None:
                rep["skipped"].append(aid)
                continue
            listened = a.get("listened") if a.get("listened") in ("words", "silence", "interjections") else None
            if listened_blocked(aid, it, listened):
                continue
            d = {"overlap": ov, "note": f"{src}: {_overlap_desc(ov)}"}
            if listened:
                d["listened"] = listened
            if a.get("human_note"):
                d["human_note"] = a["human_note"]
            if aid in conflicted:
                d["human_after"] = True
                rep["human_after"].append(aid)
            rep["applied_from_answers"] += 1
        elif k == "free":
            # свободный ответ — правка услышанного в клипе: применяется по словам (apply_free, freeform.py)
            rep["free"].append({"id": aid, "text": a.get("text")})
            if replacing:
                rep["replace"].append(aid)
            continue
        elif k == "revert":
            d = {"reopen": True, "note": f"{src}: ответ отменён, место снова открыто"}
        else:
            rep["skipped"].append(aid)
            continue
        if k == "revert":                          # отменять нечего: ответ не был применён
            rep["skipped"].append(aid)
            continue
        if replacing:
            rep["replace"].append(aid)
        out.append({"id": aid, **d})
    return out, rep


def replaceable(store, aid, answer, applied_sig):
    """К-В3: ответ поверх применённого заменяет его одним «Применить» — у прежнего есть снимок отмены."""
    return (over_applied(answer, applied_sig) == "pending_new" and
            bool((store.get("undo_snapshots") or {}).get(aid)))


def free_answers(json_path):
    """Свободные ответы пакета, ещё не применённые: {id: ответ}. Отрицание — и после применения (место
    остаётся с подсказкой, применённая правка не трогается). Свой текст поверх применённого со снимком — тоже
    (К-В3, replaceable). Ответ с пометкой переноса «место уже решено» (Р-4, legacy_decided) не применяется,
    как и в decisions."""
    import freeform
    store = _read_answers(json_path, {"answers": {}})
    items = {it.get("id"): it for it in (manifest(json_path) or {}).get("items") or []}
    applied = _applied_map(store)
    return {aid: a for aid, a in store.get("answers", {}).items() if a.get("kind") == "free" and
            answer_is_current(a, items.get(aid)) and not legacy_decided(store, aid, a) and
            (aid not in applied or freeform.negative_answer(a.get("text")) or
             replaceable(store, aid, a, applied.get(aid)))}


def apply_free(json_path, md_path, free, dry_run=False):
    """Свободные ответы → правки слов (freeform.plan) → transcript.apply_word_edits. -> отчёт для человека."""
    import conspect
    with conspect.write_lock(json_path):
        return _apply_free_locked(json_path, md_path, free, dry_run=dry_run)


def _apply_free_locked(json_path, md_path, free, dry_run=False):
    from collections import Counter
    import freeform as F
    import transcript as T
    man = manifest(json_path)
    data = T.load(json_path)
    missing, valid_free, missing_reasons = [], dict(free), {}
    if man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        missing.extend(valid_free)
        valid_free.clear()
    times = Counter(round(w["s"], 2) for s in data["segments"] for w in s.get("words") or [])
    for item in man["items"]:
        aid = item["id"]
        if aid not in valid_free:
            continue
        if "word_ids" in item and not T.is_gap_place(item):     # пропуск: слова — по времени паузы
            ids = item["word_ids"]
            all_words = [w for s in data["segments"] for w in s.get("words") or []]
            all_ids = Counter(w.get("word_id") for w in all_words)
            loc = T.find_review_span(data, item)
            bad = not loc or any(all_ids[wid] != 1 for wid in ids or [])
            if not bad:
                selected = [w for w in all_words if w.get("word_id") in ids]
                bad = any(not item["t1"] - 0.01 <= w["s"] <= item["t2"] + 0.01 for w in selected)
            if not bad:
                # Совпадающие времена вне выбранного места могут стать неоднозначными опорами выравнивания.
                window = F.window(all_words, item["t1"], item["t2"], F.answer_span(item))   # окно card_edits
                local_times = Counter(round(w["s"], 2) for w in window)
                target_times = Counter(round(w["s"], 2) for w in selected)
                bad = any(count > 1 and target_times[t] != 1 for t, count in local_times.items())
            reason = "слова карточки отсутствуют, изменили время или их ID неоднозначны"
        else:
            words = [w for s in data["segments"] for w in s.get("words") or []]
            local = F.window(words, item["t1"], item["t2"], F.answer_span(item))
            bad = any(times[round(w["s"], 2)] > 1 for w in local)
            reason = "старый пакет без ID: слова в окне имеют одинаковое время"
        if bad:
            missing.append(aid)
            valid_free.pop(aid)
            missing_reasons[aid] = reason
    vocab_words = []
    try:
        import vocab as V
        vp = (data.get("quality") or {}).get("vocab")
        vd = json.loads(Path(vp).read_text(encoding="utf-8-sig")) if vp and Path(vp).exists() else {}
        vocab_words = list(vd.get("terms") or []) + [p.get("name") for p in vd.get("participants") or [] if p.get("name")]
    except Exception:
        pass
    edits, reports, closed, conflicts = F.plan(man, valid_free, data, vocab_words, card_order(man))
    targets = {}
    for edit in edits:
        ids = list(edit.get("word_ids") or [])
        ids.extend(edit[k] for k in ("word_id", "after_id", "before_id") if edit.get(k))
        targets.setdefault(edit.get("card"), set()).update(ids)
    conflict_ids = {cid for conflict in conflicts for cid in conflict.get("cards", [])}
    blocked = conflict_ids | {r["id"] for r in reports if r.get("human") or r.get("proposed_delete")}
    edits = [e for e in edits if e.get("card") not in blocked]
    closed = {rid: via for rid, via in closed.items() if via not in blocked}
    if edits or closed:
        # К-2: примечание человека на карточке противоречия — в историю места и в журнал правок
        notes = {k: v["human_note"] for k, v in valid_free.items() if v.get("human_note")}
        result_data, rep = T.apply_word_edits(json_path, md_path, edits, by="human", closed=closed,
                                    answers={k: v.get("text") for k, v in valid_free.items()}, dry_run=dry_run,
                                    listened_by="human", human_notes=notes)
    else:
        result_data = data
        rep = {"cards": {}, "failed": {}, "proposed_delete": [], "not_found": [],
               "relabel": 0, "replace": 0, "insert": 0}
    items = {r["id"]: r for r in data.get("review") or []}
    confirmed, confirm_refusals = [], {}
    if dry_run:
        # T257c-2: ответ совпал со словами паузы — «Применить» закроет открытое место тем же путём, что «как есть»;
        # без записи этот шаг не выполняется, отказ вложенного «как есть» не предсказывается
        confirmed = [r["id"] for r in reports if r.get("confirm_as_is") and r["id"] not in blocked
                     and r["id"] in items
                     and (r.get("confirm_speaker") or T.place_unresolved(items[r["id"]]))]
    else:
        # ответ совпал со словами, уже стоящими в паузе: открытое место закрывается тем же путём, что «как есть»
        now_places = {r["id"]: r for r in T.load(json_path).get("review") or []}
        still_open = {rid for rid, r in now_places.items() if T.place_unresolved(r)}
        # карточка подтверждения говорящего бывает и на уже решённом месте: ответ «верно» закрывает и её
        confirmed = [r["id"] for r in reports if r.get("confirm_as_is") and r["id"] not in blocked
                     and (r["id"] in still_open or (r.get("confirm_speaker") and r["id"] in now_places))]
        if confirmed:
            # «как есть» человека; у места-слова — по его ID слов из пакета, как у варианта (decisions)
            man_items = {it["id"]: it for it in man["items"]}
            # то же слово, вписанное человеком на месте «модели расходятся», — его прослушивание (PR 7);
            # «верно» и другие оценки им не считаются: они не говорят, что человек слышал
            same_word = {r["id"] for r in reports if r.get("kind") == "short_word"}
            asked = [{"id": cid, **({"word_ids": man_items[cid]["word_ids"]}
                                    if "word_ids" in man_items.get(cid, {})
                                    and not T.is_gap_place(man_items[cid]) else {}),
                      **({"listened": "words", "via": "card"} if cid in same_word and (
                          now_places[cid].get("asr_problem") or {}).get("state") == "disagreement" else {})}
                     for cid in confirmed]
            _, nested = T.apply_review(json_path, md_path, asked, by="human")
            refused = {c.get("id"): c.get("why") for c in nested.get("conflicts") or []}
            done = set(nested.get("successful_ids") or [])
            not_closed = [cid for cid in confirmed if cid not in done]
            confirmed = [cid for cid in confirmed if cid in done]
            confirm_refusals = {cid: PAUSE_CONFIRM_REFUSAL.format(why=refused.get(cid) or "место не закрылось")
                                for cid in not_closed}
    human = [{"id": aid, "why": reason, "answer": free[aid].get("text")}
             for aid, reason in missing_reasons.items()]
    human += [{"id": cid, "why": why, "answer": free[cid].get("text")} for cid, why in confirm_refusals.items()]
    for r in reports:
        if r["id"] in conflict_ids:
            human.append({"id": r["id"], "why": "ответы на карточки конфликтуют", "answer": r["answer"]})
            continue
        if r.get("proposed_delete"):
            human.append({"id": r["id"], "why": "удаление слов требует проверки", "answer": r["answer"]})
            continue
        if r.get("human"):
            human.append({"id": r["id"], "why": r["human"], "answer": r["answer"]})
    negative_ids = {r["id"] for r in reports if r.get("kind") == "negative"}
    hint_ids = {r["id"] for r in reports if r.get("kind") == "hint"}
    mark_human = [h for h in human if h["id"] not in negative_ids | hint_ids]
    # не понятые ответы — человеку; отрицание и подсказка на короткий ответ оставляют место открытым
    if mark_human and not dry_run:
        T.apply_review(json_path, md_path, [{"id": h["id"], "status": "human",
                                             "note": f"{h['why']}: «{h['answer']}»"} for h in mark_human], by="human")
    return {**({"target_ids": {aid: sorted(ids) for aid, ids in targets.items()}} if dry_run else {}),
            "cards": [{"id": r["id"], "answer": r["answer"], "kind": r["kind"],
                       "was_now": rep["cards"].get(r["id"], {}).get("before", "") + " → " +
                       rep["cards"].get(r["id"], {}).get("after", "") if r["id"] in rep["cards"] else None,
                       "applied": r["applied"], "inserted": r["inserted"], "typos": r["typos"],
                       **({"warnings": r["warnings"], "warnings_done": r.get("warnings_done") or r["warnings"]}
                          if r.get("warnings") else {})} for r in reports],
            "closed_via": closed, "conflicts": conflicts, "left_to_human": human, "hints": sorted(hint_ids),
            **({"confirm_as_is": confirmed} if dry_run else {}),
            "successful_ids": [r["id"] for r in reports if (r["id"] in rep["cards"] or r["id"] in confirmed)
                               and r["id"] not in rep["failed"] and r["id"] not in conflict_ids
                               and not r.get("human")
                               and not any(d["card"] == r["id"] for d in rep["proposed_delete"])],
            "notes_written": [c for c in rep.get("notes_written") or [] if c not in rep["failed"]],
            "proposed_delete": rep["proposed_delete"], "not_found": rep["not_found"] + missing,
            "failed": rep["failed"],
            "counts": {k: rep[k] for k in ("relabel", "replace", "insert")},
            "vocab_suggestions": [v for v in (result_data if dry_run else T.load(json_path)).get("vocab_suggestions") or [] if v.get("card")],
            "conspects": rep.get("conspects")}


def preflight_answers(json_path, md_path, decisions_, free):
    """Найти пересекающиеся цели разных ответов до каких-либо изменений файлов."""
    import transcript as T
    ids = {d.get("id") for d in decisions_ if d.get("id")} | set(free)
    if len(ids) < 2:
        return []
    man = manifest(json_path) or {}
    items = {it["id"]: it for it in man.get("items") or []}
    data = T.load(json_path)
    # Планируем по одной карточке на одной исходной стенограмме: общий F.plan
    # может дедуплицировать правки и скрыть часть заявленных целей.
    planned = {}
    for aid, answer in free.items():
        preview = apply_free(json_path, md_path, {aid: answer}, dry_run=True)
        planned.update(preview.get("target_ids") or {})
    claims = {}
    for aid in ids:
        it = items.get(aid) or {}
        gap_card = T.is_gap_place(it)       # пропуск: цель — слова паузы; word_ids пакета не читаются
        own = set(T.place_words(data, it)[0] if T.place_words(data, it) else []) if gap_card \
            else set(it.get("word_ids") or [])
        # «Наложение» (А7): претензия карточки — не только word_ids места, но и отмеченный
        # диапазон с дублем из её решения, иначе две карточки правят одни слова без конфликта.
        ov_ids = set()
        for dec in decisions_:
            ov = dec.get("overlap") if isinstance(dec, dict) else None
            if isinstance(ov, dict) and dec.get("id") == aid:
                for key in ("word_ids", "drop_word_ids"):
                    vals = ov.get(key)
                    if isinstance(vals, list):
                        ov_ids.update(v for v in vals if isinstance(v, str) and v)
        target = own | set(planned.get(aid) or []) | ov_ids
        t1, t2 = it.get("t1"), it.get("t2")
        if not target and not gap_card and t1 is not None and t2 is not None:
            # Старые карточки адресуются временем: берём все слова в диапазоне,
            # а не выбранный эвристикой первый сегмент.
            target = {w.get("word_id") for s in data.get("segments") or [] for w in s.get("words") or []
                      if t1 - 0.01 <= w["s"] <= t2 + 0.01 and w.get("word_id")}
        claims[aid] = {"ids": target, "legacy": gap_card or not bool(it.get("word_ids")), "t1": t1, "t2": t2,
                       "gap": gap_card}
    conflicts = []
    ordered = sorted(ids)
    for i, a in enumerate(ordered):
        for b in ordered[i + 1:]:
            x, y = claims[a], claims[b]
            shared = x["ids"] & y["ids"]
            if x["gap"] or y["gap"]:
                legacy_overlap = T.places_overlap(items.get(a) or {}, items.get(b) or {})
            else:
                legacy_overlap = (x["legacy"] or y["legacy"]) and all(
                    v is not None for v in (x["t1"], x["t2"], y["t1"], y["t2"])) and \
                    x["t1"] <= y["t2"] + 0.01 and y["t1"] <= x["t2"] + 0.01
            if shared or legacy_overlap:
                conflicts.append({"cards": [a, b], "why": "ответы затрагивают общие слова или неоднозначный старый диапазон"})
    return conflicts

def mark_applied(json_path, ids=None, snapshots=None, outcomes=None):
    """Запоминает исходы применения: решения места (план Р, 2.2) и последнюю попытку без решения.

    outcomes {id: исход}: «applied» — решение applied (снимок отмены — в строке решения), «reverted» — у ответа
    «отменить», «replaced» (К-В3) — прежний ответ места снят по снимку, новый применяется следом. Остальные исходы
    (отказ применения) решениями не пишутся: последняя попытка места — в outcome_details снимка, один раз на ответ.
    Без outcomes (прежний вызов) ответы из ids отмечаются по своему виду."""
    import recordings
    store = _read_answers(json_path, {"answers": {}})
    draft = recordings.answer_draft_for(json_path)
    context = copy.deepcopy(draft["context"]) if draft is not None else None
    m = _applied_map(store)
    answers = store.get("answers") or {}
    if outcomes is None:
        outcomes = {aid: "reverted" if a.get("kind") == "revert" else "applied"
                    for aid, a in answers.items() if (ids is None or aid in ids) and a.get("kind") != "skip"}
    for aid, outcome in outcomes.items():
        a = answers.get(aid)
        if not a or (ids is not None and outcome in ("applied", "reverted") and aid not in ids):
            continue
        if outcome == "reverted" and a.get("kind") == "revert":
            new_decision(store, aid, "reverted", answer=a, context=context)
        elif outcome == "replaced" and aid in m:
            new_decision(store, aid, "replaced", answer=a, context=context)
        elif outcome == "applied" and a.get("kind") not in ("skip", "repeat", "revert"):
            new_decision(store, aid, "applied", answer=a, undo_snapshot=(snapshots or {}).get(aid), context=context)
    # applied_open — исход решения applied этого «Применить» (К-15: замена карточки ждёт), а не попытка: следующая
    # попытка нового ответа места его не затирает
    opened = set()
    for decision in store.get("_new_decisions") or []:
        if decision["kind"] == "applied" and outcomes.get(decision["place_key"]) == "applied_open":
            for row in [decision] + [d for d in store.get("_decision_rows") or []
                                     if d["decision_id"] == decision["decision_id"]]:
                row["outcome"]["outcome"] = "applied_open"
            opened.add(decision["place_key"])
    derive(store)
    details = store.setdefault("outcome_details", {})
    for aid, outcome in outcomes.items():
        if outcome in _QUIET_OUTCOMES or aid not in answers or aid in opened:
            continue
        a = answers[aid]
        last = _answer_event(store.get("application_events"), aid, a)
        if last is not None and last.get("outcome") == outcome:
            continue                      # тот же исход того же ответа уже записан
        entry = details.get(aid) or {}
        if not (entry.get("ts") == a.get("ts") and entry.get("source") == a.get("source")):
            entry = {}
        after = next((did for did in reversed(store.get("decisions") or [])
                      if (next((d for d in store.get("_decision_rows") or [] if d["decision_id"] == did), {})
                          .get("place_key")) == aid), None)
        entry.update(ts=a.get("ts"), source=a.get("source"), sig=_sig_hash(a), outcome=outcome, at=_now(),
                     after=after)
        details[aid] = entry
    if not details:
        store.pop("outcome_details", None)
    derive(store)
    _write_answers(json_path, store)


def mark_kept(json_path):
    """«Не отменять» (план Р, 2.2): у места, где действующий ответ — строка keep, ещё не учтённая решением в силе,
    «Применить» пишет решение kept по answer_id; применённый ответ остаётся. -> номера мест."""
    import recordings
    store = _read_answers(json_path, {"answers": {}})
    draft = recordings.answer_draft_for(json_path)
    context = copy.deepcopy(draft["context"]) if draft is not None else None
    drows = {d["decision_id"]: d for d in store.get("_decision_rows") or []}
    done = []
    for aid, a in (store.get("answers") or {}).items():
        keep = (a.get("keep_request") or {}).get("answer_id")
        in_force = drows.get((store.get("in_force") or {}).get(aid)) or {}
        if keep and keep not in (in_force.get("answer_ids") or []):
            new_decision(store, aid, "kept", answer=a, undo_snapshot=in_force.get("undo_snapshot"), context=context)
            done.append(aid)
    if done:
        derive(store)
        _write_answers(json_path, store)
    return done


def _sig_hash(answer):
    """Хэш подписи ответа для журнала применения: сам ответ (текст своего ответа) в журнал не пишется."""
    raw = json.dumps(_sig(answer), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _answer_event(events, aid, answer):
    """Последнее событие применения именно этого ответа: то же место, источник, время и сам ответ (хэш подписи).
    Исключение: у событий, записанных без хэша подписи, сверяются только место, источник и время."""
    for row in reversed(events or []):
        if (row.get("id") == aid and row.get("answer_ts") == answer.get("ts") and
                row.get("answer_source") == answer.get("source") and
                ("answer_sig_sha256" not in row or row["answer_sig_sha256"] == _sig_hash(answer))):
            return row
    return None


# Р-4 (решение владельца 26.11.2026): старый ответ, место которого уже закрыто, перенос помечает событием
# применения с этим action и исходом already_decided — «место уже решено», ответ не применялся.
LEGACY_DECIDED_ACTION = "legacy_import"


def legacy_decided(store, aid, answer):
    """Последнее событие применения этого ответа — пометка переноса «место уже решено» (Р-4). Такой ответ
    «Применить» не применяет и не считает ждущим подтверждения: решения в нём больше нет."""
    row = _answer_event(store.get("application_events"), aid, answer)
    return bool(row) and row.get("action") == LEGACY_DECIDED_ACTION and row.get("outcome") == "already_decided"


def _last_place_event(events, aid):
    """Последнее событие применения места — любого его ответа."""
    return next((row for row in reversed(events or []) if row.get("id") == aid), None)


def _local_human(answer):
    return answer.get("source") == "local" and answer.get("actor_kind") == "human"


def confirms_check(answer, events):
    """К-23: ответ человека с ноутбука с той же подписью, что применённый с отметкой «проверьте» (applied_check):
    своего события у него нет, а последнее событие места — applied_check. Это подтверждение человека."""
    last = _last_place_event(events, answer.get("id"))
    return (_local_human(answer) and _answer_event(events, answer.get("id"), answer) is None and
            (last or {}).get("outcome") == "applied_check")


def _answer_state(answer, applied_sig, event, place_event=None):
    kind = answer.get("kind")
    relation = over_applied(answer, applied_sig)
    if relation == "revert":
        # Отмена сохранена, но ещё не применялась: правка на месте, пока человек не нажмёт «Применить».
        return "undo_conflict" if (event or {}).get("outcome") == "undo_conflict" else "revert_pending"
    if relation == "pending_new" and (event or {}).get("outcome") in REBUILD_GROUPS["unapplicable"]:
        # К-В3: замена не состоялась (снять прежний нельзя — undo_conflict, или новый ответ не прошёл проверку до
        # снятия): прежний ответ на месте, страница показывает исход, как отчёт «Применить»
        return event["outcome"]
    if relation == "applied" and (event or {}).get("outcome") in ("applied_open", "applied_check"):
        # применён, место открыто (PR 7) или ответ ждёт проверки (К-23): подпись та же, исход последнего применения
        return event["outcome"]
    if relation == "applied" and event is None and (place_event or {}).get("outcome") == "applied_check":
        # тот же ответ ещё раз: от человека на ноутбуке — подтверждение, ждёт «Применить»; иначе проверка остаётся
        return "saved" if _local_human(answer) else "applied_check"
    if relation is not None:
        return relation
    if event is not None and event.get("outcome") in OUTCOME_REASONS and event.get("outcome") != "applied":
        return event["outcome"]
    if kind in ("skip", "repeat", "revert"):
        return "skipped"
    return "saved"


def outcome_cause(remembered, stale):
    """Э292-1: код причины отказа для первой строки (и для облака, которое уточнений не получает).
    remembered — записанные уточнения этого ответа: код cause или (у отказа, записанного до кода) вывод из текста
    уточнений, detail_cause (T295-2, T295-4: сами уточнения в облако не уходят, только вывод из них). Другие
    записанные уточнения — другая причина: stale её не подменяет (T295-1). Уточнений нет — по stale: карточку без версии стенограммы в базе и сейчас не сверить (ответ поверх внесённого так не
    проверяется — его вызывающий в stale не передаёт)."""
    if remembered:
        return remembered.get("cause") or detail_cause(remembered.get("detail"), stale)
    return SOURCE_UNAVAILABLE_CAUSE if stale else None


def card_order(man):
    """{id карточки: номер} — единственный источник номера карточки (слово владельца 08.12.2026: «ВСЕГДА НУМЕРОВАТЬ
    КАРТОЧКИ»): место карточки в items пакета с 1. Тот же номер «№N» страница (cards.html, cardNo) ставит первым в
    шапке карточки. Список items только дополняется: заменённая карточка остаётся на своём месте, новая — в конец
    (review_pack._put_card), поэтому номер не меняется от новой редакции, фильтра или порции."""
    return {it.get("id"): n for n, it in enumerate((man or {}).get("items") or [], 1)}


# id карточки, названный в тексте программы («карточка r2»); часть имени файла (clips/r1.r2.mp3) — не id
_CARD_ID_IN_TEXT = re.compile(r"(?<![\w./\\])(r\d+)\b(?!\.\w)")


def numbered(obj, man):
    """Ответ агенту о карточках пакета man — с номером каждой карточки, видимым человеку на странице: словарь с id
    карточки получает первым поле card_no (№N); ответ-словарь — card_numbers {id: N} всех карточек, названных в нём
    id (в полях, ключах или тексте). Строки не переписываются (T366-1: пути клипов, слова стенограммы и тексты
    возвращаются байт в байт). Так агент называет человеку карточку только номером со страницы."""
    nums, seen = card_order(man), {}

    def walk(x):
        if isinstance(x, dict):
            out, aid = {}, x.get("id")
            if isinstance(aid, str) and aid in nums:
                out["card_no"] = seen[aid] = nums[aid]
            for k, v in x.items():
                if k in nums:
                    seen[k] = nums[k]
                if k != "card_no":
                    out[k] = v if k == "id" else walk(v)
            return out
        if isinstance(x, (list, tuple)):
            return [walk(v) for v in x]
        if isinstance(x, str):
            for aid in _CARD_ID_IN_TEXT.findall(x):
                if aid in nums:
                    seen[aid] = nums[aid]
        return x

    res = walk(obj)
    if isinstance(res, dict) and seen:
        res["card_numbers"] = dict(sorted(seen.items(), key=lambda kv: kv[1]))
    return res


def answer_states_of(store, man, outcome_details=True, stale=None):
    """{id: {state, why, card, ts, source}} по сохранённому состоянию пакета — то, что показывает страница.
    outcome_details — добавлять уточнения последнего «Применить» (К-22); облако их не получает: в них слова
    стенограммы и текст ответа. stale — карточки, версии стенограммы которых нет в базе (source_unavailable_ids):
    у их отказа и без уточнений первая строка SOURCE_CONFLICT_WHY (Э292-1); так же по коду причины, записанному
    remember_outcome_details, — он читается и при outcome_details=False."""
    applied = _applied_map(store)
    events = store.get("application_events") or []
    snapshots = store.get("undo_snapshots") or {}
    items = {it.get("id"): it for it in (man or {}).get("items") or []}
    cards = card_order(man)
    rejected_keeps = {r.get("id"): r for r in store.get("rejected") or [] if r.get("kind") == "keep"}
    out = {}
    for aid, answer in (store.get("answers") or {}).items():
        if not answer_is_current(answer, items.get(aid)):
            continue                      # ответ прежней редакции: страница показывает его в истории карточки
        state = _answer_state(answer, applied.get(aid), _answer_event(events, aid, answer),
                              _last_place_event(events, aid))
        out[aid] = {"state": state, "why": OUTCOME_REASONS[state], "card": cards.get(aid),
                    "ts": answer.get("ts"), "source": answer.get("source")}
        if state in REBUILD_GROUPS["unapplicable"] and over_applied(answer, applied.get(aid)) == "pending_new":
            out[aid]["previous_kept"] = True     # К-В3/К-В4: новый ответ не внесён, прежний внесённый на месте
            out[aid]["why"] = previous_kept_text(out[aid]["why"])
        details = []
        remembered = (store.get("outcome_details") or {}).get(aid)
        if not (remembered and remembered.get("ts") == answer.get("ts") and
                remembered.get("source") == answer.get("source")):
            remembered = None
        cause = outcome_cause(remembered, aid in (stale or ()) and aid not in applied)
        if remembered and outcome_details:
            details.extend(shown_detail(x) for x in remembered.get("detail") or [] if x)
        no_snapshot = aid in applied and aid not in snapshots
        if state == "skipped":
            # КН-5: уточнение о версии стенограммы, записанное до этой версии под пропуском, — шум
            details = [x for x in details if not x.startswith(OLD_SOURCE_TEXTS)]
        if no_snapshot and state in ("applied", "pending_new", "kept_previous"):
            text = undo_unavailable_text(answer, applied.get(aid), man, cards.get(aid), in_force_answer(store, aid))
            if text not in details:
                details.append(text)
        if no_snapshot:
            out[aid]["undo"] = False          # В-1: страница не показывает кнопок замены и отмены — только строку
        # Последний обработанный запрос «Не отменять»: по нему страница узнаёт, что её запрос принят или отклонён.
        accepted, rejected = answer.get("keep_request"), rejected_keeps.get(aid)
        if rejected and (not accepted or rejected["ts"] > accepted.get("ts", "")):
            out[aid]["keep"] = {"ts": rejected["ts"], "source": rejected["source"], "accepted": False}
            if rejected["ts"] > _answer_time(answer):       # причина — только под ответом, который старше запроса
                details.append("«Не отменять» не принят: " + rejected["why"])
        elif accepted:
            out[aid]["keep"] = {"ts": accepted.get("ts"), "source": accepted.get("source"), "accepted": True}
        if details:
            out[aid]["detail"] = " — ".join(details)
        if details or cause:
            why = outcome_why(state, details, cause)   # О265c-1: и у ответа поверх внесённого — по привязке
            out[aid]["why"] = previous_kept_text(why) if out[aid].get("previous_kept") else why
    # план Р, раздел 3: место с расхождением или с неподтверждённым ответом — не «без ответа», а с причиной
    for aid, place in (store.get("places") or {}).items():
        state = {PLACE_DIVERGED: "diverged", PLACE_WAITING: "waiting_confirmation"}.get(place.get("state"))
        if state and aid in items and aid not in out:
            out[aid] = {"state": state, "why": OUTCOME_REASONS[state], "card": cards.get(aid),
                        "place_seq": place.get("place_seq")}
    return out


def undo_unavailable_text(answer, applied_sig, man, card, applied=None):
    """Строка под внесённым ответом без снимка для отмены (В-1): перенесённый из старых данных или нет.
    Внесённый ответ — сам answer или applied (ответ решения в силе, если поверх него ждёт другой); без него в
    перенесённом пакете ответ считается перенесённым."""
    kept = answer if _sig(answer) == applied_sig else applied
    if kept is not None:
        legacy = str(kept.get("origin") or "").startswith(LEGACY_ORIGIN)
    else:
        legacy = bool((man or {}).get("legacy_job_json"))
    return (UNDO_LEGACY if legacy else UNDO_UNAVAILABLE).format(n=card if card is not None else "?")


def answer_states(json_path, outcome_details=True):
    man = manifest(json_path) or {}
    return answer_states_of(_read_answers(json_path, {"answers": {}}), man, outcome_details,
                            stale=source_unavailable_ids(man, transcript_revisions(json_path)))


def remember_outcome_details(json_path, details):
    """К-22: уточнения последнего «Применить» к ответам — {id: (ts, source, [уточнения])} — в состоянии пакета,
    чтобы страница показала их под карточкой и после перезагрузки. Одна запись на место, не журнал: в уточнении
    бывает текст ответа, а журнал применения его не хранит. Вызывается внутри «Применить», пока черновик
    записи активен. -> записано ли"""
    import recordings
    if recordings.answer_draft_for(json_path) is None:
        return False
    store = _read_answers(json_path, {"answers": {}})
    before = copy.deepcopy(store.get("outcome_details") or {})
    kept = copy.deepcopy(before)
    for aid, (ts, source, rows) in details.items():
        rows = [x for x in rows or [] if x]
        entry = kept.get(aid) or {}
        # исход последней попытки (mark_applied) — того же ответа — сохраняется рядом с уточнениями
        attempt = ({k: entry[k] for k in ("outcome", "after", "sig", "at") if k in entry}
                   if entry.get("ts") == ts and entry.get("source") == source else {})
        if rows:
            kept[aid] = {**attempt, "ts": ts, "source": source, "detail": rows}
            cause = detail_cause(rows)
            if cause:
                kept[aid]["cause"] = cause      # Э292-1, T295-4: облако уточнений не получает, код — да
        elif attempt:
            kept[aid] = {**attempt, "ts": ts, "source": source}
        else:
            kept.pop(aid, None)
    if kept == before:
        return False
    if kept:
        store["outcome_details"] = kept
    else:
        store.pop("outcome_details", None)
    _write_answers(json_path, store)
    return True



# ---------- ответы места: строки review_answers и решения review_decisions (блок Р, Р2+Р3) ----------
# Ответ — строка таблицы, а не поле снимка: на одно место бывает несколько ответов разных авторов. Исход места —
# одна функция place_answers для страницы, MCP, rt и самой записи «Применить». Прежняя форма «место → один ответ»
# (answers[rN]) выводится из неё: это действующий ответ места, только когда ответы сошлись («готово»).
PLACE_NONE, PLACE_READY, PLACE_DIVERGED, PLACE_WAITING = "none", "ready", "diverged", "waiting"
DIVERGED_WHY = "ответы расходятся — выберите ответ на странице карточек на ноутбуке"
WAITING_WHY = "ждёт подтверждения человеком: ответ без автора"
PLACE_CHANGED = "№{n} изменилась после вашего ответа — ответьте заново"
PACK_BEFORE_R = "пакет собран до блока Р — обновите страницу"
CHOICE_STALE = "№{n}: пришёл новый ответ ({who}) — проверьте выбор"
PLACE_CHANGED_WHY = "не применена: пришёл новый ответ ({who}) после просмотра — проверьте выбор"
SEEN_STALE = "№{n}: пришёл новый ответ — проверьте выбор"
# Поля ответа, которые хранятся столбцами строки, а не в payload.
_ROW_FIELDS = ("id", "source", "rev", "answer_id", "seq", "actor_kind", "human_note", "seen_place_seq", "place_uid",
               "author_user_id", "operation_id", "created_at", "chooses_answer_ids", "confirms_answer_id")


def answer_author(row):
    """Автор ответа для сравнения (OR-9, SV-7): участник установки; у ответа без автора — облачная страница
    (payload.page_id), иначе отправка (operation_id)."""
    if row.get("author_user_id"):
        return "user:" + row["author_user_id"]
    page = (row.get("payload") or {}).get("page_id")
    return "page:" + page if page else "op:" + str(row.get("operation_id"))


def row_answer(row):
    """Строка ответа -> прежний вид ответа места (его читают решения, страница, отчёт, документ)."""
    ans = copy.deepcopy(row.get("payload") or {})
    ans.update(id=row["place_key"], source=row["source"], answer_id=row["answer_id"], seq=row["seq"],
               actor_kind=row["author_kind"], place_uid=row["place_uid"])
    if row.get("card_rev", 1) != 1:
        ans["rev"] = row["card_rev"]
    else:
        ans.pop("rev", None)
    if row.get("note"):
        ans["human_note"] = row["note"]
    return ans


def _cmp_sig(answer, applied=None):
    """Что сравнивается при совпадении ответов (SR-8): выбор того же варианта; свободный текст — после _norm.
    «Не отменять» — это применённый ответ места."""
    if answer.get("kind") == "keep" and applied is not None:
        answer = applied
    kind = answer.get("kind")
    if kind in ("option", "recommended"):
        return ("option", answer.get("option"))
    if kind == "free":
        return ("free", " ".join(_norm(answer.get("text"))))
    if kind == "overlap":
        ov = answer.get("overlap") or {}
        return ("overlap", answer.get("listened"), ov.get("speaker"),
                tuple(sorted(ov.get("word_ids") or [])), tuple(sorted(ov.get("drop_word_ids") or [])))
    return (kind,)


def _in_force_keep_ids(decision):
    """Ответы решения в силе текущего снимка (answer_ids и outcome.answer_id): снятыми возвратом версии они не
    считаются, даже если промежуточный возврат их уже снимал (цепочка R1 -> R0 -> R1)."""
    if not decision:
        return set()
    keep = set(decision.get("answer_ids") or ())
    outcome_id = (decision.get("outcome") or {}).get("answer_id")
    if outcome_id:
        keep.add(outcome_id)
    return keep


def _place_rows(rows, item, version, keep_ids=None):
    """Строки места (код места, редакция, версия пакета) без снятых возвратом версии и без самих строк снятия
    (O373-1): они в исходе места не участвуют; метку места (place_seq) строка снятия меняет. Ответы keep_ids —
    решения, действующего в текущем снимке, — снятыми не считаются."""
    uid, rev = (item or {}).get("place_uid"), card_rev(item)
    withdraw = [r for r in rows if (r.get("payload") or {}).get("kind") == storage.WITHDRAW_KIND]
    gone = {ident for r in withdraw for ident in r["payload"]["answer_ids"]} - set(keep_ids or ())
    return [r for r in rows if r["place_key"] == item.get("id") and r["place_uid"] == uid and
            r["card_rev"] == rev and (version is None or r["pack_version"] == version) and
            r["answer_id"] not in gone and (r.get("payload") or {}).get("kind") != storage.WITHDRAW_KIND]


def place_seq(rows, item):
    """Метка места: наибольший seq строк места (любого состояния и редакции)."""
    uid = (item or {}).get("place_uid")
    return max((r["seq"] for r in rows if uid and r["place_uid"] == uid), default=0)


def place_answers(rows, item, in_force=None, *, version=None, by_id=None):
    """Исход места по строкам ответов (план Р, раздел 3). rows — строки ответов записи; item — карточка (её код
    места, редакция); in_force — решение в силе этого места (строка) или None; version — версия пакета.

    Сравниваются действующие ответы авторов (последний ответ каждого) среди строк начиная с последнего выбора C;
    строки подтверждения ответами не считаются (SV-4). -> {"state", "place_seq", "effective", "answers",
    "answer_ids", "confirmed_by", "unconfirmed"}: state — none / ready / diverged / waiting; effective — строка,
    которая применяется (только в «готово»)."""
    by_id = by_id if by_id is not None else {r["answer_id"]: r for r in rows}
    mine = [r for r in _place_rows(rows, item, version, _in_force_keep_ids(in_force)) if r["state"] == "submitted"]
    confirmations = {}
    for r in mine:
        if r.get("confirms_answer_id"):
            confirmations[r["confirms_answer_id"]] = r
    votes = [r for r in mine if not r.get("confirms_answer_id") and (r.get("payload") or {}).get("kind") != "repeat"]
    choice = next((r for r in reversed(votes) if r.get("chooses_answer_ids")), None)
    latest = {}
    for r in votes:
        if choice is None or r["seq"] >= choice["seq"]:
            latest[answer_author(r)] = r
    # «пропуск» ответом не считается (SR-8): последний пропуск автора снимает его ответ, но в сравнение не входит
    compared = sorted((r for r in latest.values() if (r.get("payload") or {}).get("kind") != "skip"),
                      key=lambda r: r["seq"])
    out = {"id": item.get("id"), "state": PLACE_NONE, "place_seq": place_seq(rows, item), "effective": None,
           "answers": compared, "answer_ids": [r["answer_id"] for r in compared], "confirmed_by": {},
           "unconfirmed": []}
    if not compared:
        return out
    applied_row = by_id.get(((in_force or {}).get("outcome") or {}).get("answer_id")) if in_force else None
    applied = row_answer(applied_row) if applied_row else None
    sigs = {_cmp_sig(row_answer(r), applied) for r in compared}
    deciders = {answer_author(by_id[a]) for a in (in_force or {}).get("answer_ids") or [] if a in by_id}
    applied_sig = _cmp_sig(applied) if applied else None
    # с внесённым ответом сравниваются ответы до выбора: выбор с меткой места решает и против него (TR-1)
    if len(sigs) > 1 or (choice is None and applied_sig is not None and any(
            _cmp_sig(row_answer(r), applied) != applied_sig and answer_author(r) not in deciders for r in compared)):
        out["state"] = PLACE_DIVERGED
        return out
    for r in compared:
        if r["author_kind"] == "human":
            continue
        if r["answer_id"] in confirmations:
            confirmer = confirmations[r["answer_id"]]
            out["confirmed_by"][r["answer_id"]] = confirmer.get("author_user_id")
        elif _cmp_sig(row_answer(r), applied) != applied_sig:
            out["unconfirmed"].append(r["answer_id"])
    out["state"] = PLACE_WAITING if out["unconfirmed"] else PLACE_READY
    if out["state"] == PLACE_READY:
        out["effective"] = compared[-1]
    return out


def author_label(row, names=None):
    """Кто ответил — для человека: имя участника (names {user_id: имя} — участники базы, только на ноутбуке; Р4),
    без имён — «участник»; облачная страница; ответ без автора (импорт, MCP)."""
    user = row.get("author_user_id")
    if user:
        return (names or {}).get(user) or "участник"
    return "облачная страница" if (row.get("payload") or {}).get("page_id") else "без автора"


def participants(json_path):
    """Участники базы записи — для показа на ноутбуке (страница, MCP, rt); в облако их имена не идут.
    -> ({user_id: имя}, user_id пользователя установки)"""
    import recordings
    store, _ = recordings.open_for_document(json_path)
    try:
        return ({u["user_id"]: u["display_name"] for u in store.list_users()},
                store.current_identity()["user_id"])
    finally:
        store.close()


def participant_by_name(json_path, name):
    """Участник по имени (голосовой разбор, Р4): имя без крайних пробелов и без учёта регистра; пустое — None
    (пользователь установки). Нет такого — storage.Refused со списком имён."""
    import storage
    if not isinstance(name, str) or not name.strip():
        return None
    names = participants(json_path)[0]
    want = " ".join(name.split()).casefold()
    found = [uid for uid, n in names.items() if " ".join(n.split()).casefold() == want]
    if not found:
        raise storage.Refused(f"Участник «{name.strip()}» не найден; есть: " + ", ".join(sorted(names.values())))
    return found[0]


def add_participant(json_path, name):
    """«Добавить участника» на странице (Р4, OR-2): в базу записи; отказ — storage.Refused с текстом для человека."""
    import recordings
    import storage
    if not isinstance(name, str):
        raise storage.Refused(storage.PARTICIPANT_EMPTY)
    store, _ = recordings.open_for_document(json_path)
    try:
        return store.add_participant(name)
    finally:
        store.close()


def place_summary(result, man=None, names=None):
    """Исход места для страницы, MCP, rt и облака: без строк целиком — авторы, время, выбор, метка. names — имена
    участников (participant_names); облако их не получает."""
    return {"state": result["state"], "place_seq": result["place_seq"],
            "answers": [{"answer_id": r["answer_id"], "author": author_label(r, names), "author_kind": r["author_kind"],
                         "author_user_id": r.get("author_user_id"), "source": r["source"],
                         "ts": (r.get("payload") or {}).get("ts") or r.get("created_at"),
                         "kind": (r.get("payload") or {}).get("kind"), "option": (r.get("payload") or {}).get("option"),
                         "text": (r.get("payload") or {}).get("text"), "choice": bool(r.get("chooses_answer_ids")),
                         "confirmed": r["answer_id"] in result["confirmed_by"]} for r in result["answers"]]}


def in_force_answer(store, aid):
    """Внесённый ответ места: ответ решения в силе (строка review_answers) в прежнем виде; нет — None."""
    decisions = {d["decision_id"]: d for d in store.get("_decision_rows") or []}
    rows = {r["answer_id"]: r for r in store.get("_answer_rows") or []}
    decision = decisions.get((store.get("in_force") or {}).get(aid)) or {}
    applied_row = rows.get((decision.get("outcome") or {}).get("answer_id"))
    return row_answer(applied_row) if applied_row else None


def place_skip_why(state):
    """Причина пропуска места при «Применить» по исходу (SV-3: выводится, а не хранится)."""
    return {PLACE_DIVERGED: DIVERGED_WHY, PLACE_WAITING: WAITING_WHY}.get(state)


def derive(state):
    """Вывести из строк ответов и решений (state["_answer_rows"], state["_decision_rows"]) и итога снимка
    (decisions, in_force, outcome_details) прежние поля состояния пакета: answers (действующий ответ места — только
    в «готово»), places, conflicts (расхождения), rejected, applied_answers, undo_snapshots, application_events.
    Вызывается при чтении и после каждого изменения в черновике «Применить». -> state"""
    man = state.get("manifest") or {}
    rows = state.get("_answer_rows") or []
    by_id = {r["answer_id"]: r for r in rows}
    drows = {d["decision_id"]: d for d in state.get("_decision_rows") or []}
    in_force = state.get("in_force") or {}
    items = {it.get("id"): it for it in man.get("items") or []}
    answers, places, conflicts, applied, snapshots = {}, {}, [], {}, {}
    for aid, did in in_force.items():
        decision = drows.get(did) or {}
        row = by_id.get((decision.get("outcome") or {}).get("answer_id"))
        if row is not None:
            applied[aid] = _sig(row_answer(row))
        if decision.get("undo_snapshot") is not None:
            snapshots[aid] = copy.deepcopy(decision["undo_snapshot"])
    for row in rows:
        it = items.get(row["place_key"])
        if (it and row["state"] == "submitted" and (row.get("payload") or {}).get("played") is True and
                row["place_uid"] == it.get("place_uid") and "t1" in it):
            _note_heard(state, man, it)     # страница проиграла весь отрезок места (10.5, OR-5: отметка в строке)
    for aid, it in items.items():
        result = place_answers(rows, it, drows.get(in_force.get(aid)), version=man.get("version"), by_id=by_id)
        places[aid] = result
        if result["state"] == PLACE_READY:
            effective = row_answer(result["effective"])
            if effective.get("kind") == "keep":
                kept = by_id.get(((drows.get(in_force.get(aid)) or {}).get("outcome") or {}).get("answer_id"))
                if kept is not None:
                    effective = dict(row_answer(kept), keep_request={
                        "ts": effective.get("ts"), "source": effective.get("source"),
                        "answer_id": effective["answer_id"]})
            answers[aid] = effective
        elif result["state"] == PLACE_DIVERGED:
            conflicts.append({"id": aid, "answers": [row_answer(r) for r in result["answers"]]})
        else:
            # «Пропустить» в сравнении ответов не участвует (SR-8), но без других ответов остаётся ответом места:
            # карточка показывает «пропущено», порция считает её отвеченной
            skips = [r for r in _place_rows(rows, it, man.get("version"),
                                           _in_force_keep_ids(drows.get(in_force.get(aid))))
                     if r["state"] == "submitted" and not r.get("confirms_answer_id") and
                     (r.get("payload") or {}).get("kind") == "skip"]
            if skips:
                answers[aid] = row_answer(skips[-1])
    rejected, keeps = [], {}
    for row in rows:
        if row["state"] != "rejected":
            continue
        payload = row.get("payload") or {}
        ts = payload.get("ts") or row["created_at"]
        if payload.get("kind") == "keep":
            # отклонённое «Не отменять» — одна короткая запись места, последняя (по ней страница сверяет свой запрос)
            keeps[row["place_key"]] = {"id": row["place_key"], "kind": "keep", "ts": ts, "source": row["source"],
                                       "why": row.get("reject_reason")}
            continue
        rejected.append({"id": row["place_key"], "why": row.get("reject_reason"), "version": row["pack_version"],
                         "rev": row["card_rev"], "source": row["source"], "ts": ts})
    rejected.extend(keeps.values())
    for aid in state.get("_skip") or ():
        answers.pop(aid, None)          # метка места изменилась после просмотра (OR-1): в этот черновик не входит
    state.update(answers=answers, places=places, conflicts=conflicts, rejected=rejected, applied_answers=applied,
                 undo_snapshots=snapshots, application_events=_derived_events(state, by_id, drows, man),
                 applied_at=None)
    return state


def _derived_events(state, by_id, drows, man):
    """Журнал применения в прежнем виде: решения итога снимка по порядку и последняя попытка места (исход без
    решения: apply_conflict и т. п.) — после решения, за которым она была."""
    attempts = {}
    for aid, detail in (state.get("outcome_details") or {}).items():
        if detail.get("outcome"):
            attempts.setdefault(detail.get("after"), []).append((aid, detail))
    items = {it.get("id"): it for it in man.get("items") or []}

    def attempt_rows(after):
        out = []
        for aid, detail in attempts.get(after, []):
            out.append({"id": aid, "version": man.get("version"),
                        "diagnostic_id": (items.get(aid) or {}).get("diagnostic_id"),
                        "answer_source": detail.get("source"), "answer_ts": detail.get("ts"),
                        "answer_sig_sha256": detail.get("sig"), "action": "apply_attempt",
                        "outcome": detail["outcome"], "at": detail.get("at")})
        return out

    events = attempt_rows(None)
    for did in state.get("decisions") or []:
        decision = drows.get(did)
        if decision is None:
            continue
        outcome = decision.get("outcome") or {}
        row = by_id.get(outcome.get("answer_id"))
        answer = row_answer(row) if row else {}
        events.append({"id": decision["place_key"], "version": answer.get("version") or man.get("version"),
                       "diagnostic_id": answer.get("diagnostic_id") or (items.get(decision["place_key"]) or {}).get(
                           "diagnostic_id"),
                       "answer_source": answer.get("source"), "answer_ts": answer.get("ts"),
                       "answer_sig_sha256": _sig_hash(answer) if answer else None,
                       "action": decision["kind"], "outcome": outcome.get("outcome") or decision["kind"],
                       "at": decision.get("created_at"), "decision_id": did,
                       **({"context": copy.deepcopy(decision["author"])} if decision.get("author") else {})})
        events.extend(attempt_rows(did))
    return events


def new_decision(state, aid, kind, *, answer=None, undo_snapshot=None, outcome=None, context=None):
    """Решение места в черновике (план Р, SV-5): decision_id выделяется здесь и сразу вписывается в итог снимка
    (decisions, in_force); строка уйдёт в commit_change параметром decisions. -> строка решения"""
    import uuid
    man = state.get("manifest") or {}
    item = next((it for it in man.get("items") or [] if it.get("id") == aid), {})
    place = (state.get("places") or {}).get(aid) or {}
    answer_id = (answer or {}).get("keep_request", {}).get("answer_id") or (answer or {}).get("answer_id")
    ids = list(place.get("answer_ids") or [])
    if answer_id and answer_id not in ids:
        ids.append(answer_id)
    by_id = {r["answer_id"]: r for r in state.get("_answer_rows") or []}
    ids = [i for i in ids if i in by_id and by_id[i]["place_uid"] == item.get("place_uid")]
    result = {"outcome": outcome or kind}
    applied_id = (answer or {}).get("answer_id")
    if applied_id:
        result["answer_id"] = applied_id
    confirmed = {k: v for k, v in (place.get("confirmed_by") or {}).items() if k in ids}
    if confirmed:
        result["confirmed_by"] = confirmed
    decision = {"decision_id": str(uuid.uuid4()), "kind": kind, "place_key": aid, "place_uid": item.get("place_uid"),
                "answer_ids": ids, "outcome": result,
                "supersedes_decision_id": (state.get("in_force") or {}).get(aid)}
    if undo_snapshot is not None:
        decision["undo_snapshot"] = copy.deepcopy(undo_snapshot)
    if decision["supersedes_decision_id"] is None:
        decision.pop("supersedes_decision_id")
    state.setdefault("_new_decisions", []).append(decision)
    state.setdefault("_decision_rows", []).append({
        **copy.deepcopy(decision), "seq": None, "created_at": _now(),
        **({"author": copy.deepcopy(context)} if context else {})})
    state.setdefault("decisions", []).append(decision["decision_id"])
    if kind in ("applied", "kept"):
        state.setdefault("in_force", {})[aid] = decision["decision_id"]
    else:
        (state.get("in_force") or {}).pop(aid, None)
    return decision


applied_map = _applied_map
answer_now = _now
describe_answer = _desc
last_place_event = _last_place_event
answer_signature = _sig
