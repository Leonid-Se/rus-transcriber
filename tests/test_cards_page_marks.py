"""Различимость страниц карточек (08.12.2026, ops research/2026-12-08-pages-distinct, вариант «В», PD‑1…PD‑5).

Заголовок вкладки «ч.N · запись · K без ответа», строка под заголовком без версии пакета, цвет страницы из ключа пакета
(хэш папки пакета, без путей; старый пакет без ключа — по имени записи), метка установки — имя нестандартной папки
данных. Страница — в Node.js с заглушкой документа; данные синтетические.
"""
import atexit
import colorsys
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-pagemarks-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
PROJECT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import paths  # noqa: E402
import review_pack  # noqa: E402

HTML = (PROJECT / "cards.html").read_text(encoding="utf-8")
# header() и функции различимости страниц — до reloadManifest
MARKS_SRC = "function header() {" + HTML.split("  function header() {", 1)[1].split("  async function reloadManifest(", 1)[0]


def run_page(body):
    stubs = r'''
      const els = {};
      const el = () => ({textContent: "", title: "", hidden: false, href: ""});
      const $ = (id) => els[id] || (els[id] = el());
      const vars = {};
      global.document = {title: "", documentElement: {style: {setProperty: (k, v) => { vars[k] = v; }}}};
      let LOCAL = true, man = null;
    '''
    wrapped = "(() => {\n" + body + "\n})();\n"
    return subprocess.run([shutil.which("node")], input=stubs + MARKS_SRC + wrapped,
                          capture_output=True, text=True, encoding="utf-8")


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class PageMarks(unittest.TestCase):
    def check(self, body):
        result = run_page(body)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tab_title(self):
        """PD‑2: порция первой, затем запись и сколько без ответа; без порции — запись первой."""
        self.check(r'''
          man = {audio: "встреча-5.m4a", version: "v1", items: [{id: "r1"}, {id: "r2"}, {id: "r3"}], portion: {number: 2}};
          markPage(2);
          if (document.title !== "ч.2 · встреча-5 · 2 без ответа") throw Error(document.title);
          man.portion = undefined; markPage(0);
          if (document.title !== "встреча-5 · 0 без ответа") throw Error(document.title);
          if (!$("pin-text").textContent.startsWith("встреча-5")) throw Error($("pin-text").textContent);
          // T367-2: метка папки данных — во вкладке; в полосе метка и счётчик отдельно от обрезаемого названия
          man.audio = "очень-длинное-название-записи-".repeat(5) + ".wav"; man.install_label = "data-pr2"; markPage(4);
          if (!document.title.endsWith(" · data-pr2 · 4 без ответа")) throw Error(document.title);
          if ($("pin-rest").textContent !== " · data-pr2 · 4 без ответа") throw Error($("pin-rest").textContent);
          if ($("pin-text").textContent.includes("data-pr2") || $("pin-text").textContent.includes("без ответа")) throw Error($("pin-text").textContent);
        ''')

    def test_duration_rounds_total_minutes(self):
        """T367-3: округляется общее число минут — 1:59:40 это «2 ч 00 мин», не «1 ч 60 мин»."""
        self.check(r'''
          const want = {"01:59:40": "2 ч 00 мин", "01:59:20": "1 ч 59 мин", "00:59:30": "1 ч 00 мин", "00:00:10": "1 мин", "00:52:10": "52 мин"};
          for (const [d, t] of Object.entries(want)) if (durationText(d) !== t) throw Error(d + ": " + durationText(d));
        ''')

    def test_render_updates_tab_counter(self):
        """Счётчик «без ответа» во вкладке обновляет render(), а не только загрузка страницы."""
        render = HTML.split("  function render() {\n", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn("markPage(man.items.length - done)", render)

    def test_sub_line_and_version_in_tooltip(self):
        """Строка под заголовком: дата · длительность · порция · мест · метка установки; версия — только в подсказке."""
        self.check(r'''
          man = {audio: "a.wav", version: "20261208-abc", pack_rev: 2, items: [{id: "r1"}, {id: "r2"}],
                 portion: {number: 3}, recorded_at: "2026-12-05", duration: "01:04:40", install_label: "data-pr2"};
          header();
          const t = $("sub").textContent;
          if (t !== "05.12.2026 · 1 ч 05 мин · ч.3 · 2 места · data-pr2") throw Error(t);
          if (!$("sub").title.includes("20261208-abc") || !$("sub").title.includes("обновлялись: 2")) throw Error($("sub").title);
          man = {audio: "a.wav", version: "v", items: [{id: "r1"}]};
          header();
          if ($("sub").textContent !== "1 место") throw Error("нет даты и длительности — не показывать: " + $("sub").textContent);
        ''')

    def test_color_from_key_and_old_manifest_by_name(self):
        """PD‑5: цвет из page_key; у старого пакета без ключа — по имени записи, одинаково при каждом открытии."""
        self.check(r'''
          man = {audio: "one.wav", items: [], page_key: "0123456789ab"};
          const a = pageColor(); man.page_key = "ba9876543210"; const b = pageColor();
          if (!PAGE_COLORS.includes(a) || !PAGE_COLORS.includes(b)) throw Error("цвет вне палитры");
          const keys = new Set(); for (let i = 0; i < 64; i++) { man.page_key = i.toString(16).padStart(12, "0"); keys.add(pageColor()); }
          if (keys.size < 5) throw Error("ключи почти не различаются цветом: " + keys.size);
          man.page_color = 3; if (pageColor() !== PAGE_COLORS[3]) throw Error("номер цвета от сборщика не взят");
          delete man.page_color;
          delete man.page_key; const old1 = pageColor(), old2 = pageColor();
          if (old1 !== old2 || !PAGE_COLORS.includes(old1)) throw Error("старый пакет без ключа");
          markPage(0);
          if (vars["--page"] !== old1) throw Error("цвет страницы не задан");
          if (!$("page-icon").href.startsWith("data:image/svg+xml,") || !decodeURIComponent($("page-icon").href).includes(">O</text>"))
            throw Error("значок вкладки: " + $("page-icon").href);
        ''')

    def test_palette_far_from_state_colors(self):
        """AL367-1: цвета палитры попарно далеки по тону (≥ 40°: две страницы различимы с одного взгляда), от цветов
        состояний — не ближе 15°; цвет — только метка и не трогает рамки карточек."""
        palette = json.loads(HTML.split("const PAGE_COLORS = ", 1)[1].split(";", 1)[0])
        self.assertGreaterEqual(len(set(palette)), 5)

        def hue(c):
            return colorsys.rgb_to_hls(*(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)))[0] * 360

        def apart(a, b):
            d = abs(hue(a) - hue(b))
            return min(d, 360 - d)

        for i, a in enumerate(palette):
            for b in palette[i + 1:]:
                self.assertGreaterEqual(apart(a, b), 40, f"близкие цвета {a} и {b}")
            for state in ("#2f7d3a", "#a15c00", "#c0392b", "#0d6e5b", "#2c5aa0"):
                self.assertGreaterEqual(apart(a, state), 15, f"{a} близок к цвету состояния {state}")
        self.assertNotRegex(HTML, r"\.card[^{]*\{[^}]*var\(--page")

    def test_places_agree_with_number(self):
        """AL367-2: «1 место», «3 места», «5 мест», «11 мест», «21 место», «0 мест»."""
        self.check(r'''
          const want = {0: "0 мест", 1: "1 место", 3: "3 места", 5: "5 мест", 11: "11 мест", 14: "14 мест", 21: "21 место", 22: "22 места", 112: "112 мест"};
          for (const [n, t] of Object.entries(want)) if (placesText(+n) !== t) throw Error(n + ": " + placesText(+n));
        ''')

    def test_pin_one_line_and_cards_clear_it(self):
        """PD‑3: полоса — одна строка с многоточием, не выше 32 px; переход к карточке учитывает её высоту."""
        pin = HTML.split(".pin{", 1)[1].split("}", 1)[0]
        self.assertIn("position:fixed", pin)
        self.assertLessEqual(int(pin.split("top:", 1)[1].split("px", 1)[0]) + int(pin.split("height:", 1)[1].split("px", 1)[0]), 32)
        name = HTML.split(".pin .name{", 1)[1].split("}", 1)[0]
        for rule in ("white-space:nowrap", "overflow:hidden", "text-overflow:ellipsis"):
            self.assertIn(rule, name)
        # T367-2: метка и счётчик — вне обрезаемого названия и не сжимаются
        rest = HTML.split(".pin .rest{", 1)[1].split("}", 1)[0]
        self.assertIn("flex:none", rest)
        self.assertNotIn("overflow:hidden", rest)
        self.assertIn('<span class="name" id="pin-text"></span><span class="rest" id="pin-rest"></span>', HTML)
        self.assertRegex(HTML, r"\.card\{scroll-margin-top:(3[2-9]|[4-9]\d)px\}")


