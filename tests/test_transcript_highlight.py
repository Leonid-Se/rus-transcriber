"""Прототип бегущей подсветки стенограммы: локальный api/transcript, страницы и привязки (синтетика)."""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_record as DB  # noqa: E402
import paths  # noqa: E402
import recordings  # noqa: E402
import review_page as R  # noqa: E402
import transcript as T  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _sample_data():
    return {
        "duration": "00:00:05", "speakers": ["Анна", "Борис"],
        "speaker_names": {"S1": "Анна", "S2": "Борис"},
        "names_source": "voices", "names_confirmed": False,
        "speaker_naming": {"S1": {"name": "Анна", "source": "voice", "confirmed": False},
                           "S2": {"name": "Борис", "source": "human", "confirmed": True}},
        "segments": [{
            "speaker": "Анна", "label": "S1", "start": 0.0, "end": 1.0, "text": "привет мир",
            "words": [{"word_id": "w1", "w": "привет", "s": 0.0, "e": 0.5},
                      {"word_id": "w2", "w": "мир", "s": 0.5, "e": 1.0}],
            "inserts": [{"t": 0.75, "label": "S2", "speaker": "Борис", "text": "ага"}],
        }],
        "quality": {"interaction": {"overlaps": {"s": [0.4], "e": [0.9]}}},
        "review": [
            {"id": "r1", "t1": 0.0, "t2": 0.5, "speaker": "Анна", "word_ids": ["w1"],
             "reasons": [], "status": "open"},
            {"id": "r2", "t1": 0.5, "t2": 0.7, "speaker": "Анна", "word_ids": ["w2"],
             "reasons": ["missed"], "gap": [0.5, 0.7], "status": "open"},
            {"id": "r3", "t1": 0.2, "t2": 0.4, "speaker": "Анна", "word_ids": ["w2"],
             "reasons": ["overlap"], "status": "open",
             "overlap_zone": {"start": 0.3, "end": 0.45, "zones": [[0.3, 0.45]],
                              "tracks": [{"label": "S1", "start": 0.3, "end": 0.45},
                                         {"label": "S2", "start": 0.31, "end": 0.44}]}},
        ],
        "edits": [],
    }


class TranscriptPayloadTests(unittest.TestCase):
    def _payload(self, data):
        return R.transcript_view_payload(data)

    def test_projection_and_bindings(self):
        data = _sample_data()
        data["source_revision"] = 3
        data["undo"] = {"review_pack": {"manifest": {"version": "v1", "source_revision": 3, "items": [
            {"id": "r1", "rev": 1, "t1": 0.0, "t2": 0.5, "word_ids": ["w1"], "reasons": []},
            {"id": "r2", "rev": 1, "t1": 0.5, "t2": 0.7, "word_ids": ["w2"], "reasons": ["missed"]},
            {"id": "r3", "rev": 2, "t1": 0.2, "t2": 0.4, "word_ids": ["w2"], "reasons": ["overlap"]},
        ]}}}
        payload = self._payload(data)
        self.assertEqual(set(payload), {"pack_version", "pack_rev", "transcript_mark",
                                        "segments", "overlaps", "bindings"})
        seg = payload["segments"][0]
        self.assertEqual((seg["label"], seg["name"], seg["name_status"]), ("S1", "Анна", "auto"))
        self.assertEqual(seg["inserts"][0]["name_status"], "confirmed")
        self.assertEqual(set(seg["words"][0]), {"word_id", "w", "s", "e"})
        self.assertEqual(payload["overlaps"], {"available": True, "zones": [{"s": 0.4, "e": 0.9}]})
        bind = payload["bindings"]
        self.assertEqual(bind["r1"], {"rev": 1, "kind": "words", "word_ids": ["w1"]})
        self.assertEqual(bind["r2"], {"rev": 1, "kind": "gap", "interval": [0.5, 0.7]})
        self.assertEqual(bind["r3"]["kind"], "words")
        self.assertEqual(len(bind["r3"]["tracks"]), 2)

    def test_stale_revision_and_missing_ids_give_anchor_without_words(self):
        data = _sample_data()
        manifest = {"version": "v1", "source_revision": 2, "items": [
            {"id": "r1", "rev": 1, "t1": 1.25, "word_ids": ["w1"], "reasons": []}]}
        data["source_revision"] = 3
        data["undo"] = {"review_pack": {"manifest": manifest}}
        self.assertEqual(self._payload(data)["bindings"]["r1"],
                         {"rev": 1, "kind": "anchor", "t": 1.25})

        data = _sample_data()
        manifest = {"version": "v1", "source_revision": 3, "items": [
            {"id": "r1", "rev": 1, "t1": 1.25, "word_ids": ["gone"], "reasons": []}]}
        data["source_revision"] = 3
        data["undo"] = {"review_pack": {"manifest": manifest}}
        self.assertEqual(self._payload(data)["bindings"]["r1"],
                         {"rev": 1, "kind": "anchor", "t": 1.25})

    def test_gap_ignores_old_word_ids_and_missing_time_is_none(self):
        data = _sample_data()
        manifest = {"version": "v1", "source_revision": 3, "items": [
            {"id": "r2", "rev": 1, "t1": 0.5, "t2": 0.7, "word_ids": ["w2"], "reasons": ["missed"]},
            {"id": "r4", "rev": 1, "word_ids": ["w1"], "reasons": []}]}
        data["source_revision"] = 3
        data["undo"] = {"review_pack": {"manifest": manifest}}
        bind = self._payload(data)["bindings"]
        self.assertEqual(bind["r2"], {"rev": 1, "kind": "gap", "interval": [0.5, 0.7]})
        self.assertEqual(bind["r4"], {"rev": 1, "kind": "none"})

    def test_overlap_layer_missing_or_damaged(self):
        data = _sample_data()
        data["quality"] = {}
        self.assertEqual(self._payload(data)["overlaps"], {"available": False, "zones": []})
        data["quality"] = {"interaction": {"overlaps": {"s": [0.4], "e": []}}}
        self.assertEqual(self._payload(data)["overlaps"], {"available": False, "zones": []})

    def test_name_status_label_and_confirmed(self):
        data = _sample_data()
        data["speaker_names"] = {}
        data["names_confirmed"] = True
        data["speaker_naming"] = {}
        data["segments"][0]["speaker"] = "S1"
        seg = self._payload(data)["segments"][0]
        self.assertEqual((seg["name"], seg["name_status"]), ("S1", "label"))
        data["speaker_names"] = {"S1": "Анна"}
        data["names_confirmed"] = True
        seg = self._payload(data)["segments"][0]
        self.assertEqual((seg["name"], seg["name_status"]), ("Анна", "confirmed"))
        data["speaker_naming"] = {"S1": {"name": "Анна", "source": "voice", "confirmed": False}}
        seg = self._payload(data)["segments"][0]
        self.assertEqual((seg["name"], seg["name_status"]), ("Анна", "auto"))


