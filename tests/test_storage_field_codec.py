import random
import unittest

from storage import StorageError, pack_field, unpack_field


class StorageFieldCodecTests(unittest.TestCase):
    def test_round_trip(self):
        samples = (b"", "Правка — точная цитата".encode(), bytes(range(256)),
                   b"x" * 200_000, random.Random(226).randbytes(200_000))
        for raw in samples:
            for level in (1, 6, 9):
                with self.subTest(size=len(raw), level=level):
                    blob = pack_field(raw, max_raw_size=len(raw), max_blob_size=210_000, level=level)
                    self.assertEqual(blob[:5], b"RTZ\x01\x01")
                    self.assertEqual(int.from_bytes(blob[5:13], "big"), len(raw))
                    self.assertEqual(unpack_field(blob, max_raw_size=len(raw), max_blob_size=len(blob)), raw)

    def test_corrupted_fields(self):
        limits = dict(max_raw_size=100, max_blob_size=100)
        blob = pack_field(b"synthetic field", **limits)
        cases = {
            "text": "[]",
            "magic": b"ABC" + blob[3:],
            "version": blob[:3] + b"\x02" + blob[4:],
            "algorithm": blob[:4] + b"\x02" + blob[5:],
            "header only": blob[:13],
            "truncated": blob[:-1],
            "checksum": blob[:-1] + bytes([blob[-1] ^ 1]),
            "trailing": blob + b"\0",
            "second stream": blob + blob[13:],
            "declared too small": blob[:5] + (3).to_bytes(8, "big") + blob[13:],
            "declared too large": blob[:5] + (16).to_bytes(8, "big") + blob[13:],
            "forged size": blob[:5] + b"\xff" * 8 + blob[13:],
        }
        for case, value in cases.items():
            with self.subTest(case=case), self.assertRaises(StorageError):
                unpack_field(value, **limits)

    def test_bounds_apply_to_both_directions(self):
        raw = b"x" * 200_000
        blob = pack_field(raw, max_raw_size=len(raw), max_blob_size=1000)
        for raw_limit, blob_limit in ((len(raw) - 1, len(blob)), (len(raw), len(blob) - 1)):
            limits = dict(max_raw_size=raw_limit, max_blob_size=blob_limit)
            with self.subTest(limits=limits):
                with self.assertRaises(StorageError):
                    pack_field(raw, **limits)
                with self.assertRaises(StorageError):
                    unpack_field(blob, **limits)

        # Компактный поток с допустимым заголовком всё равно превышает его заявленный размер.
        forged = blob[:5] + (65_536).to_bytes(8, "big") + blob[13:]
        with self.assertRaisesRegex(StorageError, "exceeds declared size"):
            unpack_field(forged, max_raw_size=65_536, max_blob_size=len(forged))
