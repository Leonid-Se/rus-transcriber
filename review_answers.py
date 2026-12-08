"""Сопоставление, хранение и учёт ответов на карточки."""
import copy
import hashlib
import json
import re
import time
from contextlib import contextmanager
from pathlib import Path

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
                               "not_heard"}),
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
    state = recordings.read_review_pack_state(json_path)
    return state.get("manifest")


def _read_answers(json_path, default):
    import recordings
    state = recordings.read_review_pack_state(json_path)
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


def add_answers(json_path, answers, source, *, trusted_actor="unknown"):
    import recordings
    if trusted_actor not in ("human", "unknown"):
        raise ValueError("invalid answer actor")
    with recordings.operation_for_document(json_path, trusted_actor):
        with _answers_lock(json_path):
            return _add_answers(json_path, answers, source, trusted_actor)


def _answer_time(answer):
    """Время ответа для правила «более поздний побеждает». Исключение: у ответа, возвращённого по «Не отменять»,
    время прежнее, а решение принято в момент запроса — берётся более позднее из двух."""
    return max(answer.get("ts", ""), (answer.get("keep_request") or {}).get("ts", ""))


def _newer(old, ans):
    """Более поздний ответ побеждает: сохранённый ответ old новее пришедшего ans — ans не сохраняется."""
    return bool(old) and _answer_time(old) > ans["ts"]


def _reject_keep(store, ans, why):
    """Отклонённое «Не отменять» — одна короткая запись на место (последняя), без текста ответа."""
    rows = store.setdefault("rejected", [])
    rows[:] = [r for r in rows if not (r.get("id") == ans["id"] and r.get("kind") == "keep")]
    rows.append({"id": ans["id"], "kind": "keep", "ts": ans["ts"], "source": ans["source"], "why": why})


