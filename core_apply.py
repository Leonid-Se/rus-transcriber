"""Применение сохранённых ответов к стенограмме и обновление карточек."""
import copy
import json


class CoreError(Exception):
    """Ошибка, текст которой можно показать человеку как есть."""


def _merge_free_reports(parts):
    """Свести отчёты по свободным ответам одного вызова, сохранив причины по каждой карточке."""
    if not parts:
        return {}
    merged = dict(parts[0])
    for key in ("successful_ids", "not_found", "cards", "conflicts", "left_to_human",
                "proposed_delete", "vocab_suggestions", "hints", "notes_written"):
        merged[key] = [x for part in parts for x in part.get(key) or []]
    for key in ("closed_via", "failed", "conspects"):
        merged[key] = {k: v for part in parts for k, v in (part.get(key) or {}).items()}
    merged["counts"] = {k: sum((part.get("counts") or {}).get(k, 0) for part in parts)
                        for k in ("relabel", "replace", "insert")}
    return merged


# Метки мест изменились, пока собирался черновик «Применить» (план Р, OR-1): транзакция отказывает, сборка — заново.
LABELS_CHANGED = "review answers changed while applying"
APPLY_RETRIES = 3
ANSWERS_CHANGING = "Ответы меняются прямо сейчас — нажмите «Применить» ещё раз"


def apply_answers(jp, md, *, actor="human", seen=None, user_id=None):
    """Применить ответы к указанной паре файлов готовой задачи.

    После применения (и после фиксации в sqlite) карточки ответов с исходом applied_open получают новую
    редакцию (PR 13б): ответ применён, место осталось открытым — следующий вопрос человеку. Замена идёт
    после применения, когда его замки отпущены: `review_pack.upsert_cards` сам берёт операцию документа и
    замок ответов пакета — без вложения.

    Применение держит `conspect.write_lock`. При записи сверяются ожидаемые ревизии, чтобы изменения из другой
    операции сохранились. Проигравшая операция получает `storage.Conflict`.

    actor — вид автора решения (план Р, SV-6): страница и rt — human, MCP — model. user_id — участник, нажавший
    «Применить» на странице (Р4, А1); без него автор-человек — пользователь установки (rt).
    seen {rN: метка} — метки мест, которые видел вход: место с другой меткой не применяется. Пока собирается
    черновик, ответ может прийти: тогда запись отказывает и черновик собирается заново, до APPLY_RETRIES раз."""
    import storage
    for _ in range(APPLY_RETRIES):
        try:
            report = _apply_once(jp, md, actor=actor, seen=seen, user_id=user_id)
            break
        except storage.Conflict as ex:
            if str(ex) != LABELS_CHANGED:
                raise
    else:
        raise CoreError(ANSWERS_CHANGING)
    return _replace_open_cards(jp, report)


def _card_errors():
    """Сбои постановки карточки в открытый пакет после записи стенограммы (PR 13б): не отменяют записанное,
    а попадают в отчёт (`cards_not_replaced`). storage.Conflict — запись сменилась между фиксацией и заменой."""
    import storage
    return OSError, RuntimeError, ValueError, storage.StorageError


def _replace_open_cards(jp, report):
    """Новая редакция карточек с исходом applied_open. Сбой замены не отменяет применённые ответы: он в
    отчёте (`cards_not_replaced`), и следующее «Применить» снова даёт этому ответу applied_open и замену."""
    import review_pack
    import transcript
    outcomes = report.get("outcomes") or []
    # слова места противоречия изменились после показа: карточка — новая редакция с текущими словами
    stale = [row["id"] for row in outcomes if row.get("outcome") == "source_conflict"]
    if stale:
        places = {i.get("id"): i for i in transcript.load(jp).get("review") or []}
        stale = [aid for aid in stale if transcript.contradiction_pending(places.get(aid) or {})]
        try:
            cards = review_pack.contradiction_cards(jp, stale, why="слова изменились после показа")
            report["replaced_cards"] = [aid for aid, state in cards.items() if state == "updated"]
        except _card_errors() as ex:
            report["cards_not_replaced"] = [{"id": aid, "why": str(ex)} for aid in stale]
    ids = [row["id"] for row in outcomes if row.get("outcome") == "applied_open"]
    # К-15: прежняя замена не состоялась, а человек уже ответил на старую редакцию — ответ ждёт поверх
    # применённого. Отбор без замка — с запасом; под замком ответов upsert_cards перепроверяет условие.
    due = [aid for aid in review_pack.open_after_answer_ids(review_pack.answers_state(jp)) if aid not in ids]
    ids += due
    if not ids:
        return report
    try:
        replaced = review_pack.open_after_answer_cards(jp, ids, due=due, report=report)
    except _card_errors() as ex:
        report["cards_not_replaced"] = (report.get("cards_not_replaced") or []) + \
            [{"id": aid, "why": str(ex)} for aid in ids]
        return report
    report["replaced_cards"] = (report.get("replaced_cards") or []) + replaced
    return report


