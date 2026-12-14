"""PR D2: пользовательский маршрут resolver на локальном экране.

Синтетика на настоящей sqlite-базе в отдельной временной папке: экранный список
конспектов, POST-подготовка звука по селекторам явной ревизии свёртки,
GET клипа по непрозрачному токену из каталога одного запроса (с уборкой),
отказы при неполном evidence и без отпечатка аудио, переназначенный root,
подделки пути/токена из браузера, параллельные запросы и настоящий
ffmpeg-клип по HTTP.
"""
import gc
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlsplit

if "paths" not in sys.modules and "RUS_TRANSCRIBER_DATA" not in os.environ:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-conspect-audio-ui-data-")

import paths  # noqa: E402
import recordings  # noqa: E402
import review_pack  # noqa: E402
import storage  # noqa: E402
import workflow_page  # noqa: E402

import core  # noqa: E402,F401  (ecранные вызовы core идут через тот же store-путь)


def uid():
    return str(uuid.uuid4())


def word(word_id, text, start, end):
    return {"word_id": word_id, "w": text, "s": start, "e": end}


def default_words():
    return [word("w1", "один", 0.10, 0.40), word("w2", "два", 0.50, 0.80),
            word("w3", "три", 0.90, 1.20), word("w4", "четыре", 1.30, 1.60),
            word("w5", "пять", 1.70, 2.00)]