def _add_answers(json_path, answers, source, trusted_actor="unknown"):
    """Сохраняет ответы на карточки в базе записей. answers: [{id, version, kind|option|text|audio, ts?}].
    Голосовые ответы без текста распознаются GigaAM (отдельный процесс) и сопоставляются с вариантами."""
    import recordings
    context = recordings.context_for_document(json_path)
    pd = pack_dir(json_path)
    man = manifest(json_path)
    if not man:
        raise RuntimeError("пакет разбора не собран: сначала build_review_pack")
    by_id = {it["id"]: it for it in man["items"]}
    store = _read_answers(json_path, {"version": man["version"], "answers": {}, "conflicts": [], "rejected": []})
    need_asr = [a for a in answers if a.get("audio") and not a.get("text")]
    if need_asr:
        heard = recognize_files([a["audio"] for a in need_asr])
        for a in need_asr:
            a["text"] = heard.get(str(a["audio"]), "")
            a["heard"] = True
    rep = {"accepted": [], "rejected": [], "conflicts": [], "free": []}
    applied = _applied_map(store)
    for a in answers:
        aid = a.get("id")
        it = by_id.get(aid)
        if not it:
            rep["rejected"].append({"id": aid, "why": "нет в пакете"})
            continue
        if a.get("version") != man["version"]:
            rej = {"id": aid, "why": "ответ на прежнюю версию вопросов", "version": a.get("version")}
            rep["rejected"].append(rej)
            store.setdefault("rejected", []).append({**rej, "source": source, "ts": a.get("ts") or _now()})
            continue
        stale = rev_refusal(a.get("rev"), it)
        if stale:
            # сверка по паре (id, rev): ответ на заменённую редакцию не ложится на новый вопрос
            rej = {"id": aid, "why": stale, "version": a.get("version"), "rev": a.get("rev")}
            rep["rejected"].append(rej)
            store.setdefault("rejected", []).append({**rej, "source": source, "ts": a.get("ts") or _now()})
            continue
        if a.get("played") is True:
            # страница (ноутбук или облако) проиграла весь отрезок места: ему доверяем, как самому ответу (10.5)
            _note_heard(store, man, it)
        ans = {"id": aid, "version": a["version"], "source": source, "ts": a.get("ts") or _now()}
        if card_rev(it) != 1:
            ans["rev"] = card_rev(it)        # ответ без rev — к первой редакции (answer_is_current)
        ans.update(actor_kind=context["actor_kind"], author_ref=context["author_ref"],
                   initiated_by=context["initiated_by"])
        if it.get("diagnostic_id"):
            ans["diagnostic_id"] = it["diagnostic_id"]
        if isinstance(a.get("text"), str):          # пометки сомнения ⟦…⟧ из скопированной стенограммы
            a["text"] = a["text"].replace("⟦", "").replace("⟧", "")
        for k in ("text", "audio", "heard", "by"):
            if a.get(k) is not None:
                ans[k] = a[k]
        note = a.get("human_note")
        if isinstance(note, str) and note.strip() and "seen_fp" in it:
            # примечание — только на карточке противоречия (В-3); ответом оно не разбирается
            ans["human_note"] = note.strip()[:2000]
        if a.get("kind") == "keep":
            # «Не отменять»: вместо подготовленной отмены (или ждущего ответа) снова сохраняется применённый
            # ответ — целиком, из копии, которую хранит заменивший его ответ (время, источник, услышанное).
            previous = applied.get(aid)
            why = ("нет применённого ответа, к которому можно вернуться" if previous is None else
                   "есть более поздний ответ" if _newer(store["answers"].get(aid), ans) else None)
            if why:
                rep["rejected"].append({"id": aid, "why": why})
                _reject_keep(store, ans, why)
                continue
            kept = (store["answers"].get(aid) or {}).get("applied_answer")
            if kept and _sig(kept) == previous:
                # keep_request — по какому запросу ответ возвращён: страница сверяет с ним свой запрос.
                store["answers"][aid] = dict(copy.deepcopy(kept), keep_request={"ts": ans["ts"], "source": source})
                rep["accepted"].append({"id": aid, "kind": kept.get("kind"), "answer": _desc(kept, it),
                                        "restored": True})
                continue
            # Исключение для пакетов, записанных до появления копии: ответ собирается по подписи,
            # с отметкой restored и временем возврата (прежнее время неизвестно).
            kind, option, text = (list(previous) + [None, None, None])[:3]
            ans.pop("text", None)
            ans.update(kind=kind, restored=True, keep_request={"ts": ans["ts"], "source": source})
            if option is not None:
                ans["option"] = option
            if text is not None:
                ans["text"] = text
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
            hit = [n for n, o in enumerate(it["options"]) if " ".join(_norm(o["label"])) == t and t]
            ans.update({"kind": "option", "option": hit[0]} if hit else {"kind": "free"})
        if ans["kind"] == "option" and not 0 <= ans["option"] < len(it["options"]):
            rep["rejected"].append({"id": aid, "why": "нет такого варианта"})
            continue
        if ans["kind"] == "repeat":
            # К-12: просьба повторить вопрос — не ответ: не сохраняется и с текстом (голос, облако), применённый
            # ответ остаётся
            rep["accepted"].append({"id": aid, "kind": "repeat", "stored": False, "note": REPEAT_NOT_STORED})
            continue
        if ans["kind"] in ("repeat", "skip") and not ans.get("text"):
            rep["accepted"].append({"id": aid, "kind": ans["kind"], "stored": False})
            continue
        if ans["kind"] in ("repeat", "skip") and over_applied(ans, applied.get(aid)) == "kept_previous":
            # Пропуск не заменяет применённый ответ: иначе «Применить» сняло бы прежнюю правку.
            rep["accepted"].append({"id": aid, "kind": ans["kind"], "stored": False,
                                    "note": "пропуск не меняет применённый ответ — он остаётся"})
            continue
        old = store["answers"].get(aid)
        if old and not answer_is_current(old, it):
            old = None                     # ответ прежней редакции, оставшийся после сбоя замены, — не соперник
        # Ответ человека на ноутбуке (страница, trusted_actor="human") — его действие над тем, что он видит.
        # Он снимает расхождение места (К-11) там, где действительно записан, и не создаёт новое, если заменяет уже
        # применённый ответ: применение страница показала (узкий вариант Ф-К-4). Ответ поверх неприменённого
        # ответа облака расхождение записывает: страница могла не успеть его показать.
        local_human = source == "local" and trusted_actor == "human"
        conflict = None
        replaces_applied = local_human and old is not None and _sig(old) == applied.get(aid)
        if old and old.get("source") != source and not _same(old, ans) and not replaces_applied:
            conflict = {"id": aid, "was": old, "now": ans}
            rep["conflicts"].append({"id": aid, "was": _desc(old, it), "now": _desc(ans, it)})
        if _newer(old, ans):
            if conflict:
                store.setdefault("conflicts", []).append(conflict)
            continue
        if old and over_applied(ans, applied.get(aid)) not in (None, "applied"):
            # Ответ поверх применённого хранит копию применённого ответа целиком: по «Не отменять» он
            # возвращается как был. Копия переносится и через цепочку ждущих ответов.
            kept = old if _sig(old) == applied.get(aid) else old.get("applied_answer")
            if kept and _sig(kept) == applied.get(aid):
                ans["applied_answer"] = {k: copy.deepcopy(v) for k, v in kept.items()
                                         if k not in ("applied_answer", "keep_request")}
        store["answers"][aid] = ans
        if local_human and store.get("conflicts"):
            store["conflicts"] = [c for c in store["conflicts"] if c.get("id") != aid]
        if conflict:
            store.setdefault("conflicts", []).append(conflict)
        rep["accepted"].append({"id": aid, "kind": ans["kind"], "answer": _desc(ans, it)})
        if ans["kind"] == "free":
            rep["free"].append({"id": aid, "text": ans.get("text")})
    _write_answers(json_path, store)
    rep["answered"] = len(store["answers"])
    rep["total"] = len(man["items"])
    return rep