REFRESH_OUTCOMES = ("apply_conflict", "not_found", "source_conflict")


def refresh_unapplicable_cards(jp, report):
    """Н-9, PR В (слово владельца 28.11: «появится новая по тому же месту», «Номер тот же»): ответ не вписался,
    потому что слова места изменились или место не нашлось (`review_pack.APPEND_REFRESH`), — карточка того же
    места сразу получает новую редакцию с нынешними словами, как при дособирании пакета (В-6), без агента.
    Ответы, не вписанные из-за ответа другой карточки на те же слова (blocked_preflight), не трогаются: слова
    места не менялись, решает человек; not_applied и listen_mismatch — тоже (слова те же, ответ человека остаётся).
    Вопрос по нынешним словам тот же (место решил сам человек своей правкой) — карточка и ответ не меняются.
    Зовёт страница после «Применить» (review_page, api/apply): агент, применяя ответы, дособирает карточки сам.
    Только хранение в базе; сбой — в отчёте, применённое не отменяется. -> report."""
    import review_pack
    outcomes = report.get("outcomes") or []
    ids = [row["id"] for row in outcomes if row.get("outcome") in REFRESH_OUTCOMES]
    if not ids:
        return report
    try:
        items = {it.get("id"): it for it in (review_pack.manifest(jp) or {}).get("items") or []}
        cards = [{**{k: items[aid].get(k) for k in ("question", "options", "recommended", "answer_mode", "note",
                                                    "overlap_card")
                     if items[aid].get(k) is not None}, "id": aid} for aid in ids if aid in items]
        rep = review_pack.append_cards(jp, cards, actor="system", only=set(ids))   # T257-1: только эти места
    except _card_errors() as ex:
        report["cards_not_replaced"] = (report.get("cards_not_replaced") or []) + \
            [{"id": aid, "why": str(ex)} for aid in ids]
        return report
    if rep:
        report["refreshed_cards"] = [row["id"] for row in rep.get("replaced") or []]
    return report


def _place_labels(state):
    """{rN: place_seq} всех мест пакета по состоянию — метки, взятые при сборке черновика (OR-1)."""
    return {aid: place["place_seq"] for aid, place in (state.get("places") or {}).items()}


def _apply_once(jp, md, *, actor="human", seen=None, user_id=None):
    import conspect
    import storage
    import recordings
    import review_answers
    import review_pack
    store, binding = recordings.open_for_document(jp)
    try:
        with conspect.write_lock(jp):
            import transcript
            initial = recordings.load_recording(store, binding["recording_id"])
            # то же соединение, без второго; место, чья метка изменилась после просмотра, не входит (OR-1)
            state = review_answers.pack_state(store, binding["recording_id"], seen=seen)
            expected = state["_expected_versions"]
            context = recordings.operation_context(store, actor, user_id)
            manifest = state.get("manifest") or {}
            labels = _place_labels(state)
            source = _answer_source_snapshot(store, binding["recording_id"], manifest)
            sources = _answer_item_sources(store, binding["recording_id"], manifest)
            guard = _answer_revision_conflicts(initial, manifest, state, source, sources=sources)
            # S24: у записи из переноса старых файлов ответ на место с неверной привязкой не вносится — оно
            # уходит человеку. Сверка — по ревизии переноса (она не меняется), поэтому verify_guard ниже
            # пересверяет только guard.
            anchors = _legacy_anchor_conflicts(store, binding["recording_id"], initial, manifest, state)
            with recordings.answer_draft(jp, initial, state, context) as draft:
                draft["revision_conflicts"] = {**anchors, **guard}
                report = _apply_locked(jp, md)
                candidate = recordings.merge_answer_draft(draft["data"], draft["state"])
                decisions = draft["state"].get("_new_decisions") or None
            names = {u["user_id"]: u["display_name"] for u in store.list_users()}
            _skipped_places(report, state, labels, names)
            if candidate == initial and not decisions:
                return _answers_synced(store, binding["recording_id"], jp, report)
            def verify_guard(transaction_store):
                head = recordings.recording_head(transaction_store, binding["recording_id"])
                if head is None or dict(head) != expected:
                    raise storage.Conflict("recording changed while applying answers")
                current = transaction_store.get_revision(
                    binding["recording_id"], "transcript", expected["source_revision"])["payload"]
                original = _answer_source_snapshot(transaction_store, binding["recording_id"], manifest)
                originals = _answer_item_sources(transaction_store, binding["recording_id"], manifest)
                if _answer_revision_conflicts(current, manifest, state, original, sources=originals) != guard:
                    raise storage.Conflict("answer source changed while applying answers")
                rows = transaction_store.review_answer_rows(binding["recording_id"])
                if any(review_pack.place_seq(rows, item) != labels.get(item.get("id"))
                       for item in manifest.get("items") or []):
                    raise storage.Conflict(LABELS_CHANGED)     # пришёл ответ, пока собирался черновик (OR-1)

            try:
                result = recordings.commit_recording_data(
                    store, binding["recording_id"], candidate, expected,
                    context=context, precommit=verify_guard, decisions=decisions)
            except storage.Conflict as ex:
                if str(ex) == storage.REVIEW_ROWS_CHANGED:
                    raise storage.Conflict(LABELS_CHANGED) from ex
                raise
            if result.get("unchanged"):     # commit ничего не записал: как при candidate == initial
                return _answers_synced(store, binding["recording_id"], jp, report)
            completed = recordings.materialize_recording(store, binding["recording_id"])
            _require_answers_written(store, binding["recording_id"], result["document_revision"], completed)
            return _answers_refreshed(store, binding["recording_id"], jp, report)
    finally:
        store.close()


