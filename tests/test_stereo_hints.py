"""Подсказки каналов не меняют распознавание и открытый документ."""
import copy
import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-stereo-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)

import documents
import recordings
import settings
import worker


HAS_AUDIO_TOOLS = bool(shutil.which("ffmpeg") and shutil.which("ffprobe")
                       and importlib.util.find_spec("soundfile"))


def write_wav(path, samples):
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1 if pcm.ndim == 1 else pcm.shape[1])
        wav.setsampwidth(2)
        wav.setframerate(worker.SR)
        wav.writeframes(pcm.tobytes())


class StereoHintsTests(unittest.TestCase):
    def test_settings(self):
        self.assertEqual(settings.DEFAULTS["stereo_channels"], "off")
        self.assertTrue(settings._valid_config_value("stereo_channels", "auto"))
        self.assertFalse(settings._valid_config_value("stereo_channels", "invalid"))

    @unittest.skipUnless(HAS_AUDIO_TOOLS, "FFmpeg или soundfile отсутствует")
    def test_stereo_energy_and_public_filter(self):
        samples = np.zeros((worker.SR, 2), dtype=np.float32)
        samples[:4000, 0] = 0.8
        samples[:4000, 1] = 0.2
        samples[4000:8000, 0] = 0.2
        samples[4000:8000, 1] = 0.8
        samples[8000:12000] = 0.5
        data = {"speakers": [], "speaker_names": {}, "quality": {}, "segments": [
            {"words": [{"w": "а", "s": 0, "e": 0.25}, {"w": "б", "s": 0.25, "e": 0.5},
                       {"w": "в", "s": 0.5, "e": 0.75}, {"w": "г", "s": 0.75, "e": 1.0}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "stereo.wav"
            write_wav(src, samples)
            worker.add_stereo_hints(src, data, len(samples), {"stereo_channels": "auto"})
        self.assertEqual([w["channel_side"] for w in data["segments"][0]["words"]], ["L", "R", "?", "?"])
        self.assertEqual(data["quality"]["stereo"]["counts"], {"L": 1, "R": 1, "?": 2})
        self.assertAlmostEqual(data["quality"]["stereo"]["mean_left_share"], 0.5)
        public = documents._public_transcript(data)
        self.assertNotIn("stereo", public["quality"])
        self.assertTrue(all("channel_side" not in w for w in public["segments"][0]["words"]))
        _, snapshot, _ = recordings.snapshots_from_worker(data)
        self.assertEqual(snapshot["segments"][0]["words"][0]["channel_side"], "L")
        self.assertEqual(snapshot["quality"]["stereo"]["counts"]["L"], 1)

    @unittest.skipUnless(HAS_AUDIO_TOOLS, "FFmpeg или soundfile отсутствует")
    def test_mono_does_not_change_snapshot(self):
        data = {"segments": [{"words": [{"s": 0, "e": 0.5}]}], "quality": {}}
        before = copy.deepcopy(data)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "mono.wav"
            write_wav(src, np.ones(worker.SR, dtype=np.float32))
            worker.add_stereo_hints(src, data, worker.SR, {"stereo_channels": "auto"})
        self.assertEqual(data, before)

    def test_off_does_not_decode(self):
        data = {"segments": [{"words": [{"s": 0, "e": 1}]}], "quality": {}}
        before = copy.deepcopy(data)
        with mock.patch.object(worker, "stereo_hints", side_effect=AssertionError):
            worker.add_stereo_hints("unused", data, worker.SR, {})
        self.assertEqual(data, before)

    def test_decode_failure_is_warning(self):
        data = {"segments": [], "quality": {}}
        with mock.patch.object(worker, "stereo_hints", side_effect=RuntimeError("decode failed")):
            worker.add_stereo_hints("unused", data, worker.SR, {"stereo_channels": "auto"})
        self.assertIn("decode failed", data["quality"]["stereo"]["warning"])

    @unittest.skipUnless(HAS_AUDIO_TOOLS, "FFmpeg или soundfile отсутствует")
    def test_unaligned_audio_is_not_annotated(self):
        data = {"segments": [{"words": [{"s": 0, "e": 0.5}]}], "quality": {}}
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "stereo.wav"
            write_wav(src, np.ones((worker.SR, 2), dtype=np.float32))
            worker.add_stereo_hints(src, data, worker.SR - 1, {"stereo_channels": "auto"})
        self.assertNotIn("channel_side", data["segments"][0]["words"][0])
        self.assertIn("lengths differ", data["quality"]["stereo"]["warning"])


if __name__ == "__main__":
    unittest.main()