def _desc(a, it):
    k = a.get("kind")
    if k in ("option", "recommended") and a.get("option") is not None:
        return f"{a['option'] + 1}: {it['options'][a['option']]['label']}"
    return {"human": "оставить человеку", "skip": "пропущено", "revert": "ответ отменён",
            "free": f"свой ответ: {a.get('text')}"}.get(k, k)


def _sig(a):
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
            if d.get("listened") and "listen_fp" in it:
                # кнопка паузы (6б): годна, пока слова её интервала те же, что при сборке пакета
                gap = T.gap_interval(places.get(aid) or {})
                if not gap or T.listening_fingerprint(T.words_in_interval(data, *gap)) != it["listen_fp"]:
                    rep.setdefault("source_conflict", LISTEN_STALE)
                    rep["source_conflict_ids"].append(aid)
                    rep.setdefault("source_conflict_why", {})[aid] = LISTEN_STALE
                    continue
            elif d.get("listened") and card_source_revision(it, man) != data.get("source_revision"):
                rep.setdefault("source_conflict", "стенограмма изменилась после создания карточек; пересоберите пакет")
                rep["source_conflict_ids"].append(aid)
                continue
            if d.get("listened") and not place_heard(store, man, it):
                # раздел 10: «Я прослушал» принимается, только если весь отрезок места хотя бы раз проигран
                rep.setdefault("not_heard", []).append(aid)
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
        target = own | set(planned.get(aid) or [])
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
    """Запоминает исходы применения без копии текста ответа.

    outcomes {id: исход}: «applied» отмечает ответ применённым (подпись ставится только после успеха),
    «reverted» снимает отметку и снимок только у ответа «отменить»; «replaced» (К-В3) — у ответа любого вида:
    прежний ответ места снят по снимку, новый применяется следом как обычный. Остальные исходы пишут в журнал
    попытку применения — один раз на ответ: повторный запуск с тем же исходом событий не дописывает.
    Без outcomes (прежний вызов) ответы из ids отмечаются по своему виду."""
    store = _read_answers(json_path, {"answers": {}})
    man = manifest(json_path) or {}
    manifest_items = {it.get("id"): it for it in man.get("items") or []}
    m = _applied_map(store)
    answers = store.get("answers") or {}
    if outcomes is None:
        outcomes = {aid: "reverted" if a.get("kind") == "revert" else "applied"
                    for aid, a in answers.items() if (ids is None or aid in ids) and a.get("kind") != "skip"}
    changes = []
    for aid, outcome in outcomes.items():
        a = answers.get(aid)
        if not a or (ids is not None and outcome in ("applied", "reverted") and aid not in ids):
            continue
        if outcome == "reverted" and a.get("kind") == "revert":
            m.pop(aid, None)
            store.setdefault("undo_snapshots", {}).pop(aid, None)
            changes.append((aid, "reverted"))
        elif outcome == "replaced" and aid in m:
            m.pop(aid, None)
            store.setdefault("undo_snapshots", {}).pop(aid, None)
            a.pop("applied_answer", None)         # копия прежнего ответа для «Вернуть как было» больше не нужна
            changes.append((aid, "replaced"))
        elif outcome == "applied" and a.get("kind") not in ("skip", "repeat", "revert"):
            m[aid] = _sig(a)
            if snapshots and aid in snapshots:
                store.setdefault("undo_snapshots", {})[aid] = snapshots[aid]
            else:
                store.setdefault("undo_snapshots", {}).pop(aid, None)
            changes.append((aid, "applied"))
    store["applied_answers"] = m
    if changes:
        store["applied_at"] = _now()
    events = store.setdefault("application_events", [])
    first_new_event = len(events)

    def event(aid, action, outcome):
        answer = answers.get(aid) or {}
        item = manifest_items.get(aid) or {}
        return {"id": aid, "version": answer.get("version") or man.get("version"),
                "diagnostic_id": answer.get("diagnostic_id") or item.get("diagnostic_id"),
                "answer_source": answer.get("source"), "answer_ts": answer.get("ts"),
                "answer_sig_sha256": _sig_hash(answer), "action": action, "outcome": outcome, "at": _now()}

    for aid, outcome in outcomes.items():
        if outcome in _QUIET_OUTCOMES or aid not in answers:
            continue
        last = _answer_event(events, aid, answers[aid])
        if last is not None and last.get("outcome") == outcome:
            continue                      # тот же исход того же ответа уже в журнале
        events.append(event(aid, "apply_attempt", outcome))
    for aid, outcome in changes:
        events.append(event(aid, outcome, outcome))
    import recordings
    draft = recordings.answer_draft_for(json_path)
    if draft is not None:
        for row in events[first_new_event:]:
            row["context"] = copy.deepcopy(draft["context"])
    if len(events) > MAX_INTERACTION_EVENTS:
        removed = len(events) - MAX_INTERACTION_EVENTS
        del events[:removed]
        store["application_events_dropped"] = store.get("application_events_dropped", 0) + removed
    _write_answers(json_path, store)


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
            text = undo_unavailable_text(answer, applied.get(aid), man, cards.get(aid))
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
    return out


def undo_unavailable_text(answer, applied_sig, man, card):
    """Строка под внесённым ответом без снимка для отмены (В-1): перенесённый из старых данных или нет.
    Внесённый ответ — сам answer или его копия applied_answer (ответ поверх внесённого); без копии в
    перенесённом пакете ответ считается перенесённым."""
    kept = answer if _sig(answer) == applied_sig else answer.get("applied_answer")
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
    before = store.get("outcome_details") or {}
    kept = dict(before)
    for aid, (ts, source, rows) in details.items():
        rows = [x for x in rows or [] if x]
        if rows:
            kept[aid] = {"ts": ts, "source": source, "detail": rows}
            cause = detail_cause(rows)
            if cause:
                kept[aid]["cause"] = cause      # Э292-1, T295-4: облако уточнений не получает, код — да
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


applied_map = _applied_map
describe_answer = _desc
last_place_event = _last_place_event
answer_signature = _sig
