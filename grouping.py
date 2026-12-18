"""Чистые решения о голосах; извлечение отпечатков и сохранение остаются снаружи."""

import bisect
import re

import gender

SUPPORT_MIN = 0.5      # доля речи кластера, где кандидат должен быть лучшим отдельно


def _conflict(first, second, kind):
    """Известные и разные значения одного вида (пол, сторона канала) противоречат."""
    a, b = (kind or {}).get(first), (kind or {}).get(second)
    return bool(a) and bool(b) and a != b


def _disagree(name, label, profile_kind, cluster_kind):
    """Пол (или сторона) профиля и кластера известны и разные."""
    a, b = (profile_kind or {}).get(name), (cluster_kind or {}).get(label)
    return bool(a) and bool(b) and a != b


def match_scores(scores, minimum, margin, *, support=None, genders=None, cluster_genders=None,
                 sides=None, cluster_sides=None):
    """Сопоставить каждый кластер с профилем по заранее вычисленным сходствам.

    Имя даётся только при явной поддержке:
    - лучший кандидат не ниже minimum и отрывается от второго не меньше margin
      (близкие top-1/top-2 остаются «неизвестными»);
    - support: доля речи кластера, где кандидат был лучшим на отдельных отрезках,
      не ниже SUPPORT_MIN (средний вектор может подойти профилю случайно);
    - пол кластера не противоречит полу профиля, если оба известны;
    - сторона канала кластера не противоречит стороне профиля, если обе известны.
    """
    out = {}
    for label, candidates in scores.items():
        sims = sorted(((float(score), name) for name, score in candidates.items()), reverse=True)
        if not sims:
            continue
        best = sims[0]
        second = sims[1][0] if len(sims) > 1 else -1.0
        if best[0] < minimum or best[0] - second < margin:
            continue
        if support is not None and support.get(label, {}).get(best[1], 0.0) < SUPPORT_MIN:
            continue
        if _disagree(best[1], label, genders, cluster_genders):
            continue
        if _disagree(best[1], label, sides, cluster_sides):
            continue
        out[label] = (best[1], round(best[0], 3))
    return out


def turn_support(items):
    """Поддержка имени по отдельным отрезкам кластера, а не только по среднему вектору.

    items: [(метка, секунды, {имя: сходство})] по отрезкам записи.
    -> {метка: {имя: доля секунд, где имя было лучшим}}; при равных оценках имя
    выбирается так же, как в match_scores (по убыванию пары (оценка, имя)).
    """
    raw = {}
    for label, seconds, scores in items:
        if not scores or seconds <= 0:
            continue
        best = sorted(((float(v), n) for n, v in scores.items()), reverse=True)[0][1]
        bucket = raw.setdefault(label, {})
        bucket[best] = bucket.get(best, 0.0) + float(seconds)
    out = {}
    for label, bucket in raw.items():
        total = sum(bucket.values())
        out[label] = {name: value / total for name, value in bucket.items()} if total > 0 else {}
    return out


def consistent_matches(mapping, *, cluster_genders=None, cluster_sides=None):
    """Оставить одно имя на нескольких кластерах, только если они не противоречат друг другу.

    Несколько кластеров одного человека допустимы (pyannote иногда делит голос надвое),
    но при известном противоречии (пол или сторона канала) имя остаётся у сильнейшего
    кластера, остальные становятся неизвестными: сходство не доказывает, кто из них настоящий.
    """
    kept = {}
    for label, value in sorted(mapping.items(), key=lambda item: (-item[1][1], item[0])):
        name = value[0]
        same = [other for other, (kept_name, _) in kept.items() if kept_name == name]
        if any(_conflict(label, other, cluster_genders) or _conflict(label, other, cluster_sides)
               for other in same):
            continue
        kept[label] = value
    return {label: value for label, value in mapping.items() if label in kept}


def unanchored_labels(words, label_at, anchored, minimum, margin):
    """Метки без центра, где отпечаток не даёт явной поддержки имени.

    anchored — метки с центром (или уже опознанные). Слово кластера без центра
    получало бы имя участника по слабому сходству или при почти равных кандидатах.
    Явная поддержка (лучшее сходство не ниже minimum и отрыв не меньше margin)
    считается достаточной: прежняя подпись по отпечатку сохраняется (Т-1-Н1, №243).
    -> множество меток.
    """
    out = set()
    for word in words:
        label = label_at(word["s"])
        if label is None or label in anchored or word.get("spk") == label:
            continue
        best = max((word.get("sims") or {}).values(), default=0.0)
        gap = 1.0 if word.get("margin_unmeasured") else word.get("margin", 1.0)
        if best < minimum or gap < margin:
            out.add(label)
    return out