class SpeakerConfirmationProvenanceTests(unittest.TestCase):
    def test_page_confirmation_marks_individual_naming_confirmed(self):
        with tempfile.TemporaryDirectory(prefix="speaker-confirm-") as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir()
            record = {
                "duration": "00:00:05", "speakers": ["Спикер 1", "Спикер 2"],
                "speaker_labels": ["Спикер 1", "Спикер 2"],
                "speaker_names": {"Спикер 1": "Анна", "Спикер 2": "Борис", "старая метка": "Спикер 1"},
                "names_source": "voices", "names_confirmed": False,
                "speaker_naming": {
                    "Спикер 1": {"name": "Анна", "source": "voice", "confirmed": False},
                    "Спикер 2": {"name": "Борис", "source": "voice", "confirmed": False},
                    "старая метка": {"name": "Спикер 1", "source": "voice", "confirmed": False}},
                "segments": [
                    {"speaker": "Анна", "label": "Спикер 1", "start": 0, "end": 1, "text": "привет",
                     "words": [{"word_id": "w1", "w": "привет", "s": 0, "e": 1}]},
                    {"speaker": "Борис", "label": "Спикер 2", "start": 1, "end": 2, "text": "да",
                     "words": [{"word_id": "w2", "w": "да", "s": 1, "e": 2}]}],
                "review": [], "edits": [],
            }
            with mock.patch.object(paths, "STATE_DB", data_dir / "state.sqlite3"):
                jp, _md, _ = DB.new_record(self, record, root, "names")
                payload = R.speaker_names_payload(jp)
                names = {"Спикер 1": "Анна", "Спикер 2": "Спикер 2"}
                result = R.apply_speaker_names(jp, {
                    "version": payload["version"], "names": names, "participant": DB.participant_of(jp)})
                self.assertFalse(result.get("unchanged"))
                data = T.load(jp)
                naming = data["speaker_naming"]
                self.assertEqual(naming["Спикер 1"], {"name": "Анна", "source": "voice", "confirmed": True})
                self.assertEqual(naming["Спикер 2"], {"name": "Спикер 2", "source": "human", "confirmed": True})
                self.assertEqual(naming["старая метка"], {"name": "Спикер 1", "source": "voice", "confirmed": False})
                self.assertEqual("Спикер 1", data["speaker_names"]["старая метка"])
                view = R.transcript_view_payload(data)
                by_label = {seg["label"]: seg for seg in view["segments"]}
                self.assertEqual(by_label["Спикер 1"]["name_status"], "confirmed")
                self.assertEqual((by_label["Спикер 2"]["name"], by_label["Спикер 2"]["name_status"]),
                                 ("Спикер 2", "label"))
                again = R.apply_speaker_names(jp, {
                    "version": payload["version"], "names": names,
                    "participant": DB.participant_of(jp)})
                self.assertTrue(again.get("unchanged"))


class TranscriptHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="transcript_http_")
        root = Path(cls.tmp.name)
        data, temp = root / "data", root / "temp"
        data.mkdir()
        temp.mkdir()
        cls.db_patch = mock.patch.object(paths, "STATE_DB", data / "state.sqlite3")
        cls.db_patch.start()
        cls.addClassCleanup(cls.db_patch.stop)
        cls.jp, cls.md, _ = DB.new_record(None, _sample_data(), root, "demo")
        data_now = T.load(cls.jp)
        ids = [w["word_id"] for seg in data_now["segments"] for w in seg["words"]]
        items = [
            {"id": "r1", "rev": 1, "t": "00:00:00", "t1": 0.0, "t2": 0.5, "word_ids": [ids[0]],
             "clip": "clips/r1.mp3", "speaker": "Анна", "text": "привет", "question": "Как правильно?",
             "reasons": [], "options": [{"label": "привет", "decision": {}}]},
            {"id": "r2", "rev": 1, "t": "00:00:00", "t1": 0.5, "t2": 0.7, "word_ids": [ids[1]],
             "clip": "clips/r2.mp3", "speaker": "Анна", "text": "мир", "question": "Пропуск?",
             "reasons": ["missed"], "options": [{"label": "да", "decision": {}}]},
            {"id": "r3", "rev": 2, "t": "00:00:00", "t1": 0.2, "t2": 0.4, "word_ids": [ids[1]],
             "clip": "clips/r3.mp3", "speaker": "Анна", "text": "мир", "question": "Наложение?",
             "reasons": ["overlap"], "options": [{"label": "да", "decision": {}}]},
        ]
        DB.set_pack(cls.jp, {"audio": "demo.wav", "clips_dir": "clips", "items": items})
        cls.pack = R.P.pack_dir(cls.jp)
        (cls.pack / "clips").mkdir(parents=True, exist_ok=True)
        for name in ("r1.mp3", "r2.mp3", "r3.mp3"):
            (cls.pack / "clips" / name).write_bytes(b"demo audio")
        cls.status = root / "status.json"
        cls.port = _free_port()
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
        code = ("import sys, review_page; "
                "sys.argv=['review_page.py', sys.argv[1], '--status', sys.argv[2], '--markdown', sys.argv[3], "
                "'--port', sys.argv[4]]; review_page.main()")
        cls.proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(cls.jp), str(cls.status),
                                     str(cls.md), str(cls.port)],
                                    cwd=str(PROJECT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if cls.status.exists():
                try:
                    url = json.loads(cls.status.read_text(encoding="utf-8")).get("url")
                    if url:
                        cls.url = urlsplit(url)
                        return
                except (OSError, ValueError):
                    pass
            if cls.proc.poll() is not None:
                break
            time.sleep(0.1)
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()
        raise RuntimeError("тестовая страница не запустилась")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def request(self, path="", headers=None, absolute=False):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.url.port, timeout=10)
        try:
            conn.request("GET", path if absolute else self.url.path + path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def test_api_transcript_requires_session_and_is_no_store(self):
        status, body, headers = self.request("api/transcript")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(self.request("/api/transcript", absolute=True)[0], 403)
        self.assertEqual(self.request("api/transcript", headers={"Host": "example.com"})[0], 403)
        self.assertEqual(self.request("transcript.html", absolute=False)[0], 200)
        self.assertEqual(self.request("/transcript.html", absolute=True)[0], 403)

    def _snapshot(self):
        store, binding = recordings.open_for_document(self.jp, readonly=True)
        try:
            return json.dumps(recordings.load_recording(store, binding["recording_id"]),
                              ensure_ascii=False, sort_keys=True)
        finally:
            store.close()

    def test_api_transcript_projection_bindings_and_read_only(self):
        before = self._snapshot()
        status, body, _ = self.request("api/transcript")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(set(payload), {"pack_version", "pack_rev", "transcript_mark",
                                        "segments", "overlaps", "bindings"})
        self.assertEqual(payload["segments"][0]["name_status"], "auto")
        self.assertEqual(payload["overlaps"], {"available": True, "zones": [{"s": 0.4, "e": 0.9}]})
        bind = payload["bindings"]
        self.assertEqual(bind["r1"]["kind"], "words")
        self.assertEqual(bind["r2"]["kind"], "gap")
        self.assertNotIn("word_ids", bind["r2"])
        self.assertEqual(bind["r3"]["kind"], "words")
        self.assertEqual(bind["r3"]["tracks"], [
            {"label": "S1", "name": "Анна", "name_status": "auto", "start": 0.3, "end": 0.45},
            {"label": "S2", "name": "Борис", "name_status": "confirmed", "start": 0.31, "end": 0.44}])
        raw = body.decode("utf-8")
        for forbidden in ("state.sqlite3", str(self.tmp.name), "quality", "undo", "choices", "answers"):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(self.request("api/transcript")[0], 200)
        self.assertEqual(self._snapshot(), before)

    def test_local_pages_get_fragment_but_cloud_cards_source_does_not(self):
        raw_cards = (PROJECT / "cards.html").read_text(encoding="utf-8")
        self.assertIn("<!-- TRANSCRIPT_UI -->", raw_cards)
        self.assertNotIn("__tsPure", raw_cards)
        local_cards = self.request("")[1].decode("utf-8")
        self.assertIn("__tsPure", local_cards)
        self.assertIn("id=\"ts-style\"", local_cards)
        viewer = self.request("transcript.html")[1].decode("utf-8")
        self.assertIn('id="ts-viewer"', viewer)
        self.assertIn("__tsPure", viewer)


class TranscriptPureJsTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_pure_helpers_in_node(self):
        html = (PROJECT / "transcript_ui.html").read_text(encoding="utf-8")
        match = re.search(r'<script id="ts-pure">(.*?)</script>', html, re.S)
        self.assertIsNotNone(match)
        script = match.group(1) + r"""
const assert = require('assert');
const P = globalThis.__tsPure;
const segs = [{words: [{word_id: 'a', s: 1, e: 2}, {word_id: 'b', s: 2, e: 3}, {word_id: 'c', s: 2.5, e: 3.5}]}];
const at = (t) => P.activeIdsAt(segs, t).sort();
assert.deepStrictEqual(at(1.99), ['a']);
assert.deepStrictEqual(at(2.0), ['b']);
assert.deepStrictEqual(at(2.6), ['b', 'c']);
assert.deepStrictEqual(at(3.0), ['c']);
const tr = P.buildActiveTracker(segs);
assert.deepStrictEqual(tr.advance(1.1).sort(), ['a']);
assert.deepStrictEqual(tr.advance(2.1).sort(), ['b']);
assert.deepStrictEqual(tr.advance(2.6).sort(), ['b', 'c']);
assert.deepStrictEqual(tr.advance(1.2).sort(), ['a']);
assert.deepStrictEqual(tr.seek(2.2).sort(), ['b']);
assert.strictEqual(P.clipRecordTime({t1: 10, clip_t1: 2}, 1.5), 9.5);
assert.strictEqual(P.clipRecordTime({t1: 10, clip_t1: 'x'}, 1.5), null);
const item = {id: 'r1', rev: 2, t1: 5};
const api = {pack_version: 'v1', pack_rev: 1, bindings: {
  r1: {rev: 2, kind: 'words', word_ids: ['a', 'b']},
  r2: {rev: 2, kind: 'gap', interval: [1, 2]},
  r3: {rev: 2, kind: 'anchor', t: 3}}};
assert.deepStrictEqual(P.resolveBinding(item, api, 'v1', 1), {kind: 'words', word_ids: ['a', 'b']});
assert.deepStrictEqual(P.resolveBinding(item, api, 'v1', 2), {kind: 'anchor', t: 5});
assert.deepStrictEqual(P.resolveBinding(item, api, 'v1'), {kind: 'words', word_ids: ['a', 'b']});
assert.deepStrictEqual(P.resolveBinding({...item, rev: 1}, api, 'v1', 1), {kind: 'anchor', t: 5});
assert.deepStrictEqual(P.resolveBinding(item, api, 'v2', 1), {kind: 'anchor', t: 5});
assert.deepStrictEqual(P.resolveBinding({id: 'r2', rev: 2, t1: 5}, api, 'v1'), {kind: 'gap', interval: [1, 2]});
assert.deepStrictEqual(P.resolveBinding({id: 'r3', rev: 2, t1: 5}, api, 'v1'), {kind: 'anchor', t: 3});
assert.deepStrictEqual(P.resolveBinding({id: 'r9', rev: 1}, api, 'v1'), {kind: 'none'});
const q = P.parseQuery('?card=r5&rev=2&version=v1');
assert.deepStrictEqual(q, {card: 'r5', rev: 2, version: 'v1'});
assert.ok(P.parseQuery('?card=r5&rev=x').rev === null);
assert.strictEqual(P.returnVersionOk({version: 'v0'}, 'v1'), false);
assert.strictEqual(P.returnVersionOk({version: 'v1'}, 'v1'), true);
assert.strictEqual(P.returnVersionOk({version: 'v1'}, null), false);
assert.ok(P.cardMatches(item, 'v1', {id: 'r1', rev: '2', packVersion: 'v1'}));
assert.ok(!P.cardMatches(item, 'v1', {id: 'r1', rev: '2', packVersion: 'v0'}));
assert.ok(!P.cardMatches(item, 'v1', {id: 'r1', rev: '1', packVersion: 'v1'}));
assert.ok(P.returnNote(item, {rev: 2, version: 'v0'}, 'v1').includes('Ссылка устарела'));
assert.ok(P.returnNote(item, {rev: 1, version: 'v1'}, 'v1').includes('редакция 1 → 2'));
assert.strictEqual(P.transcriptKey({transcript_mark: [7, 3, 2], segments: [{}, {}]}), '7|2');
assert.strictEqual(P.formatTime(65.34), '1:05.3');
console.log('OK');
"""
        result = subprocess.run([shutil.which("node")], input=script, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_pair_loading_retries_but_never_returns_mismatched_pack(self):
        html = (PROJECT / "transcript_ui.html").read_text(encoding="utf-8")
        loader = "function fetchJSON(" + html.split("  function fetchJSON(", 1)[1].split("  function prefersReduced(", 1)[0]
        script = loader + r"""
const assert = require('node:assert/strict');
let replies;
global.fetch = async (url) => {
  const [expected, status, payload] = replies.shift();
  assert.equal(url, expected);
  return {ok: status === 200, status, json: async () => payload};
};
const manifest = rev => ['manifest.json', 200, {version: 'v1', pack_rev: rev}];
const transcript = (version, rev) => ['api/transcript', 200, {pack_version: version, pack_rev: rev, segments: []}];
const absent = ['manifest.json', 404, null];
(async () => {
  replies = [manifest(1), transcript('v1', 2), manifest(2), transcript('v1', 2)];
  assert.equal((await fetchPair(false)).manifest.pack_rev, 2);
  replies = [manifest(1), transcript('v1', 2), manifest(1), transcript('v1', 2)];
  await assert.rejects(fetchPair(false), /pack changed/);
  replies = [absent, transcript(null, 0)];
  assert.deepEqual((await fetchPair(true)).manifest.items, []);
  replies = [absent, transcript('v1', 2), manifest(2), transcript('v1', 2)];
  assert.equal((await fetchPair(true)).manifest.version, 'v1');
  replies = [['manifest.json', 500, null], transcript(null, 0)];
  await assert.rejects(fetchPair(true), /500/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run([shutil.which("node")], input=script, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_viewer_refresh_keeps_selection_when_only_clip_availability_changes(self):
        html = (PROJECT / "transcript_ui.html").read_text(encoding="utf-8")
        apply_pair = ("function applyPair(pair, initial)" +
                      html.split("  function applyPair(pair, initial)", 1)[1].split("  async function refresh()", 1)[0])
        script = apply_pair + r"""
const assert = require('node:assert/strict');
const card = {id: 'r1', rev: 1, clip: 'clips/r1.mp3'};
let manifest = {version: 'v1', items: [card]};
let api = {}, selectedId = 'r1', activeItem = card;
const P = {transcriptKey: () => 'same'};
const controller = {setData() {}};
const itemById = id => manifest.items.find(item => item.id === id);
const clipAvailable = item => !!(item && !manifest.clips_removed);
function populateCards() {}
function applySelection() {}
const audioSelections = [];
function setAudioForSelection() {
  activeItem = null;
  audioSelections.push({id: selectedId, available: clipAvailable(itemById(selectedId))});
}
applyPair({manifest: {...manifest, pack_rev: 1, clips_removed: true}, api});
assert.equal(selectedId, 'r1');
applyPair({manifest: {...manifest, clips_removed: false}, api});
assert.equal(selectedId, 'r1');
applyPair({manifest: {...manifest, version: 'v2'}, api});
assert.equal(selectedId, null);
assert.deepEqual(audioSelections, [
  {id: 'r1', available: false}, {id: 'r1', available: true}, {id: null, available: false}
]);
"""
        result = subprocess.run([shutil.which("node")], input=script, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
