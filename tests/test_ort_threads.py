import sys
import unittest
from unittest import mock

from tests import support_isolated_data

import backends
import settings
import worker


def _field(number, value):
    return bytes((number * 8 + 2, len(value))) + value


def _identity_model():
    # Minimal synthetic ONNX Identity graph: float tensor [1], opset 13, IR 8.
    node = _field(1, b"x") + _field(2, b"y") + _field(4, b"Identity")
    shape = _field(1, b"\x08\x01")
    tensor_type = b"\x08\x01" + _field(2, shape)
    type_proto = _field(1, tensor_type)
    input_info = _field(1, b"x") + _field(2, type_proto)
    output_info = _field(1, b"y") + _field(2, type_proto)
    graph = (_field(1, node) + _field(2, b"synthetic") + _field(11, input_info) + _field(12, output_info))
    return b"\x08\x08" + _field(7, graph) + _field(8, b"\x10\x0d")

class OrtThreadsTests(unittest.TestCase):
    def test_factory_passes_ort_limit_separately_from_torch(self):
        fake = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"onnx_asr": fake}), \
             mock.patch.object(backends, "_ort_windows_openvino_libs"), \
             mock.patch.object(backends, "available_providers", return_value=["CPUExecutionProvider"]):
            backends.make_asr({"asr_backend": "onnx-cpu", "asr_quant_cpu": "int8",
                               "ort_threads": 3, "torch_threads": 7})
        options = fake.load_model.call_args.kwargs["sess_options"]
        self.assertEqual(options.intra_op_num_threads, 3)
        self.assertEqual(options.inter_op_num_threads, 1)
        import onnxruntime as ort
        session = ort.InferenceSession(_identity_model(), sess_options=options, providers=["CPUExecutionProvider"])
        self.assertEqual(session.get_session_options().intra_op_num_threads, 3)
        self.assertEqual(session.get_session_options().inter_op_num_threads, 1)

    def test_linux_automatic_limit_divides_budget_by_slots(self):
        with mock.patch.object(backends.sys, "platform", "linux"), \
             mock.patch("resource_limits.cpu_budget", return_value={"effective": 7}), \
             mock.patch.object(backends, "OnnxASR") as onnx:
            backends.make_asr({"asr_backend": "onnx-cpu", "ort_threads": 0, "max_heavy_jobs": 3,
                               "cpu_budget_percent": 85})
        self.assertEqual(onnx.call_args.kwargs["ort_threads"], 1)

    def test_negative_limit_is_rejected_before_backend_fallback(self):
        self.assertFalse(settings._valid_config_value("ort_threads", -1))
        self.assertFalse(settings._valid_config_value("ort_threads", True))
        with mock.patch.object(backends, "OnnxASR") as onnx, mock.patch.object(backends, "TorchASR") as torch:
            with self.assertRaisesRegex(ValueError, "ort_threads"):
                backends.make_asr({"ort_threads": -1})
        onnx.assert_not_called()
        torch.assert_not_called()

    def test_zero_keeps_onnxruntime_defaults(self):
        fake = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"onnx_asr": fake}), \
             mock.patch.object(backends, "_ort_windows_openvino_libs"), \
             mock.patch.object(backends, "available_providers", return_value=["CPUExecutionProvider"]):
            backends.OnnxASR(provider="cpu", quant="int8", ort_threads=0)
        self.assertNotIn("sess_options", fake.load_model.call_args.kwargs)

class Ct2ThreadsTests(unittest.TestCase):
    def test_worker_uses_ct2_limit_not_torch_limit(self):
        with mock.patch.object(backends, "WhisperCT2") as ct2:
            worker._load_whisper("whisper-ct2", "CPU", "int8", "whisper",
                                 {"ct2_threads": 2, "torch_threads": 7}, None)
        self.assertEqual(ct2.call_args.kwargs["cpu_threads"], 2)

    def test_ct2_falls_back_to_explicit_legacy_torch_limit(self):
        with mock.patch.object(backends, "WhisperCT2") as ct2:
            worker._load_whisper("whisper-ct2", "CPU", "int8", "whisper",
                                 {"ct2_threads": 0, "torch_threads": 7}, None)
        self.assertEqual(ct2.call_args.kwargs["cpu_threads"], 7)

    def test_negative_legacy_torch_limit_uses_automatic_ct2_budget(self):
        with mock.patch('resource_limits.threads_per_job', return_value=2), \
             mock.patch.object(backends, 'WhisperCT2') as ct2:
            worker._load_whisper('whisper-ct2', 'CPU', 'int8', 'whisper',
                                 {'ct2_threads': 0, 'torch_threads': -5}, None)
        self.assertEqual(ct2.call_args.kwargs['cpu_threads'], 2)

    def test_explicit_ct2_limit_takes_precedence_over_negative_legacy_torch(self):
        with mock.patch.object(backends, 'WhisperCT2') as ct2:
            worker._load_whisper('whisper-ct2', 'CPU', 'int8', 'whisper',
                                 {'ct2_threads': 3, 'torch_threads': -5}, None)
        self.assertEqual(ct2.call_args.kwargs['cpu_threads'], 3)

    def test_explicit_negative_ct2_limit_still_fails(self):
        with mock.patch.dict(sys.modules, {'faster_whisper': mock.MagicMock()}), \
             self.assertRaisesRegex(ValueError, 'ct2_threads'):
            worker._load_whisper('whisper-ct2', 'CPU', 'int8', 'whisper',
                                 {'ct2_threads': -1, 'torch_threads': 5}, None)

    def test_linux_worker_divides_automatic_ct2_budget(self):
        with mock.patch.object(worker.sys, "platform", "linux"), \
             mock.patch("resource_limits.cpu_budget", return_value={"effective": 7}), \
             mock.patch.object(backends, "WhisperCT2") as ct2:
            worker._load_whisper("whisper-ct2", "CPU", "int8", "whisper",
                                 {"ct2_threads": 0, "max_heavy_jobs": 3}, None)
        self.assertEqual(ct2.call_args.kwargs["cpu_threads"], 1)

    def test_automatic_count_uses_process_limit(self):
        fake = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
             mock.patch("resource_limits.cpu_budget", return_value={"effective": 3}):
            backends.WhisperCT2(cpu_threads=0)
        self.assertEqual(fake.WhisperModel.call_args.kwargs["cpu_threads"], 3)
        self.assertFalse(settings._valid_config_value("ct2_threads", -1))
class TorchThreadsTests(unittest.TestCase):
    def test_linux_diarization_uses_budget_before_loading_model(self):
        fake_torch = mock.MagicMock()
        audio_module = mock.MagicMock()
        audio_module.Pipeline.from_pretrained.side_effect = RuntimeError("synthetic stop")
        with mock.patch.dict(sys.modules, {"torch": fake_torch, "pyannote": mock.MagicMock(),
                                          "pyannote.audio": audio_module}), \
             mock.patch.object(worker.sys, "platform", "linux"), \
             mock.patch("resource_limits.cpu_budget", return_value={"effective": 7}):
            with self.assertRaisesRegex(RuntimeError, "synthetic stop"):
                worker.diarize([], 0, "", {"torch_threads": 0, "max_heavy_jobs": 3}, mock.Mock())
        fake_torch.set_num_threads.assert_called_once_with(1)

if __name__ == "__main__":
    unittest.main()