def gender_mismatched_labels(words, label_at, genders, min_evidence=2):
    """Кластеры, чьё присвоенное имя противоречит полу, доказанному их словами.

    words: [{"w": текст, "s": время, "spk": присвоенное имя}]; label_at(t) -> метка кластера.
    genders: {имя: "m"|"f"}. Верим только уверенному доказательству (gender.evidence:
    все найденные признаки согласны) и не меньше min_evidence признаков.
    -> {метка: {"name": имя, "gender": пол слов, "evidence": [слова]}}
    """
    texts = {}
    for word in words:
        label = label_at(word["s"])
        if label is not None:
            texts.setdefault((label, word.get("spk")), []).append(word.get("w", ""))
    out = {}
    for (label, name), parts in texts.items():
        need = (genders or {}).get(name)
        found, evidence = gender.evidence(" ".join(parts))
        if need and found and found != need and len(evidence) >= min_evidence:
            out[label] = {"name": name, "gender": found, "evidence": evidence}
    return out


def separate_overlapping_matches(mapping, spans):
    """Не объединять одноимённые кластеры, которые звучали одновременно.

    При противоречии обе метки остаются неопознанными: сходство не позволяет
    безопасно выбрать, кто из двух говорящих действительно владелец профиля.
    """
    conflicts = set()
    intervals = sorted((start, end, label) for start, end, label in spans if label in mapping)
    for i, (start, end, label) in enumerate(intervals):
        for other_start, other_end, other in intervals[i + 1:]:
            if other_start >= end:
                break
            if label != other and other_end > start and mapping[label][0] == mapping[other][0]:
                conflicts.update((label, other))
    return {label: value for label, value in mapping.items() if label not in conflicts}


def profile_decision_log(scores, initial, final, minimum, margin, *, support=None, genders=None,
                         cluster_genders=None, sides=None, cluster_sides=None):
    """Объяснить реально принятые решения о кластерах, не пересчитывая их."""
    counts = {}
    for name, _ in final.values():
        counts[name] = counts.get(name, 0) + 1
    result = []
    for label, candidates in scores.items():
        ranked = sorted(((float(value), name) for name, value in candidates.items()), reverse=True)
        top = ranked[0][1] if ranked else None
        if label in initial and label not in final:
            reason = "excluded_overlap"
        elif label in final:
            reason = "merged" if counts[final[label][0]] > 1 else "matched"
        elif not ranked:
            reason = "no_profile"
        elif ranked[0][0] < minimum:
            reason = "below_threshold"
        elif len(ranked) > 1 and ranked[0][0] - ranked[1][0] < margin:
            reason = "insufficient_margin"
        elif support is not None and support.get(label, {}).get(top, 0.0) < SUPPORT_MIN:
            reason = "weak_support"
        elif _disagree(top, label, genders, cluster_genders):
            reason = "gender_conflict"
        elif _disagree(top, label, sides, cluster_sides):
            reason = "side_conflict"
        else:
            reason = "unmatched"
        result.append({"cluster": label, "decision": reason,
                       "speaker": final[label][0] if label in final else None})
    return result


def cluster_order(raw):
    order = {}
    for _, _, speaker in sorted(raw):
        order.setdefault(speaker, f"Спикер {len(order) + 1}")
    return order


def segment_labels(replies, references, label_name, label_of, taken=()):
    """Вернуть новые словари меток, не меняя входные данные."""
    names, labels = dict(label_name), dict(label_of)
    used = (set(names) | set(labels.values()) | set(taken) | {r["spk"] for r in replies}
            | {str(x) for x in references if str(x).startswith("Спикер")})
    for name in references:
        if name not in labels and not str(name).startswith("Спикер"):
            k = 1
            while f"Спикер {k}" in used:
                k += 1
            label = f"Спикер {k}"
            labels[name] = label
            names[label] = name
            used.add(label)
    return names, labels


class LabelAt:
    def __init__(self, tracks):
        self.tr = sorted(tracks)
        self.starts = [t[0] for t in self.tr]

    def __call__(self, t):
        i = bisect.bisect_right(self.starts, t) - 1
        best = None
        for j in range(max(0, i - 3), min(len(self.tr), i + 2)):
            s, e, label = self.tr[j]
            if s <= t < e:
                return label
            d = min(abs(t - s), abs(t - e))
            if best is None or d < best[0]:
                best = (d, label)
        return best[1] if best and best[0] < 1.0 else None


