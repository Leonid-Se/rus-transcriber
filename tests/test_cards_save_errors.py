"""Аудит страницы карточек 28.11 (Н-А1, Н-А2): исходы сохранения различаются.

Н-А1: запись прошла, а перечитать список не удалось — страница пишет «Сохранено, но список ответов не обновился»,
а не «Не сохранилось»; отказ сервера — по-прежнему «Не сохранилось»; то же для «Применить».
Н-А2: облачная запись — карточка меняется только после успешного `set`; при отказе сообщение видно на карточке,
прежний ответ остаётся; ошибка подписки — предупреждение. Сценарии — по воспроизведению (ops
`research/2026-11-28-audit-na-repro/`). Node-заглушки, данные синтетические.
"""
import json
import pathlib
import shutil
import unittest

from test_cards_ui_buttons import page

PRE = r'''
  man = {version: "v1", items: [{id: "c1", options: [{label: "да"}, {label: "нет"}]}], answer_states: {}};
  answers = {}; live = {};
  const shown = {};
  flash = (id, text) => { shown[id] = text; };
  globalThis.render = () => {};
  const stateEl = {textContent: "", isConnected: true};
  const resp = (status, body) => ({ok: status < 300, status, json: async () => body});
'''


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class LocalSave(unittest.TestCase):
    def run_page(self, body):
        result = page(PRE + body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_saved_but_reload_failed_is_not_a_refusal(self):
        self.run_page(r'''
          global.fetch = async (url) => {
            if (url === "api/answer") return resp(200, {accepted: [{id: "c1", answer: "нет"}]});
            throw new Error("Failed to fetch");                    // перечитывание оборвалось
          };
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          if (shown.c1 !== RELOAD_FAILED) throw Error("показано: " + shown.c1 + " / " + stateEl.textContent);
          if (stateEl.textContent.startsWith("Не сохранилось")) throw Error(stateEl.textContent);
        ''')

    def test_server_refusal_is_still_a_refusal(self):
        self.run_page(r'''
          global.fetch = async () => resp(400, {error: "плохой ответ"});
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          if (stateEl.textContent !== "Не сохранилось: плохой ответ") throw Error(stateEl.textContent);
        ''')

    def test_apply_saved_but_reload_failed_is_marked(self):
        self.run_page(r'''
          global.fetch = async (url) => {
            if (url === "api/apply") return resp(200, {outcomes: []});
            throw new Error("Failed to fetch");
          };
          const rep = await localApi().apply();
          if (!rep.reloadFailed) throw Error(JSON.stringify(rep));
          global.fetch = async () => resp(200, {answers: {}});
          const ok = await localApi().apply();
          if (ok.reloadFailed) throw Error("успех помечен как сбой");
        ''')

    def test_not_stored_with_note_is_not_reported_as_saved(self):
        """К29-2: сервер сказал «не записано» (пропуск не заменяет применённый ответ), а перечитывание не удалось —
        «Сохранено» писать нельзя; причина и просьба обновить страницу — в одном сообщении."""
        self.run_page(r'''
          global.fetch = async (url) => {
            if (url === "api/answer") return resp(200, {accepted: [{id: "c1", kind: "skip", stored: false,
              note: "пропуск не меняет применённый ответ — он остаётся"}]});
            throw new Error("Failed to fetch");
          };
          api = localApi();
          await send(man.items[0], {kind: "skip", text: "пропущено"}, stateEl);
          if (shown.c1 !== "Не записано: пропуск не меняет применённый ответ — он остаётся. "
                           + "Список ответов не обновился — обновите страницу") throw Error("показано: " + shown.c1);
          // без пояснения сервера — общее «ответ не сохранён», тоже не «Сохранено»
          global.fetch = async (url) => {
            if (url === "api/answer") return resp(200, {accepted: [{id: "c1", kind: "skip", stored: false}]});
            throw new Error("Failed to fetch");
          };
          await send(man.items[0], {kind: "skip", text: "пропущено"}, stateEl);
          if (!shown.c1.startsWith("Не записано: ответ не сохранён.")) throw Error("показано: " + shown.c1);
          // записано по-настоящему, а перечитать не удалось — по-прежнему «Сохранено, но…»
          global.fetch = async (url) => {
            if (url === "api/answer") return resp(200, {accepted: [{id: "c1", answer: "нет"}]});
            throw new Error("Failed to fetch");
          };
          await send(man.items[0], {option: 1}, stateEl);
          if (shown.c1 !== RELOAD_FAILED) throw Error("показано: " + shown.c1);
        ''')

    def test_lost_reply_after_commit_is_unknown_not_a_refusal(self):
        """К29-3: ответ самого POST не пришёл (сервер мог записать): не «Не сохранилось: Failed to fetch», а «неизвестно»;
        список с сервера перечитывается сразу и ещё раз позже (T277-4); «ответьте ещё раз» не советуем."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0;
          const banner = []; note = (text) => banner.push(text);
          let reads = 0;
          global.fetch = async (url) => {
            if (url === "api/answer") throw new TypeError("Failed to fetch");      // обрыв после записи
            reads++; return resp(200, {answers: {}});
          };
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          const want = "Связь с программой оборвалась — неизвестно, сохранился ли ответ. Список ответов обновлён и ещё несколько "
            + "секунд будет обновляться сам: посмотрите, что показано на карточке.";
          if (reads !== 1) throw Error("список не перечитан: " + reads);
          if (shown.c1 !== want) throw Error("показано: " + shown.c1);
          if (banner[banner.length - 1] !== "Карточка 1: " + want) throw Error("нет сообщения вверху страницы: " + banner);
          if (want.includes("ответьте")) throw Error(want);
          if (stateEl.textContent.startsWith("Не сохранилось")) throw Error(stateEl.textContent);
          // исход не выяснился: список перечитывается ещё LOST_RECHECKS раз, потом «обновите страницу»
          await new Promise((done) => setTimeout(done, 150));
          if (reads !== 1 + LOST_RECHECKS) throw Error("повторных чтений: " + (reads - 1) + ", ожидалось " + LOST_RECHECKS);
          const gaveUp = "Связь с программой оборвалась — неизвестно, сохранился ли ответ. Обновите страницу и посмотрите, что показано на карточке.";
          if (shown.c1 !== gaveUp || banner[banner.length - 1] !== "Карточка 1: " + gaveUp) throw Error("после предела попыток: " + shown.c1);
          // перечитать тоже не удалось
          global.fetch = async () => { throw new TypeError("Failed to fetch"); };
          await send(man.items[0], {option: 1}, stateEl);
          if (shown.c1 !== "Связь с программой оборвалась — неизвестно, сохранился ли ответ. "
              + "Обновите страницу и посмотрите, что показано на карточке.") throw Error("показано: " + shown.c1);
        ''')

    def test_unknown_warning_is_removed_only_by_its_own_card(self):
        """T277-1, T277b-1: предупреждение «неизвестно» по карточке c1 остаётся вверху страницы, когда карточки на экране
        нет, и снимается только исходом той же карточки: её удачным ответом или перечитанным состоянием, которое
        подтверждает отправленное. Чужой ответ, «Применить» и ответ с отказом или «не записано» его не снимают."""
        self.run_page(r'''
          global.setTimeout = () => 0;                                // повторное чтение в этом тесте не нужно
          const mode = {textContent: "", style: {}};
          document.getElementById = (id) => id === "mode-note" ? mode : null;
          note = (text) => { mode.textContent = text; };
          flash = () => {};                                        // карточки на экране нет
          man.items.push({id: "c2", options: [{label: "да"}, {label: "нет"}]});
          let lose = true, c1reply = null, c1state = null;
          global.fetch = async (url, o) => {
            const body = o && o.body ? JSON.parse(o.body) : {};
            if (url === "api/answer" && body.id === "c1" && lose) throw new TypeError("Failed to fetch");
            if (url === "api/answer" && body.id === "c1") return resp(200, c1reply);
            if (url === "api/answer") return resp(200, {accepted: [{id: "c2", answer: "нет"}]});     // чужой успех
            if (url === "api/apply") return resp(200, {outcomes: []});
            return resp(200, {answers: c1state ? {c1: c1state} : {}});
          };
          api = localApi();
          const mine = () => mode.textContent.startsWith("Карточка 1: Связь с программой оборвалась — неизвестно, сохранился ли ответ.");
          await send(man.items[0], {option: 1}, stateEl);
          if (!mine()) throw Error("нет предупреждения: " + mode.textContent);
          await send(man.items[1], {option: 1}, stateEl);           // удачный ответ на другую карточку
          if (!mine()) throw Error("чужой успех снял предупреждение: " + mode.textContent);
          await localApi().apply();                                  // «Применить»
          if (!mine()) throw Error("«Применить» снял предупреждение: " + mode.textContent);
          lose = false;
          c1reply = {rejected: [{id: "c1", why: "вопрос обновлён"}]};   // ответ на c1 отклонён
          await send(man.items[0], {option: 1}, stateEl);
          if (!mine()) throw Error("отказ снял предупреждение: " + mode.textContent);
          c1reply = {accepted: [{id: "c1", kind: "skip", stored: false, note: "пропуск не меняет применённый ответ"}]};
          await send(man.items[0], {option: 1}, stateEl);
          if (!mine()) throw Error("«не записано» снял предупреждение: " + mode.textContent);
          // перечитанное состояние другой карточки или то же состояние, что было до запроса, ничего не подтверждает
          c1state = {id: "c1", version: "v1", kind: "option", option: 0, ts: "t1", source: "local"};   // не то, что отправляли
          await localApi().load();
          if (!mine()) throw Error("чужое состояние снял предупреждение: " + mode.textContent);
          // состояние c1 подтверждает отправленное — предупреждение снято
          c1state = {id: "c1", version: "v1", kind: "option", option: 1, ts: "t2", source: "local"};
          await localApi().load();
          if (mode.textContent !== "") throw Error("подтверждённое состояние не сняло предупреждение: " + mode.textContent);
          // своя удачная запись снимает предупреждение
          lose = true; c1state = null; answers = {};
          await send(man.items[0], {option: 1}, stateEl);
          if (!mine()) throw Error("нет предупреждения (2): " + mode.textContent);
          lose = false; c1reply = {accepted: [{id: "c1", answer: "нет"}]};
          await send(man.items[0], {option: 1}, stateEl);
          if (mode.textContent !== "") throw Error("свой удачный ответ не снял предупреждение: " + mode.textContent);
          mode.textContent = "Другое сообщение страницы";            // чужое сообщение страницы не стирается
          await send(man.items[0], {option: 1}, stateEl);
          if (mode.textContent !== "Другое сообщение страницы") throw Error(mode.textContent);
        ''')

    def test_server_error_is_not_always_a_refusal(self):
        """T277-2: исключение на сервере могло случиться после записи — ошибка без явного отказа это «неизвестно».
        Отказ — только ответ с текстом сервера, без признака unknown и не 5xx; «не 2xx = отказ» тест не закрепляет.
        T277b-2: частичная запись (partial) — не отказ и не «неизвестно»: текст сервера, без «Не сохранилось»."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0;
          note = () => {};
          const attempt = async (reply) => {
            global.fetch = async (url) => url === "api/apply" ? reply : resp(200, {answers: {}});
            try { await localApi().apply(); return null; } catch (e) { return e; }
          };
          let e = await attempt(resp(400, {error: "не удалось обработать запрос (код: OSError)", unknown: true}));
          if (!e || !e.lost || e.message !== "Программа ответила ошибкой") throw Error("общая ошибка принята за отказ: " + (e && e.message));
          e = await attempt(resp(500, {error: "что-то"}));
          if (!e || !e.lost) throw Error("5xx принят за отказ");
          e = await attempt({ok: false, status: 400, json: async () => { throw new SyntaxError("не JSON"); }});
          if (!e || !e.lost) throw Error("нечитаемый ответ принят за отказ");
          e = await attempt({ok: true, status: 200, json: async () => { throw new SyntaxError("не JSON"); }});
          if (!e || !e.lost || e.message !== "Связь с программой оборвалась") throw Error("нечитаемый успех: " + (e && e.message));
          e = await attempt(resp(400, {error: "версия пакета изменилась"}));
          if (!e || e.lost || e.partial || e.message !== "версия пакета изменилась") throw Error("явный отказ принят за другое: " + (e && e.message));
          e = await attempt(resp(400, {error: "Записано в базу, но файл записи изменили во время записи", partial: true}));
          if (!e || !e.partial || e.lost || e.message !== "Записано в базу, но файл записи изменили во время записи") throw Error("частичная запись: " + (e && e.message));
          // на карточке: ошибка сервера — «Программа ответила ошибкой — неизвестно, …», не «Не сохранилось»
          global.fetch = async (url) => url === "api/answer" ? resp(400, {error: "не удалось обработать запрос (код: OSError)", unknown: true})
                                                              : resp(200, {answers: {}});
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          if (!shown.c1.startsWith("Программа ответила ошибкой — неизвестно, сохранился ли ответ.")) throw Error("показано: " + shown.c1);
          // частичная запись на карточке — текст сервера и свежий список, без «Не сохранилось»
          global.fetch = async (url) => url === "api/answer" ? resp(400, {error: "Ответы сохранены, но конспекты не обновлены", partial: true})
                                                              : resp(200, {answers: {}});
          await send(man.items[0], {option: 1}, stateEl);
          if (shown.c1 !== "Ответы сохранены, но конспекты не обновлены. Список ответов обновлён: посмотрите состояние карточек.") throw Error("показано: " + shown.c1);
        ''')

    def test_older_list_reply_does_not_overwrite_newer(self):
        """T277b-3: чтение списка, начатое раньше, но пришедшее позже, не перезаписывает более новое состояние."""
        self.run_page(r'''
          const slow = {}, order = [];
          global.fetch = async (url) => {
            const my = order.length; order.push(my);
            if (my === 0) await new Promise((done) => { slow.release = done; });          // первое чтение — долгое
            return resp(200, {answers: my === 0 ? {c1: {id: "c1", version: "v1", kind: "option", option: 0, ts: "old", source: "local"}}
                                                : {c1: {id: "c1", version: "v1", kind: "option", option: 1, ts: "new", source: "local"}}});
          };
          api = localApi();
          const first = api.load();                                  // начато раньше, придёт позже
          answers = await api.load();                                // начато позже, пришло первым
          if (answers.c1.option !== 1) throw Error("новое чтение: " + JSON.stringify(answers));
          slow.release();
          const late = await first;
          if (!late.c1 || late.c1.option !== 1) throw Error("старое чтение перезаписало новое: " + JSON.stringify(late));
        ''')

    def test_lost_text_for_apply_and_page_uses_it(self):
        """К29-3: у «Применить» — свои слова; обработчик кнопки различает обрыв, частичную запись и отказ."""
        self.run_page(r'''
          if (lostText(true, true) !== "Связь с программой оборвалась — неизвестно, применились ли ответы. "
              + "Список ответов обновлён и ещё несколько секунд будет обновляться сам: посмотрите состояние карточек.") throw Error(lostText(true, true));
          if (lostText(true, false, "Программа ответила ошибкой") !== "Программа ответила ошибкой — неизвестно, применились ли ответы. "
              + "Обновите страницу и посмотрите состояние карточек.") throw Error(lostText(true, false));
          if (partialText("Записано в базу, но файлы не обновлены.", false) !== "Записано в базу, но файлы не обновлены. Обновите страницу и посмотрите состояние карточек.")
            throw Error(partialText("Записано в базу, но файлы не обновлены.", false));
        ''')
        html = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")
        handler = html.split('$("apply").onclick', 1)[1].split("async function start()", 1)[0]
        self.assertIn("e.lost", handler)
        self.assertIn("e.partial", handler)
        self.assertIn("lostText(true, fresh, e.message)", handler)
        self.assertIn('"Не удалось применить: " + e.message', handler)           # явный отказ сервера — как прежде
        self.assertIn("box.textContent = partialText(e.message, fresh)", handler)         # частичная запись — своими словами

    def test_failed_recheck_is_not_silent(self):
        """T277b-4: если повторные чтения не помогли (не удались, исход не выяснился), сообщение «будет обновляться сам» не остаётся
        обещанием: после предела попыток оно становится «Обновите страницу…» и на карточке, и вверху страницы."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0;
          const mode = {textContent: "", style: {}};
          document.getElementById = (id) => id === "mode-note" ? mode : null;
          note = (text) => { mode.textContent = text; };
          let reads = 0;
          global.fetch = async (url) => {
            if (url === "api/answer") throw new TypeError("Failed to fetch");
            if (++reads === 1) return resp(200, {answers: {}});
            throw new TypeError("Failed to fetch");                 // повторное чтение не удалось
          };
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          if (!mode.textContent.includes("будет обновляться сам")) throw Error(mode.textContent);
          await new Promise((done) => setTimeout(done, 150));
          const want = "Связь с программой оборвалась — неизвестно, сохранился ли ответ. Обновите страницу и посмотрите, что показано на карточке.";
          if (shown.c1 !== want) throw Error("на карточке: " + shown.c1);
          if (mode.textContent !== "Карточка 1: " + want) throw Error("вверху страницы: " + mode.textContent);
        ''')


    def test_recheck_stops_when_outcome_is_known(self):
        """Повторные чтения идут, пока исход карточки не выяснится: перечитанный список подтвердил ответ — предупреждение снято,
        чтения прекращаются (не все LOST_RECHECKS). Интервал по умолчанию — не больше секунды (слово владельца 29.11)."""
        html = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")
        self.assertLessEqual(int(html.split("let LOST_RECHECK_MS = ", 1)[1].split(",", 1)[0]), 1000)
        self.run_page(r'''
          LOST_RECHECK_MS = 0;
          const mode = {textContent: "", style: {}};
          document.getElementById = (id) => id === "mode-note" ? mode : null;
          note = (text) => { mode.textContent = text; };
          let reads = 0;
          global.fetch = async (url) => {
            if (url === "api/answer") throw new TypeError("Failed to fetch");
            reads++;
            return resp(200, {answers: reads >= 3 ? {c1: {id: "c1", version: "v1", kind: "option", option: 1, ts: "t9", source: "local"}} : {}});
          };
          api = localApi();
          await send(man.items[0], {option: 1}, stateEl);
          await new Promise((done) => setTimeout(done, 150));
          if (reads !== 3) throw Error("чтений: " + reads);
          if (mode.textContent !== "") throw Error("предупреждение не снято: " + mode.textContent);
          if (shown.c1 !== "Ответ записан: список ответов с сервера его показывает") throw Error("на карточке: " + shown.c1);
        ''')

    def test_recheck_keeps_text_typed_in_another_card(self):
        """T277b-4: повторные чтения после «неизвестно» перерисовывают карточки, но не стирают текст, который человек набирает
        и ещё не отправил, в другой карточке — ни когда её ответ не менялся (тот же элемент), ни когда он изменился (карточка
        пересобрана, текст переносится); символы, набранные во время самих чтений, тоже остаются. Настоящие cardFor и render."""
        html = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")
        render_src = "function render() {\n" + html.split("  function render() {\n", 1)[1].split("\n  }\n", 1)[0] + "\n  }\n"
        body = r'''
          man = {version: "v1", items: [{id: "c1", options: [{label: "да"}, {label: "нет"}]}, {id: "c2", options: [{label: "да"}, {label: "нет"}]}],
                 answer_states: {}, conflicts: []};
          answers = {}; live = {}; showAll = true; LOST_RECHECK_MS = 0;
          const resp = (status, b) => ({ok: status < 300, status, json: async () => b});
          const cards = {};
          globalThis.card = (it) => {
            const free = {value: ""}, note = {value: ""};
            return cards[it.id] = {id: it.id, free, note, contains: function (n) { return n === this; },
              querySelector: (sel) => sel === ".free input" ? free : sel === ".human-note" ? note : null};
          };
          const els = {list: {replaceChildren() {}, querySelectorAll: () => ({forEach() {}}), contains: () => false},
                       count: {}, apply: {}, meter: {style: {}}};
          document.getElementById = (id) => els[id] || (els[id] = {textContent: "", style: {}, dataset: {}});
          document.activeElement = null;
          globalThis.schedulePlan = () => {};
          globalThis.render = eval("(" + ''' + json.dumps(render_src) + r''' + ")");
          let reads = 0, renderedReads = 0;
          const renderCards = globalThis.render;
          globalThis.render = (...args) => {
            const result = renderCards(...args);
            renderedReads = reads;                         // список обработан и карточки перерисованы
            return result;
          };
          const stateEl = {textContent: "", isConnected: true};
          const c2Answer = {id: "c2", version: "v1", kind: "option", option: 0, ts: "t1", source: "local"};
          for (const [label, c2Changes] of [["ответ другой карточки не менялся", false], ["ответ другой карточки изменился", true]]) {
            answers = {}; live = {}; delete cardCache.get("c2"); cardCache.clear();
            reads = 0; renderedReads = 0;
            render();
            const before = cards.c2;
            before.free.value = "неотправленный текст"; before.note.value = "заметка";
            global.fetch = async (url) => {
              if (url === "api/answer") throw new TypeError("Failed to fetch");
              reads++;
              cards.c2.free.value += "x";                         // человек печатает, пока идёт чтение списка
              return resp(200, {answers: reads > 1 && c2Changes ? {c2: c2Answer} : {}});
            };
            api = localApi();
            await send(man.items[0], {option: 1}, stateEl);
            const expectedReads = 1 + LOST_RECHECKS;
            const deadline = Date.now() + 5000;
            while (renderedReads < expectedReads || (c2Changes && cards.c2 === before)) {
              if (Date.now() >= deadline) throw Error(label + ": список не завершил обновление другой карточки");
              await new Promise((done) => setTimeout(done, 10));
            }
            if (reads !== 1 + LOST_RECHECKS) throw Error(label + ": чтений списка: " + reads);
            const now = cards.c2;
            if (c2Changes && now === before) throw Error(label + ": карточка не перестроена");
            if (now.free.value !== "неотправленный текст" + "x".repeat(reads)) throw Error(label + ": текст ответа: " + JSON.stringify(now.free.value));
            if (now.note.value !== "заметка") throw Error(label + ": стёрто примечание: " + JSON.stringify(now.note.value));
          }
        '''
        result = page(body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unknown_with_note_is_not_cleared_by_same_choice_without_note(self):
        """T277c-1: вместе с ответом отправлено примечание, ответ потерян. Другая вкладка сохранила ТОТ ЖЕ вариант без примечания:
        перечитанное состояние совпадает по варианту, но примечания нет — «неизвестно» остаётся. Есть то же примечание — снято.
        Без примечания в запросе поведение прежнее (совпадение варианта снимает предупреждение)."""
        self.run_page(r'''
          global.setTimeout = () => 0;
          const mode = {textContent: "", style: {}};
          document.getElementById = (id) => id === "mode-note" ? mode : null;
          note = (text) => { mode.textContent = text; };
          flash = () => {};
          man.items[0].seen_fp = "fp";                                  // карточка противоречия: примечание возможно
          const field = {value: "  сверил по записи  "};
          const stateWithNote = {textContent: "", isConnected: true, parentElement: {querySelector: (sel) => sel === ".human-note" ? field : null}};
          let c1state = null;
          global.fetch = async (url) => {
            if (url === "api/answer") throw new TypeError("Failed to fetch");
            return resp(200, {answers: c1state ? {c1: c1state} : {}});
          };
          api = localApi();
          await send(man.items[0], {option: 1}, stateWithNote);
          if (!mode.textContent.startsWith("Карточка 1: Связь с программой оборвалась")) throw Error("нет предупреждения: " + mode.textContent);
          // тот же вариант, новая метка времени, но без примечания (чужая запись) — не наш ответ
          c1state = {id: "c1", version: "v1", kind: "option", option: 1, ts: "t2", source: "local"};
          await localApi().load();
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("вариант без примечания снял предупреждение: " + mode.textContent);
          // другое примечание — тоже не наш ответ
          c1state = {...c1state, human_note: "другое"};
          await localApi().load();
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("чужое примечание снял предупреждение: " + mode.textContent);
          // наш вариант и наше примечание (после обрезки пробелов) — исход выяснен
          c1state = {...c1state, human_note: "сверил по записи"};
          await localApi().load();
          if (mode.textContent !== "") throw Error("подтверждённый ответ с примечанием не снял предупреждение: " + mode.textContent);
          // без примечания в запросе — совпадения варианта достаточно
          field.value = ""; c1state = null; answers = {};
          await send(man.items[0], {option: 1}, stateWithNote);
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("нет предупреждения (2): " + mode.textContent);
          c1state = {id: "c1", version: "v1", kind: "option", option: 1, ts: "t3", source: "local"};
          await localApi().load();
          if (mode.textContent !== "") throw Error("без примечания предупреждение не снято: " + mode.textContent);
        ''')

    def test_stale_list_read_does_not_overwrite_after_waiting_for_manifest(self):
        """T277c-2: чтение списка, начатое раньше, пришло с изменением пакета и ждёт manifest.json; пока ждёт, начато и завершено
        более новое чтение. Старое не должно ни заменить manifest (man), ни перезаписать ответы и состояния новым."""
        html = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")
        reload_src = "async function reloadManifest(" + html.split("  async function reloadManifest(", 1)[1].split("\n  }\n", 1)[0] + "\n  }"
        self.assertIn("seq === loadSeq", html)
        self.run_page(r'''
          globalThis.reloadManifest = eval("(" + ''' + json.dumps(reload_src) + r''' + ")");
          const release = {};
          man = {version: "v1", pack_rev: 0, items: [{id: "c1", options: []}], answer_states: {}};
          globalThis.header = () => {};
          let answerReads = 0, manifestReads = 0;
          const state = (n) => ({pack_version: "v2", pack_rev: 1,
            answers: {c1: {id: "c1", version: "v2", kind: "option", option: n, ts: "t" + n, source: "local"}},
            applied_answers: {}, answer_states: {c1: {state: "saved", ts: "t" + n, source: "local"}}});
          global.fetch = async (url) => {
            if (url === "api/answers") return resp(200, state(++answerReads));
            const my = ++manifestReads;                                      // первое чтение manifest.json — долгое
            if (my === 1) await new Promise((done) => { release.first = done; });
            return resp(200, {version: "v2", pack_rev: 1, items: [{id: "c1", options: []}], marker: "manifest-" + my});
          };
          api = localApi();
          const older = api.load();                                         // начато раньше, зависнет на manifest.json
          await new Promise((done) => setTimeout(done, 5));
          const newer = answers = await api.load();                         // начато позже, завершается первым (как в send/recheck)
          if (newer.c1.option !== 2 || man.marker !== "manifest-2") throw Error("новое чтение: " + JSON.stringify(newer) + man.marker);
          if (man.answer_states.c1.ts !== "t2") throw Error("состояния нового чтения: " + JSON.stringify(man.answer_states));
          release.first();
          const late = await older;
          if (man.marker !== "manifest-2") throw Error("старое чтение заменило manifest: " + man.marker);
          if (man.answer_states.c1.ts !== "t2") throw Error("старое чтение перезаписало состояния: " + JSON.stringify(man.answer_states));
          if (!late.c1 || late.c1.option !== 2) throw Error("старое чтение вернуло устаревшие ответы: " + JSON.stringify(late));
          if (live.c1.option !== 2) throw Error("старое чтение перезаписало live: " + JSON.stringify(live));
        ''')


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class CloudSave(unittest.TestCase):
    CLOUD = r'''
      const notes = [];
      note = (text, kind) => notes.push(text);
      let snapErr = null, setFails = false;
      global.claude = {use: async (what) => what === "db" ? {collection: () => ({
        doc: () => ({set: async () => { if (setFails) throw new Error("синтетический отказ записи"); }}),
        get: async () => ({docs: []}),
        onSnapshot: (ok, err) => { snapErr = err; }})} : null};
    '''

    def run_page(self, body):
        result = page(PRE + self.CLOUD + body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_write_keeps_previous_answer_and_is_visible(self):
        self.run_page(r'''
          api = await cloudApi();
          live = {c1: {id: "c1", option: 0, ts: "t0", source: "cloud"}}; answers = merge();
          setFails = true;
          stateEl.isConnected = false;                    // карточку перерисовали — прежний элемент снят
          await send(man.items[0], {option: 1}, stateEl);
          if (shown.c1 !== "Не сохранилось: синтетический отказ записи") throw Error("видно: " + shown.c1);
          if (live.c1.option !== 0) throw Error("незаписанный ответ показан как сохранённый: " + JSON.stringify(live.c1));
          setFails = false;
          await send(man.items[0], {option: 1}, stateEl);
          if (live.c1.option !== 1) throw Error("записанный ответ не показан");
        ''')

    def test_subscription_error_warns(self):
        self.run_page(r'''
          api = await cloudApi();
          api.subscribe();
          snapErr(new Error("обрыв"));
          if (!notes.includes(SUBSCRIBE_FAILED)) throw Error(JSON.stringify(notes));
        ''')


if __name__ == "__main__":
    unittest.main()