def _skipped_places(report, state, labels, names=None):
    """Места, которые «Применить» пропустило по исходу (расхождение, ждёт подтверждения, метка изменилась после
    просмотра) — в отчёт строкой с номером и причиной (SV-3: выводится из того же чтения, что черновик). У места,
    где после просмотра пришёл ответ, причина называет автора самого нового ответа места (names — участники)."""
    import review_answers
    import review_pack
    numbers = review_pack.card_order(state.get("manifest"))
    uids = {it["id"]: it.get("place_uid") for it in (state.get("manifest") or {}).get("items") or []}
    rows = []
    for aid, place in sorted((state.get("places") or {}).items(), key=lambda pair: numbers.get(pair[0]) or 0):
        outcome = ("place_changed" if aid in (state.get("_skip") or ()) and place["state"] == review_pack.PLACE_READY
                   else "diverged" if place["state"] == review_pack.PLACE_DIVERGED
                   else "waiting_confirmation" if place["state"] == review_pack.PLACE_WAITING else None)
        if outcome:
            why = review_pack.OUTCOME_REASONS[outcome]
            if outcome == "place_changed":
                newest = max((r for r in state.get("_answer_rows") or [] if r["place_uid"] == uids.get(aid)),
                             key=lambda r: r["seq"], default=None)
                why = review_answers.PLACE_CHANGED_WHY.format(
                    who=review_answers.author_label(newest, names) if newest else "другого участника")
            rows.append({"id": aid, "card": numbers.get(aid), "outcome": outcome, "why": why})
    if rows:
        report["skipped_places"] = rows
        report["outcomes"] = sorted((report.get("outcomes") or []) + rows,
                                    key=lambda row: (row.get("card") or 0, row["id"]))
    return report


def _answers_synced(store, recording_id, jp, report):
    """Записывать нечего: довести текущую ревизию документа, если она ещё не записана на диск."""
    import recordings
    latest = recordings.document_binding(store, recording_id)
    if recordings.document_sync_state(store, recording_id, latest["document_revision"]) != "synced":
        completed = recordings.materialize_recording(store, recording_id)
        _require_answers_written(store, recording_id, latest["document_revision"], completed)
    return _answers_refreshed(store, recording_id, jp, report)


def _require_answers_written(store, recording_id, revision, completed):
    """Ответы уже в базе; если файлы не дописаны, исход словами (тип CoreError, как у прежнего отказа)."""
    import documents
    failure = documents.unsynced(store, recording_id, revision, completed)
    if failure is not None:
        raise CoreError(str(failure)) from failure


def _answers_refreshed(store, recording_id, jp, report):
    import recordings
    report["document_sync"] = "synced"
    try:
        report["conspects"] = recordings.refresh_conspects(store, recording_id, jp)
    except Exception as ex:
        raise CoreError(f"Ответы сохранены, но конспекты не обновлены: {ex}") from ex
    return report