def diarization_words(words, marks, labels=None):
    """Вернуть копии слов и число подписанных; marks вычисляет внешний приор."""
    out = [dict(w) for w in words]
    first = next((m for m in marks if m is not None), "Спикер 1")
    last = None
    n = 0
    for w, p in zip(out, marks):
        if labels is None:
            w["spk"] = p if p is not None else (last or first)
        elif p is not None and p in labels:
            w["spk"] = p
        else:
            last = w.get("spk") or last
            continue
        w["margin"], w["margin_unmeasured"] = 1.0, True
        w.pop("sims", None)
        n += 1
        last = w.get("spk") or last
    return out, n


def weak_voice_words(words, found, minimum):
    out = [dict(w) for w in words]
    tot = {}
    for w in out:
        if w.get("spk"):
            tot[w["spk"]] = tot.get(w["spk"], 0.0) + w["e"] - w["s"]
    weak = {n for n, t in tot.items() if t < minimum and n not in found}
    for w in out:
        if w.get("spk") in weak and w.get("sims"):
            alt = sorted(((v, n) for n, v in w["sims"].items() if n not in weak), reverse=True)
            if alt:
                w["spk"] = alt[0][1]
                w["margin"] = 0.0
    return out, weak


def reply_groups(words, gap, backchannel, with_log=False):
    """Копии обновлённых слов и реплики с индексами слов вместо ссылок на них."""
    words = [dict(w) for w in words]
    indices = {id(w): i for i, w in enumerate(words)}
    log = []

    def is_backchannel(ws, prev):
        if prev is not None and str(prev.get("w", "")).rstrip().endswith("?"):
            return False
        return len(ws) <= 2 and all(
            re.sub(r"[^0-9a-zа-яё]", "", w["w"].lower().replace("ё", "е")) in backchannel for w in ws)

    runs = []
    for w in words:
        if w.get("spk") is None:
            w["spk"] = runs[-1]["spk"] if runs else "?"
        if runs and runs[-1]["spk"] == w["spk"] and w["s"] - runs[-1]["words"][-1]["e"] < gap:
            runs[-1]["words"].append(w)
        else:
            runs.append({"spk": w["spk"], "words": [w]})
    out = []
    i = 0
    while i < len(runs):
        r = runs[i]
        if out and i + 1 < len(runs) and out[-1]["spk"] == runs[i + 1]["spk"] != r["spk"] \
                and r["words"][0]["s"] - out[-1]["words"][-1]["e"] < gap \
                and runs[i + 1]["words"][0]["s"] - r["words"][-1]["e"] < gap:
            if is_backchannel(r["words"], out[-1]["words"][-1]):
                log.append({"decision": "separated", "reason": "backchannel",
                            "first_word_id": indices[id(r["words"][0])],
                            "last_word_id": indices[id(r["words"][-1])]})
                out[-1].setdefault("inserts", []).append(
                    {"t": r["words"][0]["s"], "speaker": r["spk"], "text": " ".join(w["w"] for w in r["words"])})
                out[-1]["words"] += runs[i + 1]["words"]
                i += 2
                continue
            if len(r["words"]) == 1 and r["words"][0].get("margin", 1) < 0.05:
                log.append({"decision": "merged", "reason": "short_low_margin",
                            "first_word_id": indices[id(r["words"][0])],
                            "last_word_id": indices[id(r["words"][0])]})
                r["words"][0]["spk"] = out[-1]["spk"]
                r["words"][0]["voice_doubt"] = True
                out[-1]["words"] += r["words"] + runs[i + 1]["words"]
                i += 2
                continue
        if out and out[-1]["spk"] == r["spk"] and r["words"][0]["s"] - out[-1]["words"][-1]["e"] < gap:
            log.append({"decision": "merged", "reason": "same_speaker",
                        "first_word_id": indices[id(r["words"][0])],
                        "last_word_id": indices[id(r["words"][-1])]})
            out[-1]["words"] += r["words"]
        else:
            log.append({"decision": "kept", "reason": "separate_run",
                        "first_word_id": indices[id(r["words"][0])],
                        "last_word_id": indices[id(r["words"][-1])]})
            out.append({**r, "words": list(r["words"])})
        i += 1
    result = (words, [{**r, "words": [indices[id(w)] for w in r["words"]]} for r in out])
    return (*result, log) if with_log else result