class ConspectAudioUICase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="conspect-audio-ui-"))

        def remove():
            shutil.rmtree(self.base, ignore_errors=True)
            if self.base.exists():
                gc.collect()
                shutil.rmtree(self.base, ignore_errors=True)
        self.addCleanup(remove)
        self.store = storage.initialize(self.base / "state.sqlite3", initial_display_name="Тест")
        self.addCleanup(self.store.close)
        self.db_patch = mock.patch.object(paths, "STATE_DB", self.base / "state.sqlite3")
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.ctx = recordings.operation_context(self.store, "human")
        self.audio_dir = self.base / "audio-place"
        self.audio_dir.mkdir()
        self.source = self.audio_dir / "synthetic.wav"
        self.source.write_bytes(b"synthetic audio D2")
        self.rid = None
        self.doc_root_id = None
        self.calls = []
        self.calls_lock = threading.Lock()
        self.backend_patch = mock.patch.object(review_pack, "cut_clip", self._fake_cut)
        self.backend_patch.start()
        self.addCleanup(self.backend_patch.stop)
        self.srv, self.url, _ = workflow_page.make_server(0)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.prefix = urlsplit(self.url).path
        self.host = f"127.0.0.1:{self.srv.server_port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def _fake_cut(self, src, start, stop, out):
        with self.calls_lock:
            self.calls.append((str(src), start, stop, str(out)))
        Path(out).write_bytes(f"clip:{start:.2f}-{stop:.2f}".encode())
        return start

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, timeout=30)
        try:
            fields = {"Host": self.host}
            fields.update(headers or {})
            payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            if payload is not None:
                fields.setdefault("Content-Type", "application/json")
                fields.setdefault("Origin", f"http://{self.host}")
            conn.request(method, self.prefix + path, body=payload, headers=fields)
            response = conn.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            conn.close()

    def get_json(self, path):
        status, _ctype, raw = self.request("GET", path)
        return status, json.loads(raw.decode("utf-8"))

    def post_json(self, path, body):
        status, _ctype, raw = self.request("POST", path, body)
        return status, json.loads(raw.decode("utf-8"))

    def create_recording(self, words=None, *, audio_sha="auto"):
        words = default_words() if words is None else words
        layout = recordings.document_layout(self.source)
        layout["root"].mkdir()
        self.doc_root_id, doc_paths = recordings.prepare_new_layout(
            self.store, layout["root"], layout["paths"])
        payload = {"file": self.source.name, "duration": 3.0, "speakers": ["Спикер 1"],
                   "segments": [{"segment_id": "seg1", "speaker": "Спикер 1", "start": 0.0, "end": 3.0,
                                 "text": " ".join(item.get("w", "") for item in words), "words": words}]}
        if audio_sha == "auto":
            payload["audio_sha256"] = hashlib.sha256(self.source.read_bytes()).hexdigest()
        elif audio_sha is not None:
            payload["audio_sha256"] = audio_sha
        self.rid = uid()
        self.store.create_recording_with_document(
            self.rid, recordings.normalize_location(self.source), payload, {"review": []},
            uid(), self.ctx, root_id=self.doc_root_id, generated_at="2026-12-15T00:00:00Z",
            document_paths=doc_paths, audio_path=self.source)
        recordings.materialize_recording(self.store, self.rid)
        return self.rid

    def conspect_payload(self, **changes):
        payload = {"version": 2, "template": "Раздел.", "name": "synthetic",
                   "recording_id": self.rid, "source_revision": 1,
                   "evidence": [{"text": "Первый раздел.", "evidence": ["w1", "w2", "w3"],
                                 "also": [["w4", "w5"]]},
                                {"text": "Второй раздел.", "evidence": ["w4", "w5"]}],
                   "quotes": {"1": {"parts": [{"t1": 0.1, "t2": 0.8, "word_ids": ["w1", "w2"]},
                                               {"t1": 1.3, "t2": 2.0, "word_ids": ["w4", "w5"]}],
                                     "author": "один два … четыре пять", "speaker": "Спикер 1",
                                     "base": "один два четыре пять", "last": "один два четыре пять"}}}
        payload.update(changes)
        return payload

    def save_conspect(self, payload, conspect_id=None, source_revision=1, name="synthetic",
                      expected_revision=None):
        conspect_id = conspect_id or uid()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.store.save_conspect(
            self.rid, conspect_id, name, source_revision, expected_revision, payload, data, b"# synthetic\n",
            f"{name}.conspect.json", f"{name}.conspect.md", self.doc_root_id, uid(), self.ctx)
        return conspect_id

    def commit_rev2(self, words):
        current = self.store.get_current(self.rid)
        transcript = current["transcript"]["payload"]
        transcript["segments"][0]["words"] = words
        transcript["segments"][0]["text"] = " ".join(item.get("w", "") for item in words)
        self.store.commit_change_with_document(
            self.rid, {"source_revision": 1, "review_revision": 1}, uid(), self.ctx,
            transcript=transcript, review={"review": []}, root_id=self.doc_root_id,
            generated_at="2026-12-15T00:01:00Z")
        recordings.materialize_recording(self.store, self.rid)

    def screen_places(self):
        status, data = self.get_json(f"api/conspects?recording_id={quote(self.rid)}")
        self.assertEqual(status, 200)
        return data["conspects"][0]

    def place(self, conspect, *, section_index=None, quote_id=None):
        for item in conspect["audio_places"]:
            if section_index is not None and item["section_index"] == section_index:
                return item
            if quote_id is not None and item["quote_id"] == quote_id:
                return item
        self.fail(f"места нет: section_index={section_index} quote_id={quote_id}")

    def prepare(self, place):
        body = {"conspect_id": place["conspect_id"], "conspect_revision": place["conspect_revision"]}
        if place["kind"] == "quote":
            body["quote_id"] = place["quote_id"]
        else:
            body["section_index"] = place["section_index"]
        return self.post_json("api/conspect-audio/prepare", body)

    def clip(self, token, part):
        return self.request("GET", f"api/conspect-audio/clip?token={quote(token)}&part={part}")