class PageKey(unittest.TestCase):
    def test_key_is_hash_without_path(self):
        """Ключ цвета — хэш папки пакета: в нём нет частей пути; разные папки — разные ключи, одна папка — один."""
        pd = pathlib.Path(_TMP) / "secret-user" / "job.review"
        marks = review_pack.page_marks({}, pd)
        self.assertRegex(marks["page_key"], r"^[0-9a-f]{12}$")
        self.assertNotIn("secret-user", json.dumps(marks))
        self.assertEqual(review_pack.page_marks({}, pd)["page_key"], marks["page_key"])
        self.assertNotEqual(review_pack.page_marks({}, pd.parent / "other.review")["page_key"], marks["page_key"])

    def test_install_label_only_for_non_standard_data_dir(self):
        """PD‑1, T367-1: метка установки — имя папки данных, если это не стандартная папка по фактическому пути:
        папка с именем rus-transcriber-data в другом месте метку получает, стандартная — нет."""
        import buildinfo
        pd = pathlib.Path(_TMP) / "job.review"
        standard = pathlib.Path(_TMP) / "home" / "rus-transcriber-data"
        with mock.patch.object(buildinfo, "standard_data_directory", return_value=standard):
            with mock.patch.object(paths, "DATA_DIR", pathlib.Path(_TMP) / "data-pr2"):
                self.assertEqual(review_pack.page_marks({}, pd)["install_label"], "data-pr2")
            with mock.patch.object(paths, "DATA_DIR", pathlib.Path(_TMP) / "other" / "rus-transcriber-data"):
                self.assertEqual(review_pack.page_marks({}, pd)["install_label"], "rus-transcriber-data")
            with mock.patch.object(paths, "DATA_DIR", standard):
                self.assertNotIn("install_label", review_pack.page_marks({}, pd))

    def test_color_number_distinct_for_recent_packs_and_kept_on_rebuild(self):
        """AL367-3: шесть пакетов подряд — шесть разных цветов; пересборка того же пакета — прежний цвет (из прежнего
        manifest или по ключу); седьмой — цвет самого давнего из последних шести; число цветов — как на странице."""
        palette = json.loads(HTML.split("const PAGE_COLORS = ", 1)[1].split(";", 1)[0])
        self.assertEqual(review_pack.PAGE_COLORS, len(palette))
        data_dir = pathlib.Path(tempfile.mkdtemp(prefix="colors-", dir=_TMP))
        with mock.patch.object(paths, "DATA_DIR", data_dir):
            got = [review_pack.page_color({}, f"key{i}") for i in range(6)]
            self.assertEqual(sorted(got), list(range(6)))
            self.assertEqual(review_pack.page_color({}, "key3"), got[3], "пересборка без прежнего manifest")
            self.assertEqual(review_pack.page_color({"page_color": 2}, "key5"), 2, "прежний manifest решает")
            self.assertEqual(review_pack.page_color({}, "key6"), got[0])
            (data_dir / review_pack.PAGE_COLORS_FILE).write_text("не json", encoding="utf-8")
            self.assertEqual(review_pack.page_color({}, "key7"), 0, "испорченный список — как пустой")
            # O367-1: битый UTF-8 и сбой записи сборку не роняют
            (data_dir / review_pack.PAGE_COLORS_FILE).write_bytes(bytes([0xFF, 0xFE, 0x5B, 0x80]))
            self.assertEqual(review_pack.page_color({}, "key8"), 0, "битый UTF-8 — как пустой список")
            with mock.patch.object(review_pack, "_write", side_effect=PermissionError("занято")):
                self.assertIsNone(review_pack.page_color({}, "key9"), "сбой записи — без номера, цвет по ключу")

    def test_date_and_duration_only_when_known(self):
        pd = pathlib.Path(_TMP) / "job.review"
        marks = review_pack.page_marks({"recorded_at": "2026-12-05T10:00:00+03:00", "duration": "00:52:10"}, pd)
        self.assertEqual((marks["recorded_at"], marks["duration"]), ("2026-12-05", "00:52:10"))
        marks = review_pack.page_marks({"recorded_at": "не знаю", "duration": None}, pd)
        self.assertNotIn("recorded_at", marks)
        self.assertNotIn("duration", marks)


if __name__ == "__main__":
    unittest.main()
