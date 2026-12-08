"""Сторож номера карточки (слово владельца 08.12.2026: «ВСЕГДА НУМЕРОВАТЬ КАРТОЧКИ», «НОМЕРА ДЛЯ ВАС А НЕ ДЛЯ МЕНЯ»).

Номер карточки №N — место карточки в пакете с 1, одна функция: `review_answers.card_order` в программе и `cardNo` на
странице. Тест падает, если:
- на странице хоть одна карточка отрисована без номера первым в шапке — при обоих фильтрах и во всех состояниях;
- номер на странице расходится с отчётом «Применить» или списком перед ним;
- в коде появился другой способ посчитать номер карточки;
- инструмент MCP или команда rt.py о карточках отдаёт агенту ответ мимо `with_card_order`;
- ответ программы о карточке (настоящий отчёт «Применить») после `numbered` называет карточку без её номера.
Node.js для страницы; данные синтетические, во временной папке.
"""
import ast
import json
import re
import shutil
import unittest

from test_cards_drafts import DOM, HTML
from test_cards_ui_buttons import page
import test_pause_buttons_short_answers as six
from test_pause_buttons_short_answers import AS_IS, files

PROJECT = six.PROJECT
review_pack = six.review_pack
core_apply = six.core_apply
PLAN_SRC = "  const placeReasons" + HTML.split("  const placeReasons", 1)[1].split("  // T257b-2", 1)[0]

# все состояния карточки, которые меняют её вид: ответа нет, сохранён, применён, пропущен, оставлен человеку,
# неприменимая (9.3), конфликт, новая редакция вопроса, без звука, клипы удалены, «Изменить ответ»
PAGE_STATES = r'''
  const st = (s) => ({state: s, ts: "t1", source: "local"});
  const ans = (id, extra) => ({id, version: man.version, ts: "t1", source: "local", kind: "option", option: 0, ...extra});
  const ids = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9", "c10"];
  man.items = ids.map((id, i) => item({id, t: `0:${String(i).padStart(2, "0")}`, clip: i === 7 ? undefined : `clips/${i}.mp3`}));
  man.items[5] = {...man.items[5], rev: 2};
  man.answer_states = {c2: st("saved"), c3: st("applied"), c4: st("skipped"), c5: st("left_for_human"), c6: st("saved"),
                       c7: st("saved"), c9: st("applied")};
  answers = {c2: ans("c2"), c3: ans("c3"), c4: ans("c4", {kind: "skip", text: "пропущено"}), c5: ans("c5", {kind: "human"}),
             c6: ans("c6"), c7: ans("c7"), c9: ans("c9")};
  man.card_conditions = {c6: {cannot_apply: true, place_open: true}};
  man.conflicts = [{id: "c7"}];
  editing.add("c9");
  const list = document.getElementById("list");
  const numbersShown = () => list.children.map(c => {
    const head = c.querySelector(".head");
    if (!head || head.children[0].className !== "no") throw Error("карточка " + c.dataset.id + " без номера первым в шапке");
    const want = "№" + (man.items.findIndex(x => x.id === c.dataset.id) + 1);
    if (head.children[0].textContent !== want) throw Error(c.dataset.id + ": " + head.children[0].textContent + " вместо " + want);
    return c.dataset.id;
  });
'''


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class PageNumbers(unittest.TestCase):
    def run_page(self, body):
        result = page(DOM + body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_card_has_its_number_in_every_state_and_filter(self):
        self.run_page(PAGE_STATES + r'''
          for (const removed of [false, true]) {
            man.clips_removed = removed; cardCache.clear();
            showAll = false; render(); const open = numbersShown();
            showAll = true; render(); const all = numbersShown();
            if (all.length !== man.items.length) throw Error("показаны не все карточки: " + all);
            if (open.length === 0 || open.length === all.length) throw Error("фильтр «без ответа» ничего не скрыл: " + open);
          }
        ''')

    def test_number_matches_report_and_list_before_apply(self):
        self.run_page(r'''
          man.items = ["c1", "c2", "c3"].map((id, i) => item({id, t: `0:0${i + 1}`}));
          const report = reportLines({outcomes: [{id: "c3", outcome: "applied", detail: "уточнение"}]}, man.items).join("\n");
          if (!report.includes("(карточки 3)") || !report.includes("Карточка 3 (0:03): уточнение")) throw Error(report);
          const {planRow} = eval("(() => {" + ''' + json.dumps(PLAN_SRC) + r''' + "; return {planRow}; })()");
          const row = planRow({id: "c3", group: "change", partners: ["c1"], context: {center: "x"}, near: ["c2"]});
          if (row.children[0].children[0].textContent !== "№3 (c3)") throw Error("номер в списке перед «Применить»: " + row.textContent);
          if (!row.textContent.includes("Ответы карточек 3 и 1 правят")) throw Error(row.textContent);
          if (!row.textContent.includes("до применения карточки 2")) throw Error(row.textContent);
        ''')


class OneSourceOfNumber(unittest.TestCase):
    """Номер карточки считается только в card_order (программа) и cardNo (страница)."""

    def test_page_counts_number_only_in_card_no(self):
        script = HTML.split("<script>", 1)[1]
        rows = [line.strip() for line in script.splitlines()
                if re.search(r"(indexOf|findIndex)\([^;]*\)\s*\+\s*1|\.card\s*\|\|", line)]
        self.assertEqual([r for r in rows if not r.startswith("const cardNo = ")], [])

    def test_program_counts_number_only_in_card_order(self):
        rows = []
        for path in sorted(PROJECT.glob("*.py")):
            lines = path.read_text(encoding="utf-8").splitlines() + [""]
            for n, line in enumerate(lines[:-1], 1):
                # words.py и worker.py так раздают id мест «rN» (следующая строка — присвоение id), это не номер карточки
                if re.search(r"enumerate\(.*items.*,\s*1\)", line) and '["id"] = f"r' not in lines[n]:
                    rows.append(f"{path.name}:{n}")
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(rows[0].startswith("review_answers.py:"), rows)
        src = (PROJECT / "review_answers.py").read_text(encoding="utf-8")
        self.assertIn('return {it.get("id"): n for n, it in enumerate((man or {}).get("items") or [], 1)}', src)


# Вызовы программы, ответ которых говорит агенту о карточках: такой ответ уходит агенту только через with_card_order.
CARD_CALLS = {"build_review_pack", "apply_answers", "add_answers", "review_items", "reopen_review", "edit_span",
              "apply_review_files"}


def _calls(node):
    return {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
            for n in ast.walk(node) if isinstance(n, ast.Call)}


class AgentAnswersNumbered(unittest.TestCase):
    def test_mcp_tools_about_cards_go_through_with_card_order(self):
        tree = ast.parse((PROJECT / "server.py").read_text(encoding="utf-8"))
        tools, missed = [], []
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = _calls(fn)
            if fn.name == "review_pack_info" or calls & CARD_CALLS:
                tools.append(fn.name)
                if not calls & {"with_card_order", "numbered"}:
                    missed.append(fn.name)
        self.assertGreaterEqual(len(tools), 8, tools)
        self.assertEqual(missed, [])

    def test_rt_commands_about_cards_go_through_with_card_order(self):
        """T366-3: каждый вызов о карточках в rt.py — сразу внутри with_card_order, в out(...) или в переменную."""
        tree = ast.parse((PROJECT / "rt.py").read_text(encoding="utf-8"))
        parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        bare, found = [], 0
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and _calls(n) & CARD_CALLS
                     and (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)) in CARD_CALLS):
            found += 1
            up = parent.get(call)
            if not (isinstance(up, ast.Call) and "with_card_order" == getattr(up.func, "attr", getattr(up.func, "id", None))):
                bare.append(call.lineno)
        self.assertGreaterEqual(found, 5)
        self.assertEqual(bare, [])

    def test_instructions_tell_agent_to_name_cards_by_number(self):
        src = (PROJECT / "server.py").read_text(encoding="utf-8")
        instructions = src.split("INSTRUCTIONS", 1)[1].split('"""', 2)[1]
        self.assertIn("Человеку называйте карточку только номером №N", instructions)


