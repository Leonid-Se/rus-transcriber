"""Черновик на странице карточек (№280): набранное в поле ответа и в примечании не теряется (T277c-3, T280-1…5).

Настоящие `card()`, `cardFor()`, `send()`, `persistState()` и `confirms()` на небольшой заглушке DOM (без подмены создания
карточки): элементы с классами, потомками, `querySelector`, событиями `input` и отправкой формы. Node.js, данные синтетические.
"""
import json
import pathlib
import shutil
import unittest

from test_cards_ui_buttons import page

HTML = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")
RENDER_SRC = "function render() {\n" + HTML.split("  function render() {\n", 1)[1].split("\n  }\n", 1)[0] + "\n  }\n"
CARD_SRC = "function card(it) {" + HTML.split("  function card(it) {", 1)[1].split("\n  function render() {", 1)[0].rstrip() + "\n"
MANIFEST_SRC = "function header() {" + HTML.split("  function header() {", 1)[1].split('\n  $("f-open").onclick', 1)[0]

DOM = r'''
  const matches = (n, part) => part.startsWith(".") ? (" " + (n.className || "") + " ").includes(" " + part.slice(1) + " ") : n.tag === part;
  const walk = (n, f) => { for (const c of n.children) { if (f(c)) return c; const r = walk(c, f); if (r) return r; } return null; };
  const mk = (tag) => {
    const n = {tag, className: "", children: [], dataset: {}, style: {}, attrs: {}, listeners: {}, parentElement: null, value: ""};
    let text = "";
    n.append = (...xs) => { for (const x of xs) {
      if (typeof x === "string") continue;
      if (x.parentElement) x.parentElement.children = x.parentElement.children.filter(child => child !== x);
      x.parentElement = n; n.children.push(x);
    } };
    n.replaceChildren = (...xs) => {
      for (const child of n.children) child.parentElement = null;
      n.children = []; text = ""; n.append(...xs);
    };
    Object.defineProperty(n, "textContent", {
      get() { return text + n.children.map(child => child.textContent).join(""); },
      set(value) { n.replaceChildren(); text = String(value); }
    });
    n.setAttribute = (k, v) => { n.attrs[k] = v; };
    n.addEventListener = (type, f) => { (n.listeners[type] = n.listeners[type] || []).push(f); };
    n.classList = {add: (c) => { n.className = (n.className + " " + c).trim(); }, remove() {}, toggle() {}};
    n.querySelector = (sel) => {            // «.a b», «.a», «tag»
      const parts = sel.split(" ");
      const first = (root, i) => {
        let found = null;
        walk(root, (c) => { if (matches(c, parts[i])) { const r = i === parts.length - 1 ? c : first(c, i + 1); if (r) { found = r; return true; } } return false; });
        return found;
      };
      return first(n, 0);
    };
    n.querySelectorAll = () => [];
    n.contains = (x) => x === n || n.children.some((c) => c.contains(x));
    n.replaceWith = () => {};
    Object.defineProperty(n, "innerHTML", {set(html) {
      n.replaceChildren(); for (const m of html.matchAll(/<span class="([^"]+)"><\/span>/g)) { const c = mk("span"); c.className = m[1]; n.append(c); }
    }});
    return n;
  };
  document.createElement = mk; document.createDocumentFragment = () => mk("fragment"); document.createTextNode = (t) => t;
  const els = {};                                                    // элементы страницы по id (список карточек — настоящий render)
  document.getElementById = (id) => els[id] || (els[id] = mk("div"));
  document.querySelector = (sel) => {
    const match = /^\[data-id="([^"]+)"\] (.+)$/.exec(sel);
    const card = match && els.list && els.list.children.find(c => c.dataset.id === match[1]);
    return card ? card.querySelector(match[2]) : null;
  };
  globalThis.window = {};
  globalThis.goToCard = () => {}; globalThis.schedulePlan = () => {};
  const type = (field, text) => { field.value = text; for (const f of field.listeners.input || []) f({}); };     // человек печатает
  const submit = (form) => { form.onsubmit({preventDefault() {}}); };
  const freeOf = (el) => el.querySelector(".free input"), noteOf = (el) => el.querySelector(".human-note");
  const formOf = (el) => el.querySelector(".free");
  const voiceOf = (el) => el.querySelector(".voice-draft");
  const stateOfCard = (el) => el.querySelector(".state");
  const press = (el, label) => walk(el, n => n.tag === "button" && n.textContent === label).onclick();
  globalThis.card = eval("(" + ''' + json.dumps(CARD_SRC) + r''' + ")");
  globalThis.render = eval("(" + ''' + json.dumps(RENDER_SRC) + r''' + ")");
  showAll = true;
  api = {voiceMode: null};
  man = {version: "v1", items: [], answer_states: {}, conflicts: [], card_conditions: {}};
  const item = (extra) => ({id: "c1", t: "0:01", speaker: "А", reply: "А: слово", text: "слово", question: "Как?", options: [{label: "да"}, {label: "нет"}],
                            seen_fp: "fp", ...extra});
  const free = (text, ts) => ({id: "c1", version: man.version, kind: "free", text, ts, source: "local"});
  const reset = () => { cardCache.clear(); drafts.clear(); editing.clear(); lostRecords.clear(); answers = {}; live = {}; };
  const oldNoteCard = () => {
    const it = item(); man.items = [it];
    type(noteOf(cardFor(it)), "старое примечание");
    const revised = {...it, rev: 2}; man.items = [revised]; render();
    return revised;
  };
  const editVoice = (it, c, text) => {
    voiceResult(it, {heard: "распознано"}, stateOfCard(c));
    type(voiceOf(c).querySelector("input"), text);
  };
'''


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class Drafts(unittest.TestCase):
    def run_page(self, body):
        result = page(DOM + body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_human_edit_survives_rebuild_over_prefilled_text(self):
        """T277c-3: в «Изменить ответ» поле заполнено прежним текстом страницы; человек его изменил или стёр, карточка пересобралась
        из-за чужого ответа — набранное остаётся; не тронутое человеком заменяется новым подставленным; примечание переносится."""
        self.run_page(r'''
          const it = item(); man.items = [it];
          const edit = (typed, change) => {
            reset(); editing.add("c1"); answers = {c1: free("старый", "t1")};
            const first = cardFor(it);
            if (freeOf(first).value !== "старый") throw Error("поле «Изменить ответ» не заполнено: " + freeOf(first).value);
            if (typed !== undefined) type(freeOf(first), typed);
            type(noteOf(first), "заметка");
            change();
            const second = cardFor(it);
            if (second === first) throw Error("карточка не пересобрана");
            if (noteOf(second).value !== "заметка") throw Error("примечание не перенесено: " + noteOf(second).value);
            return freeOf(second).value;
          };
          let v = edit("набрал сам", () => { answers = {c1: free("с другой вкладки", "t2")}; });
          if (v !== "набрал сам") throw Error("набранное затёрто: " + JSON.stringify(v));
          v = edit("", () => { answers = {c1: free("с другой вкладки", "t2")}; });
          if (v !== "") throw Error("стёртое поле заполнено: " + JSON.stringify(v));
          v = edit(undefined, () => { answers = {c1: free("с другой вкладки", "t2")}; });
          if (v !== "с другой вкладки") throw Error("не тронутое поле: " + JSON.stringify(v));
          v = edit(undefined, () => editing.delete("c1"));
          if (v !== "") throw Error("подставленное страницей перенесено: " + JSON.stringify(v));
          v = edit("своё", () => editing.delete("c1"));
          if (v !== "своё") throw Error("набранное потеряно: " + JSON.stringify(v));
        ''')

    def test_draft_does_not_move_to_another_place_after_pack_rebuild(self):
        """T280-1: пакет пересобран (другая версия), у карточки тот же id, но это другое место: набранное для прежнего не попадает
        в поле нового. Новая редакция того же места в той же версии текст получает (К-17: «ваш текст остался в поле»)."""
        self.run_page(r'''
          const it = item(); man.items = [it]; reset();
          const first = cardFor(it);
          type(freeOf(first), "для прежнего места"); type(noteOf(first), "заметка прежнего");
          // та же версия, редакция выросла — текст остаётся
          const revised = {...it, rev: 2, question: "Как теперь?"};
          man.items = [revised];
          let c = cardFor(revised);
          if (c === first || freeOf(c).value !== "для прежнего места" || noteOf(c).value !== "заметка прежнего") throw Error("новая редакция: " + freeOf(c).value);
          // пакет пересобран: версия другая — другое место с тем же id
          man.version = "v2";
          const other = {...it, text: "другое", question: "Что здесь?"}; man.items = [other];
          c = cardFor(other);
          if (freeOf(c).value !== "" || noteOf(c).value !== "") throw Error("черновик ушёл в другое место: " + freeOf(c).value + "/" + noteOf(c).value);
          // и не возвращается позже в той же версии
          type(freeOf(c), "новое"); const again = cardFor({...other, rev: 2});
          if (freeOf(again).value !== "новое") throw Error("свой черновик новой версии: " + freeOf(again).value);
        ''')

    def test_draft_survives_card_without_fields(self):
        """T280-2: карточка стала неприменимой (поля ответа и примечания нет), потом снова применима: черновик на месте."""
        self.run_page(r'''
          const it = item(); man.items = [it]; reset();
          answers = {c1: {id: "c1", version: "v1", option: 0, ts: "t1", source: "local"}};
          const first = cardFor(it);
          type(freeOf(first), "набираю ответ"); type(noteOf(first), "заметка");
          man.card_conditions = {c1: {cannot_apply: true}};              // место изменилось: ответ не внесётся
          const stale = cardFor(it);
          if (freeOf(stale)) throw Error("у неприменимой карточки есть поле ответа");
          man.card_conditions = {};
          const back = cardFor(it);
          if (back === stale || freeOf(back).value !== "набираю ответ") throw Error("черновик потерян: " + (freeOf(back) && freeOf(back).value));
          if (noteOf(back).value !== "заметка") throw Error("примечание потеряно: " + (noteOf(back) && noteOf(back).value));
        ''')

    def test_unchanged_prefill_sent_again_stays_in_field(self):
        """T280-4: «Изменить ответ», «Записать» без правки, связь оборвалась, режим изменения снят, карточка пересобралась:
        текст остаётся в поле, повторить можно сразу."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const it = item(); man.items = [it]; reset(); editing.add("c1"); answers = {c1: free("прежний текст", "t1")};
          global.fetch = async (url) => { if (url === "api/answer") throw new TypeError("Failed to fetch"); return {ok: true, status: 200, json: async () => ({answers: {c1: free("прежний текст", "t1")}})}; };
          api = localApi();
          const first = cardFor(it);
          submit(formOf(first));                                          // «Записать» с тем же текстом
          await new Promise((done) => setTimeout(done, 20));
          if (editing.has("c1")) throw Error("режим изменения не снят");
          const second = cardFor(it);
          if (second === first) throw Error("карточка не пересобрана");
          if (freeOf(second).value !== "прежний текст") throw Error("текст не остался в поле: " + JSON.stringify(freeOf(second).value));
        ''')

    def test_only_explicit_choice_carries_place_label(self):
        """Р4 (план Р, раздел 3): обычный ответ метки места не несёт и расхождение не снимает; явный выбор («Выбрать
        ответ …», «Написать свой и решить») на карточке с чужим ответом (ждёт подтверждения или расходятся) несёт
        метку, на готовой — нет. С каждым ответом уходит выбранный участник; служебное «choose» на сервер не уходит."""
        self.run_page(r'''
          const it = item({place_uid: "u1"}); man.items = [it]; reset();
          const sent = [], store = {};
          globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const people = [{user_id: "p-a", name: "Тест-А"}, {user_id: "p-b", name: "Тест-Б"}];
          global.fetch = async (url, opts) => { if (url === "api/answer") sent.push(JSON.parse(opts.body));
                                                return {ok: true, status: 200, json: async () => ({answers: {}, accepted: [],
                                                  participants: people, default_participant: "p-a"})}; };
          api = localApi();
          participants = people; defaultParticipant = "p-a";
          sessionStorage.setItem(WHO_KEY, "p-b");
          const places = [["waiting", 7], ["diverged", 8], ["ready", 9]];
          for (const choose of [false, true])
            for (const [state, seq] of places) {
              man.places = {c1: {state, place_seq: seq}};
              await api.answer({id: "c1", version: man.version, option: 1, ...(choose ? {choose} : {})});
            }
          deciding.set("c1", 10);                  // режим включён при метке 10, потом пришёл ответ: метка 11
          man.places = {c1: {state: "diverged", place_seq: 11}};
          await api.answer({id: "c1", version: man.version, option: 0});
          const labels = sent.map(b => b.seen_place_seq);
          if (JSON.stringify(labels) !== JSON.stringify([undefined, undefined, undefined, 7, 8, undefined, 10]))
            throw Error("метки: " + JSON.stringify(labels));
          if (deciding.has("c1")) throw Error("режим «решить» остался после принятого ответа");
          if (sent.some(b => b.participant !== "p-b" || "choose" in b)) throw Error("участник или choose: " + JSON.stringify(sent));
          sessionStorage.setItem(WHO_KEY, "чужой");
          await api.answer({id: "c1", version: man.version, option: 0});
          if (sent.at(-1).participant !== "p-a") throw Error("неизвестный участник не заменён участником установки");
        ''')

    def test_answer_carries_show_of_this_participant(self):
        """Р5 (TR-8): показ несёт участника; seq из ответа api/event уходит с ответом этого участника как show_seq вместе
        с вкладкой; у другого участника той же вкладки номера этого показа нет."""
        self.run_page(r'''
          const it = item({place_uid: "u1"}); man.items = [it]; reset();
          const events = [], sent = [], store = {}, people = [{user_id: "p-a", name: "Тест-А"}, {user_id: "p-b", name: "Тест-Б"}];
          globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          global.fetch = async (url, opts) => {
            if (url === "api/event") { events.push(JSON.parse(opts.body)); return {ok: true, status: 200, json: async () => ({stored: true, seq: 5})}; }
            if (url === "api/answer") sent.push(JSON.parse(opts.body));
            return {ok: true, status: 200, json: async () => ({answers: {}, accepted: [], participants: people, default_participant: "p-a"})}; };
          api = localApi();
          participants = people; defaultParticipant = "p-a";
          sessionStorage.setItem(WHO_KEY, "p-b");
          sendInteraction(it, "card_visible", participant());
          sendInteraction(it, "audio_play", participant());
          await new Promise(r => setTimeout(r, 0));
          if (events[0].participant !== "p-b" || "participant" in events[1]) throw Error("участник в событиях: " + JSON.stringify(events));
          await api.answer({id: "c1", version: man.version, option: 1});
          if (sent[0].show_seq !== 5 || sent[0].session !== pageSession) throw Error("ответ без показа: " + JSON.stringify(sent[0]));
          rememberParticipant("p-a");
          await api.answer({id: "c1", version: man.version, option: 1});
          if ("show_seq" in sent[1] || sent[1].participant !== "p-a") throw Error("чужой показ: " + JSON.stringify(sent[1]));
        ''')

    def test_answer_waits_for_show_in_flight(self):
        """T378-1: ответ, нажатый до возврата seq из api/event, ждёт отправки показа этого участника (не дольше
        SHOW_WAIT) и уходит с show_seq; показ, оставшийся без ответа, ответ не задерживает дольше предела."""
        self.run_page(r'''
          const it = item({place_uid: "u1"}); man.items = [it]; reset();
          const sent = [], people = [{user_id: "p-a", name: "Тест-А"}];
          let release = null, hang = false;
          global.fetch = async (url, opts) => {
            if (url === "api/event") {
              if (hang) return new Promise(() => {});
              await new Promise(r => { release = r; });
              return {ok: true, status: 200, json: async () => ({stored: true, seq: 9})}; }
            if (url === "api/answer") sent.push(JSON.parse(opts.body));
            return {ok: true, status: 200, json: async () => ({answers: {}, accepted: [], participants: people, default_participant: "p-a"})}; };
          api = localApi(); participants = people; defaultParticipant = "p-a";
          sendInteraction(it, "card_visible", participant());
          const answered = api.answer({id: "c1", version: man.version, option: 1});
          await new Promise(r => setTimeout(r, 20));
          if (sent.length) throw Error("ответ ушёл, не дождавшись показа");
          release(); await answered;
          if (sent[0].show_seq !== 9) throw Error("ответ без показа в пути: " + JSON.stringify(sent[0]));
          hang = true;
          const it2 = item({id: "c2", place_uid: "u2"}); man.items.push(it2);
          sendInteraction(it2, "card_visible", participant());
          const t0 = Date.now();
          await api.answer({id: "c2", version: man.version, option: 1});
          if (Date.now() - t0 > SHOW_WAIT + 1000 || "show_seq" in sent[1]) throw Error("ответ не дождался предела: " + JSON.stringify(sent[1]));
        ''')

    def test_diverged_card_offers_explicit_choice(self):
        """Р4: на спорной карточке — ответы с именами и кнопки «Выбрать ответ <имя>» (тот же вариант или текст, явный
        выбор) и «Написать свой и решить» (режим: следующий ответ карточки решит место; кнопка снимает режим)."""
        self.run_page(r'''
          const it = item({place_uid: "u1"}); man.items = [it]; reset();
          man.places = {c1: {state: "diverged", place_seq: 5, answers: [
            {author: "Тест-А", kind: "option", option: 1}, {author: "Тест-Б", kind: "free", text: "тот"}]}};
          const sent = [];
          api = {voiceMode: null, answer: async (a) => { sent.push(a); return {accepted: [{}]}; }, load: async () => answers};
          let c = cardFor(it);
          if (!c.querySelector(".conflict").textContent.includes("Тест-Б: «тот»")) throw Error("нет ответа с именем");
          press(c, "Выбрать ответ Тест-Б");
          press(c, "Выбрать ответ Тест-Б");          // O377-4: второй щелчок во время отправки не шлёт второй выбор
          await new Promise(r => setImmediate(r));
          if (sent.length !== 1) throw Error("двойной щелчок отправил " + sent.length);
          press(c, "Выбрать ответ Тест-А");
          await new Promise(r => setImmediate(r));
          const got = sent.map(a => [a.text, a.option, a.choose]);
          if (JSON.stringify(got) !== JSON.stringify([["тот", undefined, true], [undefined, 1, true]])) throw Error("выбор: " + JSON.stringify(got));
          press(c, "Написать свой и решить");
          if (!deciding.has("c1")) throw Error("режим «решить» не включён");
          c = cardFor(it);
          if (!c.textContent.includes(DECIDE_TEXT)) throw Error("нет подсказки режима");
          press(c, "Не решать своим ответом");
          if (deciding.has("c1")) throw Error("режим не снят");
          // O377-5: два ответа облачных страниц — подписи кнопок различаются ответом и временем
          man.places = {c1: {state: "diverged", place_seq: 6, answers: [
            {author: "облачная страница", kind: "option", option: 0, ts: "2026-12-09T10:00:00Z"},
            {author: "облачная страница", kind: "option", option: 1, ts: "2026-12-09T10:05:00Z"}]}};
          c = cardFor(it);
          const labels = [];
          const walkAll = (n) => { for (const x of n.children) { if (x.tag === "button" && x.textContent.startsWith("Выбрать ответ")) labels.push(x.textContent); walkAll(x); } };
          walkAll(c);
          if (labels.length !== 2 || labels[0] === labels[1] || !labels[0].startsWith("Выбрать ответ облачной страницы (вариант 1"))
            throw Error("подписи: " + JSON.stringify(labels));
        ''')

    def test_participant_choice_survives_unavailable_storage(self):
        """T377-4: хранилище вкладки недоступно (исключение) — выбор участника держится в памяти страницы, а не
        подменяется молча пользователем установки."""
        self.run_page(r'''
          globalThis.sessionStorage = {getItem() { throw new Error("SecurityError"); }, setItem() { throw new Error("SecurityError"); }};
          participants = [{user_id: "p-a", name: "Тест-А"}, {user_id: "p-b", name: "Тест-Б"}]; defaultParticipant = "p-a";
          if (participant() !== "p-a") throw Error("по умолчанию — не участник установки");
          rememberParticipant("p-b");
          if (participant() !== "p-b") throw Error("выбор потерян: " + participant());
        ''')

    def test_unknown_outcome_is_not_confirmed_by_another_revision(self):
        """T280-5: ответ, отправленный на редакцию 1, потерян; перечитанный ответ на редакцию 2 с тем же вариантом и примечанием
        его не подтверждает; ответ на ту же редакцию — подтверждает."""
        self.run_page(r'''
          global.setTimeout = () => 0;
          const mode = {textContent: "", style: {}};
          els["mode-note"] = mode;
          note = (text) => { mode.textContent = text; };
          flash = () => {};
          const it = item(); man.items = [it]; reset();
          global.fetch = async (url) => { if (url === "api/answer") throw new TypeError("Failed to fetch"); return {ok: true, status: 200, json: async () => ({answers: {}})}; };
          api = localApi();
          const card1 = cardFor(it); type(noteOf(card1), "сверил");
          await send(it, {option: 1}, card1.querySelector(".state"));
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("нет предупреждения: " + mode.textContent);
          const got = (rev) => ({id: "c1", version: "v1", kind: "option", option: 1, human_note: "сверил", ts: "t2", source: "local", ...(rev > 1 ? {rev} : {})});
          resolveLost({c1: got(2)});
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("другая редакция подтвердила: " + mode.textContent);
          resolveLost({c1: {...got(1), version: "v2"}});
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("другая версия пакета подтвердила: " + mode.textContent);
          resolveLost({c1: got(1)});
          if (mode.textContent !== "") throw Error("та же редакция не подтвердила: " + mode.textContent);
        ''')

    def test_draft_and_unknown_outcome_survive_page_reload(self):
        """T280-3: черновик и невыясненный исход переживают перезагрузку страницы (sessionStorage вкладки); в другой версии
        пакета — нет."""
        self.run_page(r'''
          global.setTimeout = () => 0;
          const store = {}; globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const mode = {textContent: "", style: {}};
          els["mode-note"] = mode;
          note = (text) => { mode.textContent = text; };
          flash = () => {};
          const it = item(); man.items = [it]; reset(); lostBanner = "";
          global.fetch = async (url) => { if (url === "api/answer") throw new TypeError("Failed to fetch"); return {ok: true, status: 200, json: async () => ({answers: {}})}; };
          api = localApi();
          const first = cardFor(it); type(freeOf(first), "набрано до перезагрузки"); type(noteOf(first), "заметка");
          await send(it, {option: 1}, first.querySelector(".state"));      // исход неизвестен: запись попадает в хранилище
          persistState();                                                  // и страница уходит (pagehide)
          // «перезагрузка»: память страницы пуста, хранилище вкладки осталось
          cardCache.clear(); drafts.clear(); lostRecords.clear(); lostBanner = ""; mode.textContent = "";
          if (!restoreState()) throw Error("невыясненный исход не восстановлен");
          if (!mode.textContent.startsWith("Карточка 1: Связь с программой оборвалась")) throw Error("нет предупреждения: " + mode.textContent);
          const reloaded = cardFor(it);
          if (freeOf(reloaded).value !== "набрано до перезагрузки" || noteOf(reloaded).value !== "заметка") throw Error("черновик не вернулся: " + freeOf(reloaded).value);
          // другая версия пакета — чужие черновики и предупреждения не нужны
          cardCache.clear(); drafts.clear(); lostRecords.clear(); man.version = "v2";
          if (restoreState() || drafts.size || lostRecords.size) throw Error("восстановлено для другой версии пакета");
        ''')

    def test_unknown_outcome_is_not_confirmed_by_new_pack_loaded_while_rereading(self):
        """T280b-1: версия пакета отправленного ответа запоминается в момент отправки. Ответ потерян, а при перечитывании
        загрузился новый пакет (другая версия) с тем же id и той же редакцией; его ответ с тем же вариантом не подтверждает
        отправленное."""
        reload_src = "async function reloadManifest(" + HTML.split("  async function reloadManifest(", 1)[1].split("\n  }\n", 1)[0] + "\n  }"
        self.run_page(r'''
          global.setTimeout = () => 0;
          globalThis.reloadManifest = eval("(" + ''' + json.dumps(reload_src) + r''' + ")");
          globalThis.header = () => {};
          const mode = {textContent: "", style: {}};
          els["mode-note"] = mode;
          note = (text) => { mode.textContent = text; };
          flash = () => {};
          const it = item(); man.items = [it]; reset();
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url) => {
            if (url === "api/answer") throw new TypeError("Failed to fetch");
            if (url === "manifest.json") return reply({version: "v2", pack_rev: 0, items: [it], answer_states: {}});
            return reply({pack_version: "v2", pack_rev: 0, answers: {c1: {id: "c1", version: "v2", kind: "option", option: 1, ts: "t2", source: "local"}}});
          };
          api = localApi();
          const card1 = cardFor(it);
          await send(it, {option: 1}, card1.querySelector(".state"));
          if (man.version !== "v2") throw Error("новый пакет не загружен: " + man.version);
          if (!lostRecords.has("c1")) throw Error("ответ нового пакета подтвердил отправленное: " + mode.textContent);
          if (!mode.textContent.startsWith("Карточка 1:")) throw Error("нет предупреждения: " + mode.textContent);
        ''')

    def test_incomplete_manifest_keeps_pack_and_drafts(self):
        """T302-8: обновление без version не заменяет карточки и не стирает сохранённые черновики."""
        self.run_page(r'''
          globalThis.reloadManifest = eval("(() => {" + ''' + json.dumps(MANIFEST_SRC) + r''' + "return reloadManifest;})()");
          let saved;
          globalThis.sessionStorage = {getItem: () => saved, setItem: (_, value) => { saved = value; }};
          const it = item(); man.items = [it];
          const old = man;
          render();
          const first = cardFor(it);
          type(freeOf(first), "свой ответ"); type(noteOf(first), "заметка");
          global.fetch = async url => ({
            ok: true, json: async () => url === "manifest.json" ? {items: []} : {pack_version: "v2"},
          });
          api = localApi();
          await refreshOnReturn();
          if (man !== old || !$("list").contains(first)) throw Error("неполный пакет заменил прежний");
          persistState();
          cardCache.clear(); drafts.clear(); restoreState();
          const rebuilt = cardFor(it);
          if (freeOf(rebuilt).value !== "свой ответ" || noteOf(rebuilt).value !== "заметка")
            throw Error("черновики не восстановились");
        ''')

    def test_null_manifest_at_start_shows_load_error(self):
        """T302-9: при первом открытии null даёт сообщение об ошибке загрузки."""
        start_src = "async function start()" + HTML.split("  async function start()", 1)[1].split("\n  start();", 1)[0]
        self.run_page(MANIFEST_SRC + start_src + r'''
          man = null;
          global.fetch = async url => {
            if (url !== "manifest.json") throw Error("загрузка продолжилась без пакета");
            return {ok: true, json: async () => null};
          };
          await start();
          if (!$("sub").textContent.startsWith("Пакет разбора не найден:"))
            throw Error("нет сообщения об ошибке загрузки пакета");
        ''')

    def test_restored_draft_equal_to_prefill_is_kept(self):
        """T280b-2: черновик набран человеком, страница перезагружена и восстановила его из sessionStorage; он совпал с подставленным
        в новое поле текстом — поле тоже помечается тронутым, черновик не удаляется при сохранении состояния и остаётся, когда
        подставленный ответ позже меняется."""
        self.run_page(r'''
          const store = {}; globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const it = item(); man.items = [it]; reset(); editing.add("c1"); answers = {c1: free("текст", "t1")};
          const typed = cardFor(it);
          type(freeOf(typed), "текст");                                    // человек набрал (в том числе то же, что подставлено)
          persistState();
          cardCache.clear(); drafts.clear();                               // «перезагрузка»
          if (restoreState() !== false || !drafts.get("c1")) throw Error("черновик не восстановлен из хранилища");
          const first = cardFor(it);
          if (freeOf(first).value !== "текст") throw Error("поле: " + freeOf(first).value);
          persistState();                                                  // сохранение состояния: harvest по полям карточки
          if (!drafts.get("c1") || drafts.get("c1").free.v !== "текст") throw Error("черновик удалён сохранением состояния");
          answers = {c1: free("чужой", "t2")};                              // подставленный ответ изменился в другой вкладке
          const second = cardFor(it);
          if (second === first) throw Error("карточка не пересобрана");
          if (freeOf(second).value !== "текст") throw Error("черновик затёрт: " + JSON.stringify(freeOf(second).value));
        ''')

    def test_draft_for_earlier_revision_is_warned_and_not_sent_at_once(self):
        """T280c-1: карточка обновилась в фоне (возврат на вкладку, повторное чтение), редакция выросла без отказа сервера:
        набранный текст переносится, но на карточке предупреждение, а первое «Записать» (или ответ с примечанием) только
        повторяет его; второе нажатие отправляет. Пересборка на той же редакции предупреждения не даёт; «Пропустить» не блокируется."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          api = localApi();
          const it = item(); man.items = [it]; reset();
          const first = cardFor(it);
          type(freeOf(first), "для первой редакции");
          // та же редакция, ответ изменился — предупреждения нет
          answers = {c1: {id: "c1", version: "v1", option: 0, ts: "t0", source: "local"}};
          const same = cardFor(it);
          if (same === first || same.querySelector(".state").textContent.includes("прежней редакции")) throw Error("предупреждение без смены редакции");
          // редакция выросла в фоне
          const revised = {...it, rev: 2, question: "Как теперь?"}; man.items = [revised];
          const second = cardFor(revised);
          if (freeOf(second).value !== "для первой редакции") throw Error("текст не перенесён: " + freeOf(second).value);
          const st = second.querySelector(".state");
          submit(formOf(second)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length) throw Error("первое «Записать» отправило текст прежней редакции");
          if (!st.textContent.includes("прежней редакции")) throw Error("нет предупреждения на карточке: " + st.textContent);
          submit(formOf(second)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length !== 1 || posted[0].text !== "для первой редакции" || posted[0].rev !== 2) throw Error("второе нажатие: " + JSON.stringify(posted));
          // перестройка после подтверждения предупреждения не повторяет
          answers = {c1: {id: "c1", version: "v1", kind: "free", text: "для первой редакции", ts: "t3", source: "local"}};
          const third = cardFor(revised);
          if (third.querySelector(".state").textContent.includes("прежней редакции")) throw Error("предупреждение повторено после подтверждения");
          // примечание к прежней редакции: ответ вариантом блокируется один раз, «Пропустить» — нет
          posted.length = 0; reset();
          const n1 = cardFor(it); type(noteOf(n1), "заметка");
          man.items = [revised]; const n2 = cardFor(revised);
          const state2 = n2.querySelector(".state");
          await send(revised, {kind: "skip", text: "пропущено"}, state2);
          if (posted.length !== 1 || "human_note" in posted[0]) throw Error("пропуск заблокирован или отправил примечание: " + JSON.stringify(posted));
          posted.length = 0;
          await send(revised, {option: 0}, state2);
          if (posted.length) throw Error("ответ с примечанием к прежней редакции отправлен сразу");
          if (!state2.textContent.includes("примечание написано к прежней редакции")) throw Error("нет предупреждения о примечании: " + state2.textContent);
          await send(revised, {option: 0}, state2);
          if (posted.length !== 1 || posted[0].human_note !== "заметка") throw Error("повторное нажатие: " + JSON.stringify(posted));
        ''')

    def test_draft_restored_after_reload_for_newer_revision_is_warned(self):
        """T280c-1 после перезагрузки: черновик восстановлен из sessionStorage, а карточка уже новой редакции — то же предупреждение."""
        self.run_page(r'''
          const store = {}; globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const it = item(); man.items = [it]; reset();
          const first = cardFor(it); type(freeOf(first), "набрано"); persistState();
          cardCache.clear(); drafts.clear(); restoreState();
          const revised = {...it, rev: 2}; man.items = [revised];
          const c = cardFor(revised);
          if (freeOf(c).value !== "набрано") throw Error("черновик не восстановлен: " + freeOf(c).value);
          if (!c.querySelector(".state").textContent.includes("прежней редакции")) throw Error("нет предупреждения: " + c.querySelector(".state").textContent);
        ''')

    def test_draft_without_revision_from_older_page_is_warned(self):
        """T280d-1: черновик в sessionStorage сохранён прежней версией страницы, без редакции. Редакция, к которой он набран,
        неизвестна: после перезагрузки текст восстанавливается, но не уходит с первого нажатия."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          api = localApi();
          const store = {"cards-page-state": JSON.stringify({ver: "v1", drafts: {c1: {ver: "v1", free: "набрано раньше"}}, lost: {}})};
          globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const it = item({rev: 2}); man.items = [it]; reset(); restoreState();
          const c = cardFor(it);
          if (freeOf(c).value !== "набрано раньше") throw Error("черновик не восстановлен: " + freeOf(c).value);
          submit(formOf(c)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length) throw Error("текст неизвестной редакции ушёл с первого нажатия");
          submit(formOf(c)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length !== 1 || posted[0].text !== "набрано раньше") throw Error("второе нажатие: " + JSON.stringify(posted));
        ''')

    def test_first_press_does_not_confirm_draft_across_reload(self):
        """T280d-2: после первого нажатия (предупреждение повторено, ответ не отправлен) страница уходит и перезагружается:
        черновик по-прежнему «к прежней редакции» — предупреждение возвращается, первое нажатие снова ничего не отправляет.
        Подтверждённая второй раз и отправленная запись — к нынешней редакции: после перезагрузки предупреждения нет."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          api = localApi();
          const store = {}; globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const it = item(); man.items = [it]; reset();
          const first = cardFor(it); type(freeOf(first), "набрано к первой");
          const revised = {...it, rev: 2}; man.items = [revised];
          const second = cardFor(revised);
          submit(formOf(second));                                         // первое нажатие: предупреждение повторено
          persistState();                                                 // страница уходит
          cardCache.clear(); drafts.clear(); restoreState();             // перезагрузка
          const reloaded = cardFor(revised);
          submit(formOf(reloaded)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length) throw Error("после перезагрузки первое нажатие отправило текст прежней редакции");
          submit(formOf(reloaded)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length !== 1) throw Error("второе нажатие: " + JSON.stringify(posted));
          persistState();                                                 // отправлено: черновик — к редакции 2
          cardCache.clear(); drafts.clear(); restoreState();
          const again = cardFor(revised);
          if (freeOf(again).value !== "набрано к первой") throw Error("черновик потерян: " + freeOf(again).value);
          if (again.querySelector(".state").textContent.includes("прежней редакции")) throw Error("предупреждение после подтверждённой отправки");
        ''')

    def test_each_field_keeps_its_own_revision(self):
        """T280e-1: у своего ответа и примечания своя редакция. Примечание набрано к редакции 1; на редакции 2 поля примечания нет,
        человек отправляет свой ответ (два нажатия) — примечанию это не подтверждение: когда поле вернётся, оно снова с предупреждением."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          api = localApi();
          const it = item(); man.items = [it]; reset();
          const first = cardFor(it); type(freeOf(first), "свой ответ"); type(noteOf(first), "заметка к первой");
          const noNote = {...it, rev: 2, seen_fp: undefined}; man.items = [noNote];       // на редакции 2 примечания нет
          const second = cardFor(noNote);
          if (noteOf(second)) throw Error("поле примечания есть");
          submit(formOf(second)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length) throw Error("свой ответ к прежней редакции ушёл с первого нажатия");
          submit(formOf(second)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length !== 1 || posted[0].text !== "свой ответ" || "human_note" in posted[0]) throw Error("второе нажатие: " + JSON.stringify(posted));
          // поле примечания вернулось (редакция 2, с поправкой): невидимое прежде примечание не считается подтверждённым
          posted.length = 0;
          const withNote = {...it, rev: 2}; man.items = [withNote];
          answers = {c1: {id: "c1", version: "v1", option: 1, ts: "t9", source: "local"}};      // карточка пересобирается
          const third = cardFor(withNote);
          if (noteOf(third).value !== "заметка к первой") throw Error("примечание не вернулось: " + noteOf(third).value);
          await send(withNote, {option: 0}, third.querySelector(".state"));
          if (posted.length) throw Error("примечание к прежней редакции ушло с первого нажатия");
          await send(withNote, {option: 0}, third.querySelector(".state"));
          if (posted.length !== 1 || posted[0].human_note !== "заметка к первой") throw Error("второе нажатие: " + JSON.stringify(posted));
        ''')

    def test_draft_paths_matrix(self):
        """Все пути черновика (T280e-1, четвёртый круг): поля (свой ответ, примечание, оба) × что сделано со страницей (фоновое
        обновление редакции, перезагрузка, то и другое) × что отправляется («Записать» берёт оба поля, ответ вариантом — только
        примечание) × нажатия. Отправка, берущая устаревшее поле, с первого нажатия не уходит и уходит со второго; поле, которое
        отправка не берёт, остаётся устаревшим и предупреждает позже."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          const store = {}; globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          api = localApi();
          const wait = () => new Promise((done) => setTimeout(done, 3));
          for (const typed of [["free"], ["note"], ["free", "note"]])
          for (const how of ["refresh", "reload", "both"])
          for (const action of ["submit", "option"]) {
            const label = typed.join("+") + " / " + how + " / " + action;
            const it = item(); man.items = [it]; reset(); posted.length = 0;
            const first = cardFor(it);
            if (typed.includes("free")) type(freeOf(first), "свой");
            if (typed.includes("note")) type(noteOf(first), "заметка");
            const revised = {...it, rev: 2}; man.items = [revised];
            if (how !== "refresh") { persistState(); cardCache.clear(); drafts.clear(); restoreState(); }
            let c = cardFor(revised);                                   // редакция выросла (или страница открыта заново на ней)
            const press = async () => {
              if (action === "submit") { if (!freeOf(c).value) freeOf(c).value = "ответ"; submit(formOf(c)); }
              else await send(revised, {option: 0}, c.querySelector(".state"));
              await wait();
            };
            const mustWarn = action === "submit" ? typed.length > 0 : typed.includes("note");
            await press();
            if (mustWarn && posted.length) throw Error(label + ": устаревшее ушло с первого нажатия");
            if (!mustWarn && posted.length !== 1) throw Error(label + ": нечего предупреждать, а не отправлено: " + posted.length);
            if (mustWarn) { await press(); if (posted.length !== 1) throw Error(label + ": второе нажатие: " + posted.length); }
            // поле, которое отправка не взяла, остаётся устаревшим
            if (action === "option" && typed.includes("free")) {
              posted.length = 0; const before = c;
              if (cardFor(revised) !== before) c = cardFor(revised);
              submit(formOf(c)); await wait();
              if (posted.length) throw Error(label + ": нетронутый свой ответ стал подтверждённым");
            }
          }
        ''')

    def test_older_draft_format_gives_each_field_unknown_revision(self):
        """T280f-1: в sessionStorage черновик прежней страницы (поля строками и одна общая rev, равная нынешней редакции карточки).
        Общая rev могла быть поставлена не тому полю, поэтому каждое поле получает неизвестную редакцию: оба предупреждают."""
        self.run_page(r'''
          LOST_RECHECK_MS = 0; note = () => {};
          const posted = [];
          const reply = (b) => ({ok: true, status: 200, json: async () => b});
          global.fetch = async (url, o) => {
            if (url === "api/answer") { posted.push(JSON.parse(o.body)); return reply({accepted: [{id: "c1", answer: "да"}]}); }
            return reply({answers: {}});
          };
          api = localApi();
          const store = {"cards-page-state": JSON.stringify({ver: "v1", drafts: {c1: {ver: "v1", rev: 2, free: "свой", note: "заметка"}}, lost: {}})};
          globalThis.sessionStorage = {getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};
          const it = item({rev: 2}); man.items = [it]; reset(); restoreState();
          const c = cardFor(it);
          if (freeOf(c).value !== "свой" || noteOf(c).value !== "заметка") throw Error("черновик не восстановлен");
          await send(it, {option: 0}, c.querySelector(".state"));
          if (posted.length) throw Error("примечание старого вида ушло с первого нажатия как актуальное");
          submit(formOf(c)); await new Promise((done) => setTimeout(done, 5));
          if (posted.length) throw Error("свой ответ старого вида ушёл с первого нажатия как актуальный");
        ''')

    def test_voice_correction_survives_stale_note_warning(self):
        """T280s-1: предупреждение не уничтожает исправленный голосовой ответ и кнопку."""
        self.run_page(r'''
          const posted = [];
          api = {voiceMode: null, answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          const revised = oldNoteCard(), c = cardFor(revised);
          editVoice(revised, c, "исправленный ответ");
          const edit = voiceOf(c).querySelector("input"), confirm = voiceOf(c).querySelector("button");
          await confirm.onclick();
          if (posted.length || voiceOf(c).querySelector("input") !== edit || voiceOf(c).querySelector("button") !== confirm || edit.value !== "исправленный ответ")
            throw Error("предупреждение уничтожило исправление или отправило ответ");
          if (!stateOfCard(c).textContent.includes("примечание написано к прежней редакции")) throw Error("нет предупреждения");
          await confirm.onclick();
          if (posted.length !== 1 || posted[0].text !== "исправленный ответ" || !posted[0].heard) throw Error("повторное подтверждение");
          if (voiceOf(c).querySelector("input")) throw Error("после принятия голосовой черновик остался");
        ''')

    def test_text_content_removes_children(self):
        """T302-3: браузер удаляет поле и кнопку при присваивании textContent контейнеру."""
        self.run_page(r'''
          const state = mk("div"), edit = mk("input"), button = mk("button");
          state.append(edit, button);
          state.textContent = "Сохраняю…";
          if (state.querySelector("input") || state.querySelector("button") || edit.parentElement || button.parentElement)
            throw Error("textContent не удалил дочерние элементы");
        ''')

    def test_voice_correction_survives_revision_between_presses(self):
        """T302-1/2: новая редакция показывает исправление и требует нового подтверждения."""
        self.run_page(r'''
          const posted = [];
          api = {voiceMode: null, answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          const revised = oldNoteCard(), c = cardFor(revised);
          editVoice(revised, c, "исправление");
          await press(voiceOf(c), "Подтвердить");
          if (posted.length) throw Error("первое нажатие отправило ответ");
          const newer = {...revised, rev: 3, question: "Что теперь?"}; man.items = [newer]; render();
          const newCard = cardFor(newer);
          if (newCard === c || voiceOf(newCard).querySelector("input")?.value !== "исправление") throw Error("исправление потеряно при пересборке");
          await press(voiceOf(newCard), "Подтвердить");
          if (posted.length || !stateOfCard(newCard).textContent.includes("голосовой ответ дан на прежний вопрос"))
            throw Error("прежнее подтверждение перенеслось на новый вопрос");
          await press(voiceOf(newCard), "Подтвердить");
          const [a] = posted;
          if (posted.length !== 1 || a.rev !== 3 || a.text !== "исправление" || !a.heard || a.human_note !== "старое примечание")
            throw Error("отправлен неверный ответ: " + JSON.stringify(posted));
        ''')

    def test_voice_correction_survives_stale_server_rejection(self):
        """T302-1: отказ после второго клика; поле есть и до ответа сервера, и на показанной новой редакции."""
        self.run_page(r'''
          const posted = [];
          let reject;
          const revised = oldNoteCard(), c = cardFor(revised);
          const newer = {...revised, rev: 3, question: "Другой вопрос?"};
          api.answer = async (a) => {
            posted.push(a);
            const result = await new Promise(resolve => { reject = resolve; });
            man.items = [newer];
            return result;
          };
          editVoice(revised, c, "исправленный ответ");
          await press(voiceOf(c), "Подтвердить");
          if (posted.length) throw Error("ответ ушёл без повторного клика");
          const saving = press(voiceOf(c), "Подтвердить");
          if (posted.length !== 1 || posted[0].rev !== 2 || voiceOf(c).querySelector("input")?.value !== "исправленный ответ")
            throw Error("поле исчезло до ответа сервера");
          reject({rejected: [{why: STALE}]});
          await saving;
          const newCard = document.getElementById("list").children[0];
          if (newCard.dataset.rev !== "3" || voiceOf(newCard).querySelector("input")?.value !== "исправленный ответ")
            throw Error("исправление потеряно после отказа");
          if (stateOfCard(newCard).textContent !== STALE_TEXT) throw Error("нет точного сообщения об отказе");
        ''')

    def test_repeat_discards_voice_and_resets_stale_note_confirmation(self):
        """T302-2: «Повторить» снимает подтверждение, даже если вновь выбран тот же текст."""
        self.run_page(r'''
          const posted = [];
          api = {voiceMode: null, answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          const revised = oldNoteCard(), c = cardFor(revised);
          editVoice(revised, c, "мой ответ");
          await press(voiceOf(c), "Подтвердить");
          press(voiceOf(c), "Повторить");
          if (voiceOf(c).querySelector("input") || !stateOfCard(c).textContent.includes("Запишите ответ заново"))
            throw Error("«Повторить» не сняло прежний голосовой ответ");
          if (pendingConfirmation.has(c)) throw Error("«Повторить» оставило подтверждение");
          editVoice(revised, c, "мой ответ");
          await press(voiceOf(c), "Подтвердить");
          if (posted.length || !stateOfCard(c).textContent.includes("примечание написано к прежней редакции"))
            throw Error("новая запись отправилась с примечанием без предупреждения");
          await press(voiceOf(c), "Подтвердить");
          if (posted.length !== 1 || posted[0].human_note !== "старое примечание") throw Error("нет отправки после нового подтверждения");
        ''')

    def test_stale_rejection_does_not_claim_voice_field_is_visible_when_card_is_unavailable(self):
        """T302-1: если новая карточка временно без поля, отказ не обещает, что оно на экране."""
        self.run_page(r'''
          const revised = oldNoteCard(), c = cardFor(revised);
          const newer = {...revised, rev: 3};
          api.answer = async () => {
            man.items = [newer]; man.card_conditions = {c1: {cannot_apply: true}};
            return {rejected: [{why: STALE}]};
          };
          editVoice(revised, c, "мой ответ");
          await press(voiceOf(c), "Подтвердить");
          await press(voiceOf(c), "Подтвердить");
          const unavailable = document.getElementById("list").children[0];
          if (voiceOf(unavailable) || stateOfCard(unavailable).textContent.includes("остался в поле"))
            throw Error("сообщение обещает голосовое поле на неприменимой карточке");
          man.card_conditions = {}; render();
          if (voiceOf(cardFor(newer)).querySelector("input")?.value !== "мой ответ") throw Error("исправление не вернулось");
        ''')

    def test_switching_answer_resets_stale_note_confirmation(self):
        """T302-2: предупреждение для варианта А не подтверждает вариант Б или голосовой ответ."""
        self.run_page(r'''
          const posted = [];
          api = {voiceMode: null, answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          const revised = oldNoteCard(), c = cardFor(revised);
          const [yes, no] = c.querySelector(".opts").children;
          await yes.onclick(); await no.onclick(); await yes.onclick();
          if (posted.length) throw Error("подтверждение перенеслось между вариантами");
          editVoice(revised, c, "мой ответ");
          await press(voiceOf(c), "Подтвердить");
          await no.onclick();
          if (posted.length || voiceOf(c).querySelector("input")?.value !== "мой ответ")
            throw Error("подтверждение голосового ответа перешло варианту или текст исчез");
          await no.onclick();
          if (posted.length !== 1 || posted[0].option !== 1 || posted[0].human_note !== "старое примечание")
            throw Error("не отправлен подтверждённый вариант");
        ''')

    def test_new_recording_resets_stale_note_confirmation(self):
        """T302-2: начало новой записи снимает подтверждение сразу, ещё до нового результата."""
        self.run_page(r'''
          const posted = [];
          Object.defineProperty(globalThis, "navigator", {value: {mediaDevices: {getUserMedia: async () => ({})}}});
          globalThis.MediaRecorder = window.MediaRecorder = class { start() {} };
          api = {voiceMode: "record", answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          const revised = oldNoteCard(), c = cardFor(revised);
          editVoice(revised, c, "мой ответ");
          await press(voiceOf(c), "Подтвердить");
          await press(c, "Ответить голосом");
          await press(voiceOf(c), "Подтвердить");
          if (posted.length || !stateOfCard(c).textContent.includes("примечание написано к прежней редакции"))
            throw Error("начало записи не сняло прежнее подтверждение");
        ''')

    def test_typing_does_not_confirm_old_draft(self):
        """T280s-2: правка каждого устаревшего поля не заменяет явного повторного нажатия."""
        self.run_page(r'''
          const posted = [];
          api = {voiceMode: null, answer: async (a) => { posted.push(a); return {accepted: [{}]}; }};
          for (const key of ["free", "note"]) {
            reset(); posted.length = 0;
            const it = item(); man.items = [it];
            const first = cardFor(it); type(key === "free" ? freeOf(first) : noteOf(first), "старое");
            const revised = {...it, rev: 2}; man.items = [revised];
            const c = cardFor(revised), field = key === "free" ? freeOf(c) : noteOf(c);
            type(field, "старое!");
            if (key === "free") submit(formOf(c)); else await send(revised, {option: 0}, c.querySelector(".state"));
            if (posted.length) throw Error(key + ": ввод снял защиту");
            if (key === "free") submit(formOf(c)); else await send(revised, {option: 0}, c.querySelector(".state"));
            await new Promise((done) => setTimeout(done, 5));
            if (posted.length !== 1) throw Error(key + ": повторное нажатие не отправило");
          }
        ''')

    def test_page_wiring(self):
        """Запуск страницы: состояние восстанавливается до первого чтения списка, сохраняется при вводе и уходе со страницы."""
        start = HTML.split("async function start()", 1)[1]
        self.assertLess(start.index("restoreState();"), start.index("answers = await api.load();"))
        self.assertIn('$("list").addEventListener("input", persistState)', HTML)
        self.assertIn('window.addEventListener("pagehide", persistState)', HTML)


if __name__ == "__main__":
    unittest.main()
