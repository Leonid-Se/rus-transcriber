"""Чистые решения о голосах; извлечение отпечатков и сохранение остаются снаружи."""

import bisect
import re


def match_scores(scores, minimum, margin):
    """Сопоставить каждый кластер с профилем по заранее вычисленным сходствам."""
    out = {}
    for label, candidates in scores.items():
        sims = sorted(((float(score), name) for name, score in candidates.items()), reverse=True)
        if not sims:
            continue
        best = sims[0]
        second = sims[1][0] if len(sims) > 1 else -1.0
        if best[0] >= minimum and best[0] - second >= margin:
            out[label] = (best[1], round(best[0], 3))
    return out


def cluster_order(raw):
    order = {}
    for _, _, speaker in sorted(raw):
        order.setdefault(speaker, f"Спикер {len(order) + 1}")
    return order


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


def reply_groups(words, gap, backchannel):
    """Копии обновлённых слов и реплики с индексами слов вместо ссылок на них."""
    words = [dict(w) for w in words]
    indices = {id(w): i for i, w in enumerate(words)}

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
                out[-1].setdefault("inserts", []).append(
                    {"t": r["words"][0]["s"], "speaker": r["spk"], "text": " ".join(w["w"] for w in r["words"])})
                out[-1]["words"] += runs[i + 1]["words"]
                i += 2
                continue
            if len(r["words"]) == 1 and r["words"][0].get("margin", 1) < 0.05:
                r["words"][0]["spk"] = out[-1]["spk"]
                r["words"][0]["voice_doubt"] = True
                out[-1]["words"] += r["words"] + runs[i + 1]["words"]
                i += 2
                continue
        if out and out[-1]["spk"] == r["spk"] and r["words"][0]["s"] - out[-1]["words"][-1]["e"] < gap:
            out[-1]["words"] += r["words"]
        else:
            out.append({**r, "words": list(r["words"])})
        i += 1
    return words, [{**r, "words": [indices[id(w)] for w in r["words"]]} for r in out]