class NumberedReport(six.Case):
    """Настоящий отчёт «Применить» после numbered: каждая названная карточка несёт свой номер."""

    def test_apply_report_names_every_card_by_number(self):
        qs = list(reversed(six.questions()))            # r4 — №1, r1 — №4: номер не совпадает с цифрой id
        qs[0] = {"id": "r4", "question": "Проверьте", "options": [AS_IS, {"label": "Заменить", "decision": {"text": "тот"}}]}
        with files(qs=qs) as (jp, md, version):
            man = review_pack.manifest(jp)
            nums = review_pack.card_order(man)
            self.assertEqual(nums, {"r4": 1, "r3": 2, "r2": 3, "r1": 4})
            self.press(jp, version, "Заменить", "r4")
            self.press(jp, version, "Оставить как есть", "r2")
            rep = review_pack.numbered(core_apply.apply_answers(jp, md), man)
            dicts, texts = [], []

            def walk(x):
                if isinstance(x, dict):
                    if x.get("id") in nums:
                        dicts.append(x)
                    for v in x.values():
                        walk(v)
                elif isinstance(x, list):
                    for v in x:
                        walk(v)
                elif isinstance(x, str) and " " in x:
                    texts.append(x)
            walk(rep)
            self.assertTrue(dicts)
            for d in dicts:
                self.assertEqual(next(iter(d)), "card_no", d)
                self.assertEqual(d["card_no"], nums[d["id"]], d)
            for text in texts:                            # id, названный в тексте, — в сводке с номером
                for rid in re.findall(r"(?<![\w./])(r\d+)\b", text):
                    if rid in nums:
                        self.assertEqual(rep["card_numbers"].get(rid), nums[rid], text)
            self.assertEqual(rep["card_numbers"]["r4"], 1)

    def test_numbered_keeps_strings_and_lists_named_ids(self):
        """T366-1: строки не переписываются — путь клипа, слова стенограммы и тексты байт в байт; номер — card_no
        у карточки и card_numbers для id, названных в тексте (часть имени файла — не id)."""
        man = {"items": [{"id": "r9"}, {"id": "r2"}, {"id": "r1"}]}
        src = {"changed": ["r2"], "text": "карточкой r2 и r9; r77 чужая",
               "rows": [{"id": "r9", "card": "added", "clip": "clips/r1.r2.mp3", "words": "сказал r2 вслух"}]}
        raw = json.dumps(src, ensure_ascii=False)
        out = review_pack.numbered(src, man)
        self.assertEqual(json.dumps(src, ensure_ascii=False), raw, "numbered изменил исходный ответ")
        self.assertEqual(out["changed"], ["r2"])
        self.assertEqual(out["text"], "карточкой r2 и r9; r77 чужая")
        self.assertEqual(out["rows"], [{"card_no": 1, "id": "r9", "card": "added", "clip": "clips/r1.r2.mp3",
                                        "words": "сказал r2 вслух"}])
        self.assertEqual(out["card_numbers"], {"r9": 1, "r2": 2})
        self.assertEqual(review_pack.numbered("путь clips/r1.r2.mp3", man), "путь clips/r1.r2.mp3")


if __name__ == "__main__":
    unittest.main()
