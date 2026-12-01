"""РАР-6.1, К-б: надписи страницы карточек — находки проверки карточек К-1, К-7, К-8, К-9, К-14, К-17, К-19,
К-21, К-24 и находки проверки аудита И1, И4 (план исправлений v2.3, приватный репозиторий:
research/2026-11-25-cards-scenarios).

Только хранение записей в базе (sqlite): решение владельца «в доработках новых не учитывай файловую запись».
Страница проверяется функциями cards.html в Node (без браузера). Данные синтетические.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-card-labels-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import test_pause_buttons_short_answers as six  # noqa: E402
from test_pause_buttons_short_answers import files  # noqa: E402
from test_cards_drafts import DOM, page as draft_page  # noqa: E402

core_apply = six.core_apply
review_pack = six.review_pack
PROJECT = six.PROJECT
REPLACE = "Заменить на «тот»"


def page(body):
    """Начало сценария cards.html (состояния, тексты, отчёт) и функции от разбора ответов до cardFor — в Node.
    Документ — заглушка: строка предупреждения вверху (mode-note) и строки состояния карточек."""
    html = (PROJECT / "cards.html").read_text(encoding="utf-8")
    script = html.split("<script>", 1)[1]
    head, rest = script.split("  // ответы этой версии вопросов", 1)
    middle = "  // ответы этой версии вопросов" + rest.split("  function card(it)", 1)[0]
    stubs = ('global.location={hostname:"127.0.0.1"};\n'
             'const modeNote={textContent:"", dataset:{}, hidden:true}, states={};\n'
             'global.document={getElementById:id => id === "mode-note" ? modeNote : null,\n'
             '  querySelector:sel => { const m = /data-id="([^"]+)"/.exec(sel); return m ? (states[m[1]] = states[m[1]] || '
             '{textContent:""}) : null; },\n'
             '  createElement:() => ({style:{}, textContent:"", dataset:{}})};\n')
    wrapped = "(async () => {\n" + body + "\n})().catch(e => { console.error(e && e.message || e); process.exit(1); });\n"
    # сценарий длиннее предела командной строки Windows — через stdin
    return subprocess.run([shutil.which("node")], input=stubs + head + middle + wrapped + "})();\n",
                          capture_output=True, text=True, encoding="utf-8")


class Texts(unittest.TestCase):
    def test_listen_texts_name_no_button_and_no_pause(self):
        """К-7: причина applied_open и LISTEN_STALE не называют «Я прослушал» и «паузу»."""
        why = review_pack.OUTCOME_REASONS["applied_open"]
        self.assertNotIn("Я прослушал", why)
        self.assertIn("отметьте, что услышали", why)
        self.assertIn("впишите услышанное", why)          # КН-8: кнопки прослушивания может не быть на виду
        self.assertNotIn("пауз", review_pack.LISTEN_STALE)
        self.assertIn("отрезке прослушивания", review_pack.LISTEN_STALE)


class RepeatApply(six.Case):
    def test_second_apply_reports_unchanged(self):
        """К-14: повторное «Применить» отдаёт неменявшийся ответ в unchanged; страница — «Новых изменений нет»."""
        with files() as (jp, md, version):
            self.press(jp, version, REPLACE, "r4")
            first = core_apply.apply_answers(jp, md)
            self.assertNotIn("r4", first.get("unchanged") or [])
            rep = core_apply.apply_answers(jp, md)
            self.assertIn("r4", rep.get("unchanged") or [])
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied", rep.get("outcomes"))
            if not shutil.which("node"):
                return
            items = review_pack.manifest(jp)["items"]
            out = page("console.log(JSON.stringify(reportLines(%s, %s)));" % (
                json.dumps({k: rep.get(k) for k in ("outcomes", "unchanged")}, ensure_ascii=False),
                json.dumps(items, ensure_ascii=False)))
            self.assertEqual(out.returncode, 0, out.stderr)
            lines = json.loads(out.stdout)
            card = next(n for n, it in enumerate(items, 1) if it["id"] == "r4")
            self.assertEqual(lines, [f"Без изменений: 1 — применены раньше или пропущены (карточки {card})"])


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class PageLabels(unittest.TestCase):
    def run_page(self, body):
        result = page(body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_contradiction_preview(self):
        """К-1: превью вариантов противоречия — словами, без хэша предложения и служебных имён."""
        self.run_page(r'''
          const keep = optionPreview({contradiction: "keep"});
          const accept = optionPreview({text: "тут", contradiction: "accept", proposal: "f00dbabe"});
          const raw = optionPreview({text: "та", contradiction: "raw"});
          if (keep !== "слова не меняются, противоречие закрывается") throw Error(keep);
          if (accept !== "текст → «тут»; противоречие закрывается") throw Error(accept);
          if (raw !== "текст → «та»; противоречие закрывается") throw Error(raw);
        ''')

    def test_history_kinds_and_applied(self):
        """К-21: сначала вид ответа; К-8: применённая правка осталась, ждущий ответ — ответить на новой редакции."""
        self.run_page(r'''
          const h = (answer, applied) => ({rev: 1, question: "q", options: [{label: "x"}], answer, applied});
          const it = {history: [h({kind: "skip", text: "пропущено"}, false), h({kind: "revert"}, false),
                                h({kind: "human", text: "не слышно"}, false), h({kind: "option", option: 0}, true),
                                h({kind: "free", text: "те"}, false), {rev: 2, question: "q2"}]};
          const lines = historyNote(it).textContent.split("\n");
          const want = ["ответ: пропущено (не применён", "ответ: отмена ответа (", "ответ: оставлено человеку («не слышно») (",
                        "ответ: 1 — x (был применён к стенограмме; правка осталась — отменить её с карточки нельзя, " +
                        "исправьте ответом на эту карточку или правкой отрезка)", "ответ: «те» (не применён: ответьте на новой редакции)",
                        "ответа не было."];
          want.forEach((w, n) => { if (!lines[n].includes("— " + w)) throw Error(n + ": " + lines[n]); });
        ''')

    def test_saved_left_to_human(self):
        """К-9: сохранённое «Оставить человеку» до «Применить»."""
        self.run_page(r'''
          man = {answer_states: {}};
          const s = cardStatus({id: "r1"}, {kind: "human", ts: "t", source: "local"});
          if (s !== "оставлено человеку — ещё не применено") throw Error(s);
        ''')

    def test_report_unchanged_lines(self):
        """К-14, КН-10 (4.4): итог по группам — применено сейчас, без изменений одной строкой, нужно ваше действие."""
        self.run_page(r'''
          const items = [{id: "r1", t: "00:01"}, {id: "r2", t: "00:02"}, {id: "r3", t: "00:03"}];
          const o = (id, card, outcome) => ({id, card, outcome, why: "исход " + outcome});
          const same = (got, want) => { if (JSON.stringify(got) !== JSON.stringify(want)) throw Error(JSON.stringify(got)); };
          // проверить применённое человеку — действие, а не «без изменений»
          same(reportLines({outcomes: [o("r1", 1, "applied"), o("r2", 2, "applied_check")], unchanged: ["r1", "r2"]}, items),
               ["Без изменений: 1 — применены раньше или пропущены (карточки 1)", "Нужно ваше действие:",
                "Карточка 2 (00:02): исход applied_check"]);
          same(reportLines({outcomes: [o("r1", 1, "applied"), o("r3", 3, "applied"), o("r2", 2, "skipped")], unchanged: ["r1"]}, items),
               ["Применено сейчас: 1 (карточки 3)", "Без изменений: 2 — применены раньше или пропущены (карточки 1, 2)"]);
          // место открыто после прежнего ответа: исход не прячется за «без изменений»
          same(reportLines({outcomes: [o("r1", 1, "applied_open")], unchanged: ["r1"]}, items),
               ["Нужно ваше действие:", "Карточка 1 (00:01): исход applied_open"]);
          // apply_conflict: уточнение полнее общей причины — без повтора «слова изменились»
          const d = Object.assign(o("r3", 3, "apply_conflict"), {detail: "шаг"});
          same(reportLines({outcomes: [d]}, items), ["Нужно ваше действие:", "Карточка 3 (00:03): не применён: шаг"]);
          const n = Object.assign(o("r3", 3, "negative"), {detail: "шаг"});
          same(reportLines({outcomes: [n]}, items), ["Нужно ваше действие:", "Карточка 3 (00:03): исход negative — шаг"]);
          same(reportLines({outcomes: []}, items), []);
        ''')

    def test_negative_over_applied_names_the_applied_answer(self):
        """К-19: «неверно» поверх применённого — строка называет применённый ответ."""
        self.run_page(r'''
          const it = {id: "r1", options: [{label: "Анна"}]}, a = {kind: "free", text: "неверно", ts: "t2", source: "local"};
          man = {answer_states: {r1: {state: "kept_previous", ts: "t2", source: "local"}}, applied_answers: {r1: ["option", 0, null]}};
          const text = answerText(a, it);
          if (text !== "применён: 1 — Анна; ваше «неверно» его не меняет") throw Error(text);
          man.answer_states.r1.state = "negative";
          if (answerText(a, it) !== "свой ответ: «неверно»") throw Error(answerText(a, it));
        ''')

    def test_asked_text_caption(self):
        """К-24: подпись «текст на момент вопроса» — у применённого и отменённого ответа, не у сохранённого."""
        self.run_page(r'''
          const it = {id: "r1"}, a = {kind: "option", option: 0, ts: "t", source: "local"};
          const at = (state) => { man = {answer_states: {r1: {state, ts: "t", source: "local"}}}; return showsAskedText(it, a); };
          if (!at("applied") || !at("reverted") || !at("applied_open")) throw Error("применён или отменён");
          if (at("saved") || showsAskedText(it, undefined)) throw Error("сохранён или без ответа");
        ''')

    def test_stale_refusal_text_and_note_carried(self):
        """К-17: вариант нужно выбрать заново, а свой ответ и примечание остаются в полях новой редакции."""
        result = draft_page(DOM + r'''
          const it = item(), revised = {...it, rev: 2};
          api.answer = async () => { man.items = [revised]; return {rejected: [{why: STALE}]}; };
          man.items = [it]; render();
          await send(it, {option: 0}, stateOfCard(cardFor(it)));
          if (stateOfCard(cardFor(revised)).textContent !== STALE_CHOICE_TEXT) throw Error("нет отказа для варианта");

          man.items = [it]; render();
          const first = cardFor(it);
          type(freeOf(first), "свой"); type(noteOf(first), "сверил");
          submit(formOf(first));
          await new Promise(done => setImmediate(done));
          const second = cardFor(revised);
          if (second === first || freeOf(second).value !== "свой" || noteOf(second).value !== "сверил")
            throw Error("свой ответ или примечание не перенеслись в новую редакцию");
          if (stateOfCard(second).textContent !== STALE_TEXT) throw Error(stateOfCard(second).textContent);
        ''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stale_when_new_revision_does_not_load(self):
        """И1: сбой HTTP или пустой пакет оставляет прежнюю карточку; после удачного чтения показана новая."""
        html = (PROJECT / "cards.html").read_text(encoding="utf-8")
        reload_src = "async function reloadManifest(" + html.split("  async function reloadManifest(", 1)[1].split(
            "\n  }\n", 1)[0] + "\n  }\n"
        self.run_page("globalThis.reloadManifest = (" + reload_src + ");\n" + r'''
          const it = {id: "r1", rev: 1}, old = {version: "v1", pack_rev: 0, items: [it]};
          const fresh = {version: "v1", pack_rev: 1, items: [{...it, rev: 2}]};
          man = old;
          let drawn = 0;
          const header = () => {};
          global.render = () => { drawn++; };
          api = localApi();
          const response = (data, status = 200) => ({ok: status === 200, status, json: async () => data});
          let manifest = response(null, 503);
          global.fetch = async url => url === "manifest.json" ? manifest : response({pack_version: "v1", pack_rev: 1});
          for (const failure of [manifest, response(null)]) {
            manifest = failure;
            if (!(await staleShown(new Error(STALE), it))) throw Error("отказ не узнан");
            if (states.r1.textContent !== STALE_LOAD_FAILED || drawn || man !== old)
              throw Error("при сбое должна остаться прежняя карточка: " + states.r1.textContent);
          }
          manifest = response(fresh);
          await staleShown(new Error(STALE), it, STALE_CHOICE_TEXT);
          if (states.r1.textContent !== STALE_CHOICE_TEXT || drawn !== 1 || man !== fresh)
            throw Error("новая редакция не показана: " + states.r1.textContent);
          if (await staleShown(new Error("сеть"), it)) throw Error("чужой отказ");
        ''')

    def test_return_to_tab_failure_is_shown(self):
        """И1: возврат на вкладку без обновления — предупреждение; удачная загрузка снимает только его."""
        self.run_page(r'''
          global.render = () => {};
          api = {async load() { throw new Error("503"); }};
          await refreshOnReturn();
          if (modeNote.textContent !== RETURN_FAILED || modeNote.dataset.kind !== "warn") throw Error(modeNote.textContent);
          api = {async load() { return {}; }};
          await refreshOnReturn();
          if (modeNote.textContent !== "") throw Error("предупреждение не снято");
          note("другое предупреждение", "warn");
          await refreshOnReturn();
          if (modeNote.textContent !== "другое предупреждение") throw Error("снято чужое предупреждение");
        ''')

    def test_event_failure_warns_once(self):
        """И4: отказ записи отметки — одно предупреждение на сессию страницы; «вопрос обновлён» — без него."""
        self.run_page(r'''
          man = {version: "v1"}; let shown = 0;
          const it = {id: "r1"}, tick = () => new Promise(r => setTimeout(r, 0));
          api = {event: async () => { throw new Error(STALE); }};
          sendInteraction(it, "audio_play"); await tick();
          if (modeNote.textContent) throw Error("предупреждение при замене карточки");
          api = {event: async () => { shown++; throw new Error("500"); }};
          sendInteraction(it, "audio_play"); sendInteraction(it, "audio_ended"); await tick();
          if (shown !== 2 || modeNote.textContent !== EVENTS_FAILED) throw Error(modeNote.textContent);
          note(""); sendInteraction(it, "card_visible"); await tick();
          if (modeNote.textContent) throw Error("предупреждение повторилось");
        ''')

    def test_events_not_upgraded_warning_shown_once(self):
        """Х1: база не обновлена — предупреждение программы из ответа события показывается один раз за сессию."""
        import recordings
        warning = recordings.REVIEW_EVENTS_NOT_UPGRADED
        self.run_page(r'''
          man = {version: "v1"}; let calls = 0;
          const it = {id: "r1"}, tick = () => new Promise(r => setTimeout(r, 0));
          api = {event: async () => { calls++; return {stored: true}; }};
          sendInteraction(it, "audio_play"); await tick();
          if (modeNote.textContent) throw Error("предупреждение при записанном событии");
          api = {event: async () => { calls++; return {stored: false, warning: %s, heard_saved: false}; }};
          sendInteraction(it, "card_visible"); sendInteraction(it, "place_heard"); await tick();
          if (calls !== 3 || modeNote.textContent !== %s || modeNote.dataset.kind !== "warn") throw Error(modeNote.textContent);
          note(""); sendInteraction(it, "audio_play"); await tick();
          if (modeNote.textContent) throw Error("предупреждение повторилось");
        ''' % (json.dumps(warning, ensure_ascii=False), json.dumps(warning, ensure_ascii=False)))


if __name__ == "__main__":
    unittest.main()