def _answer_source_snapshot(store, recording_id, manifest):
    import review_pack
    return review_pack.source_snapshot(store, recording_id, manifest.get("source_revision"))


def _answer_item_sources(store, recording_id, manifest):
    """{ревизия: стенограмма} для карточек, заменённых или дописанных по другой ревизии (upsert_cards)."""
    import review_pack
    return review_pack.item_sources(store, recording_id, manifest, snapshot=lambda revision: _answer_source_snapshot(
        store, recording_id, {"source_revision": revision}))


def _legacy_anchor_conflicts(store, recording_id, data, manifest, state):
    """S24: {id карточки: причина} — ответ лёг бы не на те слова места, перенесённого из старых файлов.
    Ответы на нынешнюю редакцию карточки, ещё не внесённые, в том числе новый ответ поверх внесённого (К-В3: прежний
    снимается, новый ложится на те же слова, O265-1). Ответ, не меняющий слов («Оставить человеку», пропуск), не
    проверяется (O265-6) — как решение агента status human. Внесённый ответ проверяется, если человек подтверждает
    его после отметки «проверьте» (К-23, confirms_check): подтверждение закрыло бы место на чужих словах (T265c-1)."""
    import legacy_anchors
    import review_answers
    import review_pack
    applied = review_answers.applied_map(state)
    answers = state.get("answers") or {}
    events = state.get("application_events") or []
    items = {}
    for item in manifest.get("items") or []:
        aid = item.get("id") if isinstance(item, dict) else None
        answer = answers.get(aid)
        if (aid is None or not review_pack.answer_is_current(answer, item)
                or (applied.get(aid) == review_answers.answer_signature(answer) and not review_pack.confirms_check(answer, events))
                or not review_pack.answer_touches_words(answer, item)):
            continue
        items[aid] = item
    return legacy_anchors.card_conflicts(legacy_anchors.migration_mismatches(store, recording_id), data, items)


def _answer_revision_conflicts(current, manifest, state, source, *, sources=None):
    """Проверка карточек перед «Применить» — review_pack.answer_revision_conflicts (общая с «Предпросмотром»)."""
    import review_pack
    return review_pack.answer_revision_conflicts(current, manifest, state, source, sources=sources)