class ConspectAudioHTTPTests(ConspectAudioUICase):
    def test_screen_places_bound_to_conspect_revision_not_screen_paragraphs(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        self.commit_rev2([word("w1", "ИЗМЕНЕНО", 9.0, 9.5), word("w3", "три", 8.0, 8.4),
                          word("w4", "четыре", 1.30, 1.60), word("w5", "пять", 1.70, 2.00)])
        status, _ctype, raw = self.request("GET", f"api/conspects?recording_id={quote(self.rid)}")
        self.assertEqual(status, 200)
        conspect = json.loads(raw.decode("utf-8"))["conspects"][0]
        first = self.place(conspect, section_index=0)
        self.assertEqual(first["conspect_id"], conspect_id)
        self.assertEqual((first["conspect_revision"], first["source_revision"]), (1, 1))
        self.assertEqual(first["completeness"], "complete")
        self.assertEqual([(part["kind"], part["text"]) for part in first["parts"]],
                         [("evidence", "один два три"), ("also", "четыре пять")])
        self.assertEqual([place["section_index"] for place in conspect["audio_places"]
                          if place["kind"] == "section"], [0, 1])
        self.assertNotIn('"audio_path"', raw.decode("utf-8"))
        self.assertNotIn(str(self.source), raw.decode("utf-8"))

    def test_revision_changed_between_show_and_click_uses_shown_revision(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"]}]))
        shown = self.place(self.screen_places(), section_index=0)
        self.assertEqual(shown["conspect_revision"], 1)
        self.commit_rev2([word("w1", "ИЗМЕНЕНО", 9.0, 9.5), word("w3", "три", 8.0, 8.4)])
        self.save_conspect(self.conspect_payload(
            source_revision=2, evidence=[{"text": "x", "evidence": ["w1", "w3"]}]),
            conspect_id=conspect_id, source_revision=2, expected_revision=1)
        status, prepared = self.post_json("api/conspect-audio/prepare", {
            "conspect_id": conspect_id, "conspect_revision": 1, "section_index": 0})
        self.assertEqual(status, 200)
        self.assertEqual(prepared["source_revision"], 1)
        self.assertEqual(prepared["parts"][0]["text"], "один два")
        self.assertEqual((prepared["parts"][0]["clip_t1"], prepared["parts"][0]["clip_t2"]), (0.10, 0.80))
        status, current = self.post_json("api/conspect-audio/prepare", {
            "conspect_id": conspect_id, "conspect_revision": 2, "section_index": 0})
        self.assertEqual(status, 200)
        self.assertEqual(current["source_revision"], 2)
        self.assertEqual(current["parts"][0]["text"], "ИЗМЕНЕНО три")
        status, error = self.post_json("api/conspect-audio/prepare", {
            "conspect_id": conspect_id, "conspect_revision": 99, "section_index": 0})
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "conspect_not_found")
        self.assertEqual(self.calls, [])

    def test_incomplete_evidence_place_is_not_complete_and_prepare_refused(self):
        self.create_recording()
        self.save_conspect(self.conspect_payload(evidence=[
            {"text": "хороший", "evidence": ["w1", "w2"]},
            {"text": "плохой", "evidence": ["w4", "nope-word"]}]))
        conspect = self.screen_places()
        bad = self.place(conspect, section_index=1)
        self.assertNotEqual(bad["completeness"], "complete")
        self.assertEqual(bad["error"]["code"], "word_not_found")
        self.assertEqual(self.place(conspect, section_index=0)["completeness"], "complete")
        status, error = self.prepare(bad)
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "word_not_found")
        self.assertEqual(error["missing_word_ids"], ["nope-word"])
        status, prepared = self.prepare(self.place(conspect, section_index=0))
        self.assertEqual(status, 200)
        self.assertIn("token", prepared)

    def test_missing_fingerprint_is_strict_refusal_without_cutting(self):
        self.create_recording(audio_sha=None)
        self.save_conspect(self.conspect_payload())
        place = self.place(self.screen_places(), section_index=0)
        self.assertNotEqual(place["completeness"], "complete")
        self.assertEqual(place["error"]["code"], "audio_fingerprint_missing")
        status, error = self.prepare(place)
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "audio_fingerprint_missing")
        self.assertEqual(self.calls, [])

    def test_reassigned_root_same_fingerprint_succeeds_over_http(self):
        self.create_recording()
        self.save_conspect(self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"]}]))
        place_id = self.store.db.execute(
            "SELECT audio_root_id FROM recordings WHERE recording_id=?", (self.rid,)).fetchone()[0]
        moved = self.base / "moved-place"
        moved.mkdir()
        moved_audio = moved / self.source.name
        moved_audio.write_bytes(self.source.read_bytes())
        self.source.write_bytes(b"old place now holds different audio")
        self.store.db.execute("UPDATE audio_places SET path=?, path_spelling=? WHERE place_id=?",
                              (os.path.normcase(str(moved)), str(moved), place_id))
        self.store.db.commit()
        status, prepared = self.prepare(self.place(self.screen_places(), section_index=0))
        self.assertEqual(status, 200)
        status, _ctype, data = self.clip(prepared["token"], 0)
        self.assertEqual(status, 200)
        self.assertEqual(data, b"clip:0.10-0.80")
        self.assertEqual(self.calls[0][0], str(moved_audio))

    def test_browser_cannot_forge_path_token_or_part(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"]}]))
        status, prepared = self.prepare(self.place(self.screen_places(), section_index=0))
        self.assertEqual(status, 200)
        forging = ({"conspect_id": conspect_id, "conspect_revision": 1, "section_index": 0,
                    "path": str(self.source)},
                   {"conspect_id": conspect_id, "conspect_revision": 1, "section_index": 0,
                    "audio_path": str(self.source)},
                   {"conspect_id": conspect_id, "conspect_revision": 1, "section_index": 0,
                    "token": "forged"})
        for body in forging:
            with self.subTest(body=sorted(body)):
                status, error = self.post_json("api/conspect-audio/prepare", body)
                self.assertEqual(status, 400)
        status, error = self.post_json("api/conspect-audio/prepare", {
            "conspect_id": conspect_id, "conspect_revision": 1, "quote_id": "absent"})
        self.assertEqual((status, error["code"]), (400, "quote_not_found"))
        self.assertEqual(self.get_json("api/conspect-audio/clip?token=forged&part=0")[0], 404)
        self.assertEqual(self.get_json(
            f"api/conspect-audio/clip?path={quote(str(self.source))}&part=0")[0], 404)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.clip(prepared["token"], "../secret")[0], 400)
        self.assertEqual(self.clip(prepared["token"], 99)[0], 404)

    def test_parallel_clip_requests_do_not_cross_and_clean_up(self):
        self.create_recording()
        self.save_conspect(self.conspect_payload())
        conspect = self.screen_places()
        _status, first = self.prepare(self.place(conspect, section_index=0))
        _status, second = self.prepare(self.place(conspect, section_index=1))
        before = set(Path(tempfile.gettempdir()).glob("conspect-audio-request-*"))
        jobs = [(first["token"], 0, b"clip:0.10-1.20"), (first["token"], 1, b"clip:1.30-2.00"),
                (second["token"], 0, b"clip:1.30-2.00")]

        def fetch(job):
            token, part, _expected = job
            return self.clip(token, part)

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(fetch, jobs))
        for (status, _ctype, data), (_token, _part, expected) in zip(results, jobs):
            self.assertEqual(status, 200)
            self.assertEqual(data, expected)
        self.assertEqual(len({Path(call[3]).parent for call in self.calls}), 3)
        after = set(Path(tempfile.gettempdir()).glob("conspect-audio-request-*"))
        self.assertEqual(after - before, set())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "нужны ffmpeg и ffprobe")
    def test_real_ffmpeg_clip_over_http_shows_rounded_times_and_cleans_up(self):
        subprocess.run([shutil.which("ffmpeg"), "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=3", "-ar", "44100", str(self.source)],
                       check=True)
        words = [word("w1", "один", 0.126, 0.404), word("w2", "два", 0.504, 0.876),
                 word("w3", "три", 1.90, 2.20)]
        self.create_recording(words)
        self.save_conspect(self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"], "also": [["w3"]]}]))
        self.backend_patch.stop()
        self.addCleanup(self.backend_patch.start)
        place = self.place(self.screen_places(), section_index=0)
        self.assertEqual(place["completeness"], "complete")
        self.assertEqual((place["parts"][0]["clip_t1"], place["parts"][0]["clip_t2"]), (0.13, 0.88))
        status, prepared = self.prepare(place)
        self.assertEqual(status, 200)
        before = set(Path(tempfile.gettempdir()).glob("conspect-audio-request-*"))
        for part, expected_duration in ((0, 0.75), (1, 0.30)):
            status, ctype, data = self.clip(prepared["token"], part)
            self.assertEqual(status, 200)
            self.assertEqual(ctype, "audio/mpeg")
            clip = self.base / f"http-clip-{part}.mp3"
            clip.write_bytes(data)
            probe = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries",
                                    "format=duration", "-of", "csv=p=0", str(clip)],
                                   check=True, capture_output=True, text=True)
            self.assertAlmostEqual(float(probe.stdout.strip()), expected_duration, delta=0.25)
        after = set(Path(tempfile.gettempdir()).glob("conspect-audio-request-*"))
        self.assertEqual(after - before, set())


class ConspectAudioScreenJsTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
    def test_place_button_only_when_complete_and_plays_by_token(self):
        html = (Path(workflow_page.__file__).parent / "workflow.html").read_text(encoding="utf-8")
        esc = [line for line in html.splitlines() if line.startswith("const esc = ")][0]
        code = html[html.index("function fmtClipTime"):html.index("async function loadConspects()")]
        program = esc + chr(10) + code + """
        class El {
          constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
            this.className = ""; this.innerHTML = ""; this.onclick = null; this.disabled = false;
            this.src = ""; this.controls = false; }
          appendChild(child) { this.children.push(child); return child; }
          append(...children) { children.forEach(child => this.children.push(child)); }
        }
        const document = {createElement: tag => new El(tag)};
        let posted = null;
        const post = async (path, body) => { posted = {path, body}; return {token: "tok en/+",
          parts: [{index: 0, kind: "evidence", text: "один два", clip_t1: 0.13, clip_t2: 0.88},
                  {index: 1, kind: "also", text: "три", clip_t1: 1.9, clip_t2: 2.2}]}; };
        const all = (el, out) => { out.push(el); (el.children || []).forEach(c => all(c, out)); return out; };
        (async () => {
          const root = new El("div");
          const conspect = {audio_places: [
            {kind: "section", section_index: 0, title: "Первый", source_revision: 1,
             conspect_revision: 2, conspect_id: "c1", completeness: "complete",
             parts: [{kind: "evidence", text: "один два", t1: 0.126, t2: 0.876, clip_t1: 0.13, clip_t2: 0.88},
                     {kind: "also", text: "три", t1: 1.9, t2: 2.2, clip_t1: 1.9, clip_t2: 2.2}],
             warnings: [{code: "noncontiguous_words", intervening_words: [{w: "между"}]}]},
            {kind: "section", section_index: 1, title: "Второй", source_revision: 1,
             conspect_revision: 2, conspect_id: "c1", completeness: "incomplete",
             error: {message: "слов нет"}, parts: [], warnings: []}]};
          renderConspectAudio(root, conspect);
          const elements = all(root, []);
          const buttons = elements.filter(el => el.tag === "button");
          const before = {text: elements.map(el => el.textContent).join("\\n"),
                          buttons: buttons.length};
          if (buttons.length === 1) await buttons[0].onclick();
          const after = all(root, []);
          console.log(JSON.stringify({before, posted,
            audios: after.filter(el => el.tag === "audio").map(el => el.src),
            textAfter: after.map(el => el.textContent).join("\\n")}));
        })();
        """
        result = subprocess.run([shutil.which("node")], input=program, capture_output=True,
                                text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["before"]["buttons"], 1)   # кнопка только у complete-места
        self.assertIn("один два", out["before"]["text"])
        self.assertIn("0.13–0.88", out["before"]["text"])
        self.assertIn("См. также", out["before"]["text"])
        self.assertIn("Прослушивание недоступно: слов нет", out["before"]["text"])
        self.assertEqual(out["posted"], {"path": "api/conspect-audio/prepare",
                                         "body": {"conspect_id": "c1", "conspect_revision": 2,
                                                  "section_index": 0}})
        self.assertEqual(out["audios"], [
            "api/conspect-audio/clip?token=tok%20en%2F%2B&part=0",
            "api/conspect-audio/clip?token=tok%20en%2F%2B&part=1"])


if __name__ == "__main__":
    unittest.main()