def _apply_locked(jp, md, revision_conflicts=None):
    import review_answers
    import review_pack as P
    import transcript
    import recordings
    draft = recordings.answer_draft_for(jp)
    if draft is None:
        raise CoreError("Ответы можно применять только внутри черновика ответов (по замку записи); "
                        "вызов вне черновика не поддерживается")
    if revision_conflicts is None:
        revision_conflicts = draft.get("revision_conflicts")
    revision_conflicts = dict(revision_conflicts or {})
    import freeform
    # «Не отменять» (план Р, 2.2): решение kept по строке keep — применённый ответ остаётся
    kept_places = P.mark_kept(jp)
    state_before = P.answers_state(jp, {"answers": {}})
    applied_before = review_answers.applied_map(state_before)
    # Расходящиеся ответы места (бывший К-23) «Применить» пропускает целиком (раздел 3): их нет в answers.
    decisions, rep = P.decisions(jp)
    free = P.free_answers(jp)
    # К-В3: свой текст поверх применённого — только вместе со снятием прежнего (replace), иначе правка легла бы
    # поверх прежней; отрицание прежний не трогает
    free = {aid: answer for aid, answer in free.items() if aid not in applied_before or aid in rep["replace"]
            or freeform.negative_answer(answer.get("text"))}
    items = {item["id"]: item for item in (P.manifest(jp) or {}).get("items") or []}
    already_applied = review_answers.applied_map(draft["state"])
    now = transcript.load(jp)
    places = {r.get("id"): r for r in now.get("review") or []}
    for aid, answer in free.items():
        # К-В3: свой текст, заменяющий применённый ответ, проверяется тоже — до снятия прежнего
        if (aid in already_applied and aid not in rep["replace"]) or aid in (revision_conflicts or {}):
            continue
        if P.free_outside_card(jp, md, items.get(aid), places.get(aid) or {}, now, aid, answer,
                               replacing=aid in rep["replace"]):
            revision_conflicts[aid] = P.FREE_OUTSIDE
    requested_ids = {d.get("id") for d in decisions if d.get("id")} | set(free)
    preflight = P.preflight_answers(jp, md, decisions, free)
    revision_conflicts = revision_conflicts or {}
    blocked = {aid for conflict in preflight for aid in conflict["cards"]} | set(revision_conflicts)
    blocked_free = {aid: answer for aid, answer in free.items() if aid in blocked}
    decisions = [d for d in decisions if d.get("id") not in blocked]
    free = {aid: answer for aid, answer in free.items() if aid not in blocked}
    if revision_conflicts:
        rep["revision_conflicts"] = [{"id": aid, "why": why} for aid, why in revision_conflicts.items()]
    if preflight:
        rep["preflight_conflicts"] = preflight
        rep["human"] = list(dict.fromkeys((rep.get("human") or []) + sorted(blocked)))
        rep["changed"] = [aid for aid in rep.get("changed") or [] if aid not in blocked]
    # Отменяется только ответ «отменить»: замены применённого ответа другим до полной замены нет.
    undo = [d for d in decisions if "_undo_snapshot" in d]
    decisions = [d for d in decisions if "_undo_snapshot" not in d]
    undone, undo_failed = [], set()
    for d in undo:
        result = transcript.undo_answer(jp, md, d["id"], d["_undo_snapshot"])
        if result.get("reverted"):
            undone.append(d["id"])
            rep["reverted"].append(d["id"])
            P.mark_applied(jp, {d["id"]}, outcomes={d["id"]: "reverted"})
        else:
            if d["_undo_snapshot"] and str(result.get("conflict", "")).startswith("нет снимка или после ответа"):
                result["why"] = P.UNDO_LATER_EDIT      # К-18: снимок есть, стенограмма менялась после ответа
            rep.setdefault("undo_conflicts", []).append(result)
            undo_failed.add(d["id"])
    snapshots, report = {}, {}
    snapshot_bytes = 0
    free_items = []
    if blocked_free:
        free_items.append({"conflicts": preflight,
                           "left_to_human": [{"id": aid, "why": revision_conflicts.get(
                                               aid, "конфликт с другой карточкой до применения"),
                                               "answer": answer.get("text")} for aid, answer in blocked_free.items()]})

    def remember_snapshot(aid, before, after):
        nonlocal snapshot_bytes
        snapshot = transcript.answer_snapshot(before, after)
        size = len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8"))
        # Даже компактные снимки крупных изменений могут быть большими.
        # Ответ без снимка останется применённым, но его
        # автоматическая отмена будет недоступна и об этом сообщается.
        if snapshot_bytes + size > 16 * 1024 * 1024:
            rep.setdefault("undo_unavailable", []).append(aid)
            return
        snapshots[aid] = snapshot
        snapshot_bytes += size

    def apply_decision(decision):
        """Один ответ-вариант: применить, снять снимок, отметить. -> внесён ли."""
        before = transcript.load(jp)
        after, result = transcript.apply_review(jp, md, [decision], by="human")
        for key, value in result.items():
            if isinstance(value, list) and key != "vocab_suggestions":
                report.setdefault(key, []).extend(value)
            elif key in ("applied", "kept", "human"):
                report[key] = report.get(key, 0) + value
            else:
                report[key] = value
        aid = decision.get("id")
        if aid in result.get("successful_ids", []) and decision.get("confirm_applied"):
            # подтверждение человека (К-23): слова те же, снимок прежний — отмена вернёт место к состоянию
            # до применённого ответа, а не к состоянию после него; отпечаток «после» — с подтверждением
            kept = transcript.confirm_snapshot(
                (P.answers_state(jp, {"answers": {}}).get("undo_snapshots") or {}).get(aid), before, after)
            if kept is not None:
                snapshots[aid] = kept
            P.mark_applied(jp, {aid}, snapshots={aid: kept} if kept is not None else None,
                           outcomes={aid: "applied"})
        elif aid in result.get("successful_ids", []):
            # Ответ, применённый с отметкой «проверить человеку» (human_after, К-23), тоже учитывается как
            # применённый: подпись и снимок отмены ставятся, исход — applied_check.
            remember_snapshot(aid, before, after)
            # Без снимка ответ всё равно применён: отметка ставится, отмена сообщит, что снимка нет.
            P.mark_applied(jp, {aid}, snapshots={aid: snapshots[aid]} if aid in snapshots else None,
                           outcomes={aid: "applied"})
        return aid in result.get("successful_ids", [])

    def apply_free_one(aid):
        """Один свой ответ: применить, снять снимок, отметить. -> внесён ли."""
        before = transcript.load(jp)
        part = P.apply_free(jp, md, {aid: free[aid]})
        free_items.append(part)
        if aid in part.get("successful_ids", []):
            remember_snapshot(aid, before, transcript.load(jp))
            P.mark_applied(jp, {aid}, snapshots={aid: snapshots[aid]} if aid in snapshots else None,
                           outcomes={aid: "applied"})
            return True
        return False

    # К-В3: новый ответ поверх применённого со снимком заменяет его — прежний снимается по снимку и сразу, до
    # остальных ответов, вносится новый (пара для каждой карточки). Отказ снятия: прежний на месте, новый ждёт.
    # К-В4 (решение владельца 1А, 26.11): новый не внёсся — при хранении в базе черновик карточки возвращается к
    # состоянию до снятия: прежний ответ на месте, новый сохранён и ждёт.
    replaced, rolled_back, paired = [], [], set()
    numbers = P.card_order(P.manifest(jp))
    decision_of = {d.get("id"): d for d in decisions}
    for aid in [aid for aid in rep.get("replace") or [] if aid in decision_of or aid in free]:
        kept_draft = (copy.deepcopy(draft["data"]), copy.deepcopy(draft["state"]))
        result = transcript.undo_answer(jp, md, aid, (state_before.get("undo_snapshots") or {}).get(aid))
        if not result.get("reverted"):
            result["why"] = P.REPLACE_REFUSED.format(n=numbers.get(aid, "?"))
            rep.setdefault("undo_conflicts", []).append(result)
            undo_failed.add(aid)
            continue
        P.mark_applied(jp, {aid}, outcomes={aid: "replaced"})
        paired.add(aid)
        done = apply_decision(decision_of[aid]) if aid in decision_of else apply_free_one(aid)
        if not done and aid in (rep.get("human") or []):
            # «Оставить человеку» ничего не вносит, только статус места: замена состоялась, если место отдано ему
            place = next((r for r in transcript.load(jp).get("review") or [] if r.get("id") == aid), {})
            done = place.get("status") == "human"
        if done:
            replaced.append(aid)
        else:
            draft["data"], draft["state"] = kept_draft
            rolled_back.append(aid)
    decisions = [d for d in decisions if d.get("id") not in undo_failed]
    free = {aid: answer for aid, answer in free.items() if aid not in undo_failed}
    rep["replaced"] = replaced
    if rolled_back:
        rep["replace_rolled_back"] = rolled_back
    if decisions:
        state = transcript.load(jp)
        order = {it["id"]: it.get("t", 0) for it in state.get("review") or []}
        for decision in sorted(decisions, key=lambda d: -order.get(d.get("id"), 0)):
            if decision.get("id") not in paired:
                apply_decision(decision)
    if free:
        # Свободные ответы нередко затрагивают одни и те же слова. Применяем их
        # отдельно, чтобы у каждого успешного ответа был обратимый структурный
        # снимок; это снимает консервативный отказ от пакетной отмены.
        order = {it["id"]: it.get("t1", 0) for it in (P.manifest(jp) or {}).get("items") or []}
        for aid in sorted(free, key=lambda x: -order.get(x, 0)):
            if aid not in paired:
                apply_free_one(aid)
    if free_items:
        rep["free_text"] = _merge_free_reports(free_items)
    successful = set(report.get("successful_ids", []))
    successful.update(rep.get("free_text", {}).get("successful_ids", []))
    successful.difference_update(blocked)          # заблокированные preflight не применялись
    rep["applied_from_answers"] = sum(1 for d in decisions if d.get("id") in successful)
    snapshots = {aid: snapshot for aid, snapshot in snapshots.items() if aid in successful}
    successful.update(undone)
    apply_conflicts = {row.get("id") for row in report.get("conflicts") or [] if row.get("id")}
    free_report = rep.get("free_text") or {}
    free_conflicts = {aid for row in free_report.get("conflicts") or [] for aid in row.get("cards") or []}
    free_not_found = set(free_report.get("not_found") or [])
    pause_refused = set(report.get("pause_refused") or [])      # пропуск без кнопки паузы (6б)
    listen_mismatch = set(report.get("listen_mismatch") or [])  # кнопка прослушивания против слов (К-3/К-4)
    free_hints = set(free_report.get("hints") or [])             # короткий ответ — подсказка, место открыто
    outcomes = {}
    human_after = set(rep.get("human_after") or [])
    for aid in requested_ids:
        if aid in successful:
            checked = aid in human_after
            outcomes[aid] = "reverted" if aid in undone else "applied_check" if checked else "applied"
        elif aid in revision_conflicts:
            outcomes[aid] = "apply_conflict"
        elif aid in blocked:
            outcomes[aid] = "blocked_preflight"
        elif aid in undo_failed:
            outcomes[aid] = "undo_conflict"
        elif aid in (report.get("already_decided") or []):
            outcomes[aid] = "already_decided"
        elif aid in rep.get("human", []) or aid in human_after:
            # human_after без успеха — например, кнопка прослушивания: при расхождении ответов её не применяют
            outcomes[aid] = "left_for_human"
        elif aid in listen_mismatch:
            outcomes[aid] = "listen_mismatch"
        elif aid in pause_refused:
            outcomes[aid] = "pause_refused"
        elif aid in free_hints:
            outcomes[aid] = "hint"
        elif aid in apply_conflicts or aid in free_conflicts:
            outcomes[aid] = "apply_conflict"
        elif aid in free_not_found or aid in (report.get("not_found") or []):
            outcomes[aid] = "not_found"
        else:
            outcomes[aid] = "not_applied"
        if aid in free and freeform.negative_answer(free[aid].get("text")) and \
                outcomes[aid] in ("not_applied", "left_for_human", "not_found"):
            outcomes[aid] = ("kept_previous" if P.over_applied(free[aid], applied_before.get(aid)) == "kept_previous"
                             else "negative")
    # Исход есть у каждого сохранённого ответа пакета, а не только у тех, что применялись в этот раз.
    state_now = P.answers_state(jp, {"answers": {}})
    stored = state_now.get("answers") or {}
    events_now = state_now.get("application_events") or []
    # ответ прежней редакции карточки (остался после сбоя замены) не применялся и исхода не получает
    current_items = {item.get("id"): item for item in (P.manifest(jp) or {}).get("items") or []}
    stored = {aid: a for aid, a in stored.items() if P.answer_is_current(a, current_items.get(aid))}
    undo_conflict_ids = {row.get("id") for row in rep.get("undo_conflicts") or []}
    for aid in stored:
        if aid in rep.get("source_conflict_ids", []):
            outcomes[aid] = "source_conflict"
        elif aid in rep.get("not_heard", []):
            # раздел 10: кнопка «Я прослушал…», а весь отрезок места ни разу не проигран — ответ не применён
            outcomes[aid] = "not_heard"
        elif aid in outcomes:
            continue
        elif aid in rep.get("unchanged", []):
            # неизменившийся ответ сохраняет отметку «проверьте» (К-23), пока человек её не снимет: иначе
            # место human дало бы applied_open и замену карточки с потерей отмены
            last = review_answers.last_place_event(events_now, aid)
            outcomes[aid] = "applied_check" if (last or {}).get("outcome") == "applied_check" else "applied"
        elif aid in rep.get("kept_previous", []):
            outcomes[aid] = "kept_previous"
        elif aid in rep.get("pending_new", []):
            outcomes[aid] = "pending_new"
        elif aid in undo_conflict_ids:
            outcomes[aid] = "undo_conflict"
    # Итог — после всех ответов: ответ применён, а его место открыто (нужно прослушивание, или слова интервала
    # изменил другой ответ или правка) — исход applied_open, не applied (PR 7). Ответ остаётся применённым:
    # подпись и снимок для отмены не снимаются; повтор «Применить» такое место сам не закроет.
    places_now = {r.get("id"): r for r in transcript.load(jp).get("review") or []}
    for aid, outcome in outcomes.items():
        if outcome == "applied" and aid in places_now and transcript.place_unresolved(places_now[aid]):
            outcomes[aid] = "applied_open"
    failed_outcomes = {aid: outcome for aid, outcome in outcomes.items()
                       if outcome not in ("applied", "reverted")}
    if failed_outcomes:
        P.mark_applied(jp, set(), outcomes=failed_outcomes)
    # Оставшиеся (пропуск, отмена без применённого ответа, давняя отмена) — по сохранённому состоянию.
    states = P.answer_states(jp, outcome_details=False)
    for aid in stored:
        if aid not in outcomes:
            outcomes[aid] = states[aid]["state"]
    # Уточнения к исходу — то, что прежний отчёт показывал отдельными списками.
    details = {aid: [states[aid]["detail"]] if states[aid].get("detail") else [] for aid in stored}
    fresh = {aid: [] for aid in stored}      # уточнения этого «Применить» — их же видит карточка (К-22)

    undo_texts = set()        # строка «со страницы не отменить» (В-1) — по состоянию, в уточнениях не хранится

    def add_detail(aid, text):
        if aid in details and text and text not in details[aid]:
            details[aid].append(text)
            if text not in undo_texts:
                fresh[aid].append(text)

    for row in rep.get("undo_conflicts") or []:
        add_detail(row.get("id"), row.get("why") or row.get("conflict"))
    for aid in replaced:        # К-В3: строка этого «Применить» — в отчёте, под карточкой не хранится
        text = (P.REPLACED if outcomes.get(aid) in ("applied", "applied_open", "applied_check", "left_for_human")
                else P.REPLACED_NOT_APPLIED)
        undo_texts.add(text)
        add_detail(aid, text)
    for aid in rolled_back:     # К-В4 (Ф223-4): и в отчёте, и под карточкой — до нового ответа на ней
        add_detail(aid, P.REPLACE_ROLLED_BACK)
    for conflict in preflight or []:
        for aid in conflict.get("cards") or []:
            others = [states[x]["card"] or x for x in conflict["cards"] if x != aid and x in states]
            add_detail(aid, "с карточкой " + ", ".join(str(x) for x in others) if others else conflict.get("why"))
    for aid, why in revision_conflicts.items():
        if outcomes.get(aid) != "apply_conflict":
            continue        # КН-5: пропуск ничего не применял — уточнение о словах карточки ему ни к чему
        add_detail(aid, P.with_next_step(why, places_now.get(aid), (states.get(aid) or {}).get("card")))
    manifest_now = P.manifest(jp) or {}
    items_now = {item.get("id"): item for item in manifest_now.get("items") or []}
    for aid in stored:
        if outcomes[aid] == "applied_open":
            note = (places_now.get(aid) or {}).get("note") or ""
            add_detail(aid, "слова интервала изменились после ответа" if "нужна новая проверка" in note else
                       "ответ не исправил слова, в которых модели расходятся, или место требует прослушивания")
    for row in free_report.get("left_to_human") or []:
        add_detail(row.get("id"), row.get("why"))
    for aid, why in (free_report.get("failed") or {}).items():
        add_detail(aid, why)
    for row in report.get("conflicts") or []:
        add_detail(row.get("id"), row.get("why") or ("слово уже исправлено прежней правкой"
                                                      if row.get("kept_edits") else None))
    for aid in rep.get("source_conflict_ids") or []:
        add_detail(aid, (rep.get("source_conflict_why") or {}).get(aid) or rep.get("source_conflict"))
    # К-2: примечание на карточке противоречия записывается, только когда ответ применён
    noted = {aid for aid, a in stored.items() if a.get("human_note") and a.get("kind") != "skip"}
    written = set(report.get("notes_written") or []) | set(free_report.get("notes_written") or [])
    asked = {d.get("id") for d in decisions} | set(free) | set(blocked_free) | set(rep.get("source_conflict_ids") or [])
    rep["notes_not_written"] = sorted(aid for aid in noted & asked if aid not in written)
    for aid in rep["notes_not_written"]:
        add_detail(aid, P.NOTE_NOT_WRITTEN)

    for aid in rolled_back:     # К-В4: место не открыто — прежний ответ на месте; причины нового — без «открыто»
        details[aid] = [P.previous_kept_text(text) for text in details.get(aid) or []]
        fresh[aid] = [P.previous_kept_text(text) for text in fresh.get(aid) or []]

    def row(aid):
        out = {"id": aid, "card": states[aid]["card"], "outcome": outcomes[aid],
               "why": P.outcome_why(outcomes[aid], details[aid])}
        if aid in rolled_back:
            out["why"] = P.previous_kept_text(out["why"])
        if outcomes[aid] == "applied" and aid in (rep.get("undo_unavailable") or []):
            text = P.undo_unavailable_text(stored[aid], review_answers.answer_signature(stored[aid]), manifest_now, states[aid]["card"])
            undo_texts.add(text)
            add_detail(aid, text)
        extra = [text for text in details[aid] if text != out["why"]]
        if extra:
            out["detail"] = "; ".join(extra)
        return out

    rep["outcomes"] = [row(aid) for aid in sorted(stored, key=lambda x: (states[x]["card"] or 0, x))]
    if kept_places:
        rep["kept_answers"] = kept_places
    # уточнения — под карточку в черновике записи
    P.remember_outcome_details(jp, {aid: (stored[aid].get("ts"), stored[aid].get("source"),
                                          [text for text in fresh[aid] if text != P.OUTCOME_REASONS[outcomes[aid]]])
                                    for aid in stored})
    if undone or replaced:
        rep["voice_profile_warning"] = {
            "answer_ids": undone + replaced,
            "message": ("Если эта запись ранее пополнила голосовой профиль, её прежний вклад мог остаться. "
                        "Профиль не изменён: проверьте вклад и при необходимости отдельно подтвердите "
                        "его обновление или отзыв."),
        }
    return {**rep, "review": report}
