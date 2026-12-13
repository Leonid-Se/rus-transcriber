"""Бэкенды распознавания GigaAM для Windows-ноутбука на Intel Core Ultra.

  openvino  — onnx-asr + ONNX Runtime OpenVINO EP: устройство GPU (Intel Arc iGPU) или CPU;
              NPU по умолчанию отключён — включается тестом скорости только на новых NPU с FP32,
              см. комментарий в OnnxASR.__init__
  dml       — onnx-asr + DirectML (любая DX12-видеокарта, запасной вариант для GPU)
  onnx-cpu  — onnx-asr на процессоре
  torch     — оригинальный пакет gigaam на PyTorch CPU (эталон, самый медленный)
"""
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

import tmpfiles  # noqa: E402
import paths  # noqa: F401  (задаёт HF_HOME и др. до загрузки моделей)
import download_hint  # noqa: E402
from paths import GIGAAM_DIR, OPENVINO_DIR

SR = 16000
HERE = Path(__file__).resolve().parent

# имена одной и той же модели в двух пакетах
ONNX_NAMES = {"v3_e2e_rnnt": "gigaam-v3-e2e-rnnt", "v3_e2e_ctc": "gigaam-v3-e2e-ctc",
              "v3_rnnt": "gigaam-v3-rnnt", "v3_ctc": "gigaam-v3-ctc",
              # GigaAM Multilingual (onnx-asr >= 0.12): только CTC, текст строчными без пунктуации;
              # пока используется только в тесте скорости как кандидат в третью модель голосования
              "multilingual_ctc": "gigaam-multilingual-ctc",
              "multilingual_large_ctc": "gigaam-multilingual-large-ctc"}

# fp32-модели больше 2 ГБ хранят веса в отдельном файле *.onnx.data. В кэше Hugging Face он —
# символическая ссылка в общую папку blobs, и ONNX Runtime 1.24 отказывается его читать
# («External data path ... escapes model directory»). Такие модели скачиваются обычными файлами
# в свою папку и загружаются оттуда. Имя onnx-asr -> (репозиторий, имя файла модели без .onnx).
EXTERNAL_DATA_MODELS = {
    "gigaam-multilingual-large-ctc": ("istupakov/gigaam-multilingual-large-ctc-onnx",
                                      "multilingual_large_ctc"),
}


def _plain_model_dir(name):
    """Папка с обычными (не ссылками) файлами fp32-модели; докачивает недостающее."""
    from huggingface_hub import snapshot_download
    repo, stem = EXTERNAL_DATA_MODELS[name]
    target = paths.CACHE / "onnx-models" / name
    snapshot_download(repo, local_dir=str(target),
                      allow_patterns=["config.json", "*vocab*.txt", f"{stem}.onnx", f"{stem}.onnx.data"])
    return target


def _ort_windows_openvino_libs():
    """На Windows библиотеки OpenVINO нужно явно добавить в PATH до создания сессии."""
    if os.name != "nt":
        return
    try:
        import onnxruntime.tools.add_openvino_win_libs as w
        w.add_openvino_libs_to_path()
    except Exception:
        try:
            import openvino  # noqa: F401  (пакет openvino сам регистрирует свои dll)
        except Exception:
            pass


def available_providers():
    try:
        _ort_windows_openvino_libs()
        import onnxruntime as ort
        return ort.get_available_providers()
    except Exception:
        return []


def openvino_devices():
    try:
        import openvino as ov
        return ov.Core().available_devices
    except Exception:
        return []


def normalize_device(name, default="CPU"):
    """Имя устройства OpenVINO — заглавными и без пробелов: «gpu » иначе не находится."""
    return ":".join(part.strip().upper() for part in str(name or default).split(":"))


def _npu_fp32(caps):
    """Есть ли в возможностях NPU режим FP32. У Meteor Lake (Core Ultra Series 1) его нет."""
    return any(str(c).strip().upper() in ("FP32", "F32") for c in caps)


def npu_info():
    """Что за NPU и годится ли он для GigaAM.

    У NPU первого поколения (Meteor Lake, Core Ultra Series 1) нет FP32, а компилятор
    вдобавок неверно считает GigaAM. Такой NPU нельзя ни тестировать, ни предлагать.
    """
    info = {"available": False, "fp32": False, "name": "", "capabilities": [],
            "reason": "OpenVINO не видит NPU"}
    try:
        import openvino as ov
        core = ov.Core()
        if "NPU" not in core.available_devices:
            return info
        info["available"] = True
        info["reason"] = "NPU не поддерживает FP32 (Meteor Lake / Core Ultra Series 1)"
        try:
            info["name"] = str(core.get_property("NPU", "FULL_DEVICE_NAME"))
        except Exception:
            pass
        try:
            info["capabilities"] = [str(x) for x in core.get_property("NPU", "OPTIMIZATION_CAPABILITIES")]
        except Exception:
            pass
        info["fp32"] = _npu_fp32(info["capabilities"])
        if info["fp32"]:
            info["reason"] = "NPU поддерживает FP32"
    except Exception as ex:
        info["reason"] = f"NPU недоступен: {type(ex).__name__}: {ex}"
    return info


def backend_for_device(device):
    """Бэкенд по устройству: процессор — onnx-cpu, GPU/NPU — OpenVINO."""
    return "onnx-cpu" if normalize_device(device) == "CPU" else "openvino"


def actual_providers(model):
    """Провайдеры, на которых реально создана сессия onnx-asr (или пусто, если не понять)."""
    a = getattr(model, "asr", model)
    for attr in ("_encoder", "_model", "_decoder"):
        sess = getattr(a, attr, None)
        if sess is not None and hasattr(sess, "get_providers"):
            return list(sess.get_providers())
    return []


def _as_text(res):
    if isinstance(res, str):
        return res
    for attr in ("text", "transcription"):
        if hasattr(res, attr):
            return getattr(res, attr)
        if isinstance(res, dict) and attr in res:
            return res[attr]
    return str(res)


def _observed_recognize(model, pieces, batches, *, pad=None, kwargs=None, progress=None,
                        timestamped=False):
    """Распознавание с протоколом попыток; повторяем только технические ошибки по одному разу.

    Индексы относятся к исходному списку, даже если пакеты отсортированы по длине.
    Аудио и текст в диагностике не сохраняются; сообщения исключений могут содержать личные данные.
    """
    kwargs = kwargs or {}
    prepare = pad or (lambda x: x.astype(np.float32))
    output = [None if timestamped else ""] * len(pieces)
    records = [{"index": i, "samples": len(p), "attempts": [], "state": "not_attempted"}
               for i, p in enumerate(pieces)]
    done = 0

    def attempt(indices, retry=False):
        start = time.monotonic()
        inputs = []
        try:
            if any(len(pieces[i]) == 0 for i in indices):
                raise ValueError("пустой аудиофрагмент")
            inputs = [prepare(pieces[i]) for i in indices]
            result = model.recognize(inputs, sample_rate=SR, **kwargs)
            if not isinstance(result, (list, tuple)) or len(result) != len(indices):
                raise TypeError("неверный формат или количество результатов пакета")
            if timestamped:
                for pos, r in enumerate(result):
                    if r is None or not all(hasattr(r, k) for k in ("tokens", "timestamps", "logprobs")):
                        raise TypeError("неверный формат результата со временем")
                    tokens, timestamps, logprobs = r.tokens, r.timestamps, r.logprobs
                    # onnx-asr допускает None для необязательных массивов; полностью
                    # пустой ответ — неизвестная пустота, а не техническая ошибка.
                    if not tokens and not str(getattr(r, "text", "") or "").strip():
                        if (timestamps is None or len(timestamps) == 0) and \
                                (logprobs is None or len(logprobs) == 0):
                            continue
                    if tokens is None or timestamps is None or logprobs is None:
                        raise TypeError("неполный результат со временем")
                    if len(tokens) != len(timestamps) or len(tokens) != len(logprobs):
                        raise ValueError("несогласованные размеры результата")
                    if not tokens and str(getattr(r, "text", "") or "").strip():
                        raise ValueError("текст без токенов")
                    if any(not isinstance(t, str) for t in tokens):
                        raise TypeError("неверный тип токена")
                    if any(not np.isfinite(t) or t < 0 or t > len(inputs[pos]) / SR for t in timestamps) or \
                            any(a > b for a, b in zip(timestamps, timestamps[1:])) or \
                            any(not np.isfinite(p) or p > 0 for p in logprobs):
                        raise ValueError("неверные времена или вероятности")
                values = result
            else:
                if any(r is None or not (isinstance(r, str) or hasattr(r, "text") or
                                         hasattr(r, "transcription") or
                                         isinstance(r, dict) and ("text" in r or "transcription" in r))
                       for r in result):
                    raise TypeError("неверный формат текстового результата")
                values = [_as_text(r).strip() for r in result]
            elapsed = round(time.monotonic() - start, 4)
            for i, value in zip(indices, values):
                output[i] = value
                empty = not (getattr(value, "tokens", None) if timestamped else value)
                records[i]["attempts"].append({"result": "empty" if empty else "ok", "retry": retry,
                                               "batch": list(indices), "input_samples": len(inputs[indices.index(i)]),
                                               "elapsed_sec": elapsed})
                records[i]["state"] = "empty_unknown" if empty else "ok"
            return True
        except Exception as ex:
            elapsed = round(time.monotonic() - start, 4)
            for pos, i in enumerate(indices):
                records[i]["attempts"].append({"result": "error", "error_type": type(ex).__name__,
                                               "retry": retry, "batch": list(indices),
                                               "input_samples": len(inputs[pos]) if pos < len(inputs) else None,
                                               "elapsed_sec": elapsed})
                records[i]["state"] = "error"
            print(f"[asr] ошибка попытки ({type(ex).__name__}); фрагментов: {len(indices)}",
                  file=sys.stderr, flush=True)
            return False

    for indices in batches:
        if not attempt(indices):
            for i in indices:
                attempt([i], retry=True)
        done += len(indices)
        if progress:
            progress(done, len(pieces))
    return output, records


class OnnxASR:
    def __init__(self, model="v3_e2e_rnnt", device="CPU", provider="openvino", pad_to=0.0, batch=1,
                 quant=None, language=None, allow_npu=False, ort_threads=0):
        import onnx_asr
        _ort_windows_openvino_libs()
        have = available_providers()
        ov_options = None
        device = normalize_device(device)
        if provider == "openvino":
            if "OpenVINOExecutionProvider" not in have:
                raise RuntimeError(f"OpenVINO EP недоступен (есть: {have}). Нужен пакет onnxruntime-openvino")
            cache = OPENVINO_DIR
            cache.mkdir(parents=True, exist_ok=True)
            ov_options = {"device_type": device, "cache_dir": str(cache)}
            if device == "NPU":
                # NPU для GigaAM по умолчанию отключён. На Meteor Lake (Core Ultra Series 1)
                # компилятор Intel NPU неверно считает блок относительного позиционного
                # кодирования в self-attention: расхождение выхода энкодера с CPU около 93%
                # (корреляция 0,51), текст искажается. Проверено на OpenVINO 2025.4.1 и 2026.4.1.
                # Включается только тестом скорости: он сверяет текст с эталоном и сохраняет
                # "asr_allow_npu": true лишь если NPU действительно даёт правильный текст.
                info = npu_info()
                if not allow_npu:
                    raise RuntimeError(
                        "NPU отключён: на GigaAM он может давать неверный текст "
                        "(ошибка компилятора Intel NPU). Включить можно тестом скорости.")
                if not info["available"]:
                    raise RuntimeError(f"NPU не найден: {info['reason']}")
                if not info["fp32"]:
                    raise RuntimeError(
                        f"NPU {info['name'] or ''} не поддерживает FP32 ({info['reason']}). "
                        "Meteor Lake / Core Ultra Series 1 для GigaAM не тестируем.")
            providers = [("OpenVINOExecutionProvider", ov_options), "CPUExecutionProvider"]
        elif provider == "dml":
            if "DmlExecutionProvider" not in have:
                raise RuntimeError(f"DirectML недоступен (есть: {have}). Нужен пакет onnxruntime-directml")
            providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
        else:
            providers = ["CPUExecutionProvider"]
        self.name = f"{provider}:{device if provider == 'openvino' else ''}".rstrip(":")
        self.model_name = model
        self.pad_to = float(pad_to or 0)
        self.batch = max(1, int(batch or 1))
        if self.batch > 1:
            self.name += f":b{self.batch}"
        self.language = language
        kw = {"quantization": quant} if quant else {}
        threads = int(ort_threads or 0)
        if threads < 0:
            raise ValueError("ort_threads не может быть отрицательным")
        if threads:
            import onnxruntime as ort
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            options.inter_op_num_threads = 1
            kw["sess_options"] = options
        onnx_name = ONNX_NAMES.get(model, model)
        if not quant and onnx_name in EXTERNAL_DATA_MODELS:
            kw["path"] = _plain_model_dir(onnx_name)
        self.model = onnx_asr.load_model(onnx_name, providers=providers, **kw)
        if provider == "openvino":
            # onnxruntime умеет молча выбросить OpenVINO EP и посчитать на CPU, не сообщив
            # об ошибке. Тогда «GPU» в статусе — неправда, и откат на следующий бэкенд
            # не срабатывает. Проверяем, на чём создана сессия энкодера.
            provs = actual_providers(self.model)
            if provs and "OpenVINOExecutionProvider" not in provs:
                raise RuntimeError(
                    f"OpenVINO EP не подключился, сессия считает на {provs}. "
                    "Проверьте драйвер Intel и версии openvino/onnxruntime.")
        if quant:
            self.name += f":{quant}"

    def _pad(self, audio):
        if self.pad_to > 0:
            # дополняем тишиной до кратной длины, чтобы GPU не перекомпилировал модель под каждый размер
            step = int(self.pad_to * SR)
            need = -len(audio) % step
            if need:
                audio = np.concatenate([audio, np.zeros(need, dtype=np.float32)])
        return audio.astype(np.float32)

    def transcribe(self, audio):
        return _as_text(self.model.recognize(self._pad(audio), sample_rate=SR)).strip()

    def transcribe_many(self, pieces, progress=None):
        """Распознаёт список фрагментов пакетами по self.batch. Внутри пакета фрагменты похожей длины
        (сортировка по длине), чтобы почти не тратить время на дополнение тишиной. Порядок сохраняется."""
        out = [""] * len(pieces)
        order = sorted(range(len(pieces)), key=lambda i: len(pieces[i]))
        done = g = 0
        while g < len(order):
            idx = order[g:g + self.batch]
            g += len(idx)  # шаг берётся заново: после отката на поштучное self.batch станет 1
            if self.batch > 1:
                try:
                    res = self.model.recognize([self._pad(pieces[i]) for i in idx], sample_rate=SR)
                    if not isinstance(res, (list, tuple)) or len(res) != len(idx):
                        raise TypeError(f"пакет вернул {type(res).__name__}")
                    for i, r in zip(idx, res):
                        out[i] = _as_text(r).strip()
                except Exception as ex:
                    print(f"[asr] пакетное распознавание не работает ({ex}), перехожу на поштучное",
                          file=sys.stderr, flush=True)
                    self.batch = 1
                    self.name = self.name.rsplit(":b", 1)[0]
                    for i in idx:
                        out[i] = self.transcribe(pieces[i])
            else:
                for i in idx:
                    out[i] = self.transcribe(pieces[i])
            done += len(idx)
            if progress:
                progress(done, len(pieces))
        return out


    def transcribe_timestamped(self, pieces, progress=None, diagnostics=None):
        """Как transcribe_many, но возвращает TimestampedResult (токены, времена, вероятности)."""
        model = self.model.with_timestamps()
        if diagnostics is not None:
            order = sorted(range(len(pieces)), key=lambda i: len(pieces[i]))
            bs = max(1, min(self.batch, 16))
            batches = [order[g:g + bs] for g in range(0, len(order), bs)]
            result, records = _observed_recognize(model, pieces, batches, pad=self._pad,
                                                  progress=progress, timestamped=True)
            diagnostics.extend(records)
            return result
        out = [None] * len(pieces)
        order = sorted(range(len(pieces)), key=lambda i: len(pieces[i]))
        bs = max(1, min(self.batch, 16))  # как в тесте скорости: пакет ограничен, чтобы не раздувать память
        done = g = 0
        while g < len(order):
            idx = order[g:g + bs]
            g += len(idx)
            try:
                res = model.recognize([self._pad(pieces[i]) for i in idx], sample_rate=SR)
                if not isinstance(res, (list, tuple)) or len(res) != len(idx):
                    raise TypeError(f"пакет вернул {type(res).__name__}")
                for i, r in zip(idx, res):
                    out[i] = r
            except Exception as ex:
                if bs == 1:
                    print(f"[asr] кусок не распознан: {ex}", file=sys.stderr, flush=True)
                    continue
                print(f"[asr] пакетное распознавание со временами не работает ({ex}), перехожу на поштучное",
                      file=sys.stderr, flush=True)
                bs = 1
                for i in idx:
                    try:
                        out[i] = model.recognize(self._pad(pieces[i]), sample_rate=SR)
                    except Exception as ex2:
                        print(f"[asr] кусок не распознан: {ex2}", file=sys.stderr, flush=True)
            done += len(idx)
            if progress:
                progress(done, len(pieces))
        return out


    def transcribe_texts(self, pieces, progress=None, diagnostics=None):
        """Только текст (для Whisper: времён слов он не отдаёт). Язык — self.language."""
        kw = {"language": self.language} if self.language else {}
        if diagnostics is not None:
            bs = max(1, min(self.batch, 4))
            batches = [list(range(g, min(g + bs, len(pieces)))) for g in range(0, len(pieces), bs)]
            result, records = _observed_recognize(self.model, pieces, batches, kwargs=kw, progress=progress)
            diagnostics.extend(records)
            return result
        out = [""] * len(pieces)
        bs = max(1, min(self.batch, 4))
        for g in range(0, len(pieces), bs):
            idx = list(range(g, min(g + bs, len(pieces))))
            try:
                res = self.model.recognize([pieces[i].astype(np.float32) for i in idx], sample_rate=SR, **kw)
                for i, r in zip(idx, res):
                    out[i] = _as_text(r).strip()
            except Exception as ex:
                print(f"[asr] пакет не распознан ({ex}), поштучно", file=sys.stderr, flush=True)
                for i in idx:
                    try:
                        out[i] = _as_text(self.model.recognize(pieces[i].astype(np.float32), sample_rate=SR, **kw)).strip()
                    except Exception as ex2:
                        print(f"[asr] кусок не распознан: {ex2}", file=sys.stderr, flush=True)
            if progress:
                progress(min(g + bs, len(pieces)), len(pieces))
        return out


def texts_timed(asr, pieces, progress=None, diagnostics=None):
    """Текст и слова со временами одним вызовом модели, теми же пакетами и параметрами, что
    OnnxASR.transcribe_texts (без дополнения тишиной; язык — asr.language). Нужен только для сохранения
    гипотез (hypstore): текст для голосования берётся из .text того же результата. Совпадение текста
    с transcribe_texts проверено сравнением на настоящей модели только для моделей из
    worker.TIMED_THIRD_VERIFIED; для остальных worker этот путь не вызывает.
    -> (тексты, результаты со временами или None по кускам)."""
    kw = {"language": asr.language} if asr.language else {}
    model = asr.model.with_timestamps()
    bs = max(1, min(asr.batch, 4))
    batches = [list(range(g, min(g + bs, len(pieces)))) for g in range(0, len(pieces), bs)]
    results, records = _observed_recognize(model, pieces, batches, kwargs=kw, progress=progress, timestamped=True)
    texts = [_as_text(r).strip() if r is not None else "" for r in results]
    for rec, text in zip(records, texts):       # «пусто» — по тексту, как у transcribe_texts
        for attempt in rec["attempts"]:
            if attempt.get("result") in ("ok", "empty"):
                attempt["result"] = "ok" if text else "empty"
        if rec.get("state") in ("ok", "empty_unknown"):
            rec["state"] = "ok" if text else "empty_unknown"
    if diagnostics is not None:
        diagnostics.extend(records)
    return texts, results


class WhisperOV:
    """Whisper: тяжёлый кодировщик — напрямую в OpenVINO (видеокарта Arc или CPU), лёгкий декодер —
    onnxruntime на процессоре. У fp16-модели оптимизатор onnxruntime падает на слиянии LayerNorm,
    поэтому кодировщик fp16 идёт в OpenVINO, декодер — int8 (входы/выходы float32) в onnxruntime
    с базовой оптимизацией."""

    def __init__(self, model="onnx-community/whisper-large-v3-turbo", device="GPU", quant="fp16",
                 dec_quant="int8", language="ru", batch=1):
        import time as _t
        import onnxruntime as ort
        import openvino as ov
        import onnx_asr.loader as L
        import onnx_asr.models.whisper as WM
        from huggingface_hub import hf_hub_download
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        res = L.create_asr_resolver(model, None)
        files = res.resolve_model(quantization=dec_quant)
        sfx = f"_{quant}" if quant else ""
        enc_path = Path(files["decoder"]).parent / f"encoder_model{sfx}.onnx"
        if not enc_path.exists():
            enc_path = Path(hf_hub_download(model, f"onnx/encoder_model{sfx}.onnx"))
            try:
                hf_hub_download(model, f"onnx/encoder_model{sfx}.onnx_data")
            except Exception:
                pass

        class _Stub:        # кодировщик onnxruntime не нужен — его заменяет OpenVINO
            def get_providers(self):
                return ["CPUExecutionProvider"]

            def get_provider_options(self):
                return {"CPUExecutionProvider": {}}

        real = WM.rt

        class _RT:
            def __getattr__(self, n):
                return getattr(real, n)

            def InferenceSession(self, path, *a, **kw):
                return _Stub() if "encoder_model" in Path(str(path)).name else real.InferenceSession(path, *a, **kw)

        mgr = L.Manager(so, ["CPUExecutionProvider"], None, None, None)
        WM.rt = _RT()
        try:
            asr = res.model_type(files, mgr._create_preprocessor,
                                 {"sess_options": so, "providers": ["CPUExecutionProvider"]})
        finally:
            WM.rt = real
        self.adapter = mgr._create_asr_adapter(asr)
        self.asr = asr
        dec_in = {x.name: x.type for x in asr._decoder.get_inputs()}
        dec_dtype = np.float16 if "float16" in dec_in.get("encoder_hidden_states", "") else np.float32

        core = ov.Core()
        cache = OPENVINO_DIR / "whisper"
        cache.mkdir(parents=True, exist_ok=True)
        try:
            core.set_property({"CACHE_DIR": str(cache)})
        except Exception:
            pass
        t0 = _t.time()
        m = core.read_model(str(enc_path))
        self.batch = B = max(1, int(batch or 1))
        inp = m.inputs[0]
        mels = inp.get_partial_shape()[1]
        mels = mels.get_length() if mels.is_static else int(asr.config.get("num_mel_bins", 128))
        m.reshape({inp.get_any_name(): [B, mels, 3000]})
        self.enc = core.compile_model(m, device)
        self.compile_sec = round(_t.time() - t0, 1)
        in_dtype = np.float16 if "f16" in str(self.enc.inputs[0].get_element_type()) else np.float32
        self.language = language
        self.name = f"whisper-ov:{device}:{quant}+dec-{dec_quant}"
        self.model_name = model
        from onnxruntime import OrtValue
        req = self.enc.create_infer_request()

        def _encode(waveforms, waveforms_len):
            feats, _ = asr._preprocessor(waveforms, waveforms_len)
            feats = np.asarray(feats)
            n = feats.shape[0]
            if feats.shape[-1] != 3000:
                pad = np.zeros(feats.shape[:-1] + (3000,), dtype=feats.dtype)
                pad[..., :min(3000, feats.shape[-1])] = feats[..., :3000]
                feats = pad
            if n < B:
                feats = np.concatenate([feats, np.zeros((B - n,) + feats.shape[1:], dtype=feats.dtype)])
            out = req.infer({0: feats.astype(in_dtype)})[self.enc.outputs[0]][:n]
            return OrtValue.ortvalue_from_numpy(np.ascontiguousarray(out, dtype=dec_dtype))

        asr._encode = _encode     # декодер onnx-asr берёт выход кодировщика как OrtValue на процессоре

    def transcribe_texts(self, pieces, progress=None, diagnostics=None):
        kw = {"language": self.language} if self.language else {}
        if diagnostics is not None:
            batches = [list(range(g, min(g + self.batch, len(pieces))))
                       for g in range(0, len(pieces), self.batch)]
            result, records = _observed_recognize(self.adapter, pieces, batches, kwargs=kw, progress=progress)
            diagnostics.extend(records)
            return result
        out = [""] * len(pieces)
        for g in range(0, len(pieces), self.batch):
            idx = list(range(g, min(g + self.batch, len(pieces))))
            try:
                res = self.adapter.recognize([pieces[i].astype(np.float32) for i in idx], sample_rate=SR, **kw)
                for i, r in zip(idx, res):
                    out[i] = _as_text(r).strip()
            except Exception as ex:
                print(f"[whisper] пакет не распознан: {ex}", file=sys.stderr, flush=True)
            if progress:
                progress(min(g + self.batch, len(pieces)), len(pieces))
        return out


class WhisperCT2:
    """Whisper через faster-whisper (CTranslate2) на процессоре — альтернатива onnx-пути,
    выбирается тестом скорости (bench записывает asr_third_backend=whisper-ct2).
    Пакет faster-whisper ставится с --no-deps: он тянет обычный onnxruntime, который
    взаимно исключаем с onnxruntime-openvino; onnxruntime нужен faster-whisper только
    для встроенного VAD, который здесь не используется (vad_filter=False)."""

    def __init__(self, model="large-v3-turbo", compute_type="int8", cpu_threads=0, language="ru"):
        from faster_whisper import WhisperModel
        threads = int(cpu_threads or 0)
        if threads < 0:
            raise ValueError("ct2_threads не может быть отрицательным")
        if threads == 0:
            from resource_limits import cpu_budget
            threads = cpu_budget()["effective"]
        self.model = WhisperModel(model, device="cpu", compute_type=compute_type, cpu_threads=threads)
        self.language = language
        self.name = f"whisper-ct2:{compute_type}:t{threads}"
        self.model_name = model
        self.compile_sec = None

    def transcribe_texts(self, pieces, progress=None, diagnostics=None):
        """Кусок за куском, как у onnx-пути; диагностика в том же формате (state/attempts),
        ошибка одного куска не роняет запуск."""
        kw = {"language": self.language} if self.language else {}
        out = [""] * len(pieces)
        records = [{"index": i, "samples": len(p), "attempts": [], "state": "not_attempted"}
                   for i, p in enumerate(pieces)]
        for i, p in enumerate(pieces):
            t0 = time.monotonic()
            try:
                if len(p) == 0:
                    raise ValueError("пустой аудиофрагмент")
                segments, _info = self.model.transcribe(p.astype(np.float32), beam_size=1,
                                                        vad_filter=False, **kw)
                text = "".join(s.text for s in segments).strip()
                out[i] = text
                elapsed = round(time.monotonic() - t0, 4)
                records[i]["attempts"].append({"result": "empty" if not text else "ok", "retry": False,
                                               "batch": [i], "input_samples": len(p), "elapsed_sec": elapsed})
                records[i]["state"] = "empty_unknown" if not text else "ok"
            except Exception as ex:
                elapsed = round(time.monotonic() - t0, 4)
                records[i]["attempts"].append({"result": "error", "error_type": type(ex).__name__,
                                               "retry": False, "batch": [i], "input_samples": len(p),
                                               "elapsed_sec": elapsed})
                records[i]["state"] = "error"
                print(f"[whisper-ct2] кусок {i} не распознан ({type(ex).__name__})", file=sys.stderr, flush=True)
            if progress:
                progress(i + 1, len(pieces))
        if diagnostics is not None:
            diagnostics.extend(records)
        return out

    def transcribe(self, audio):
        segments, _info = self.model.transcribe(audio.astype(np.float32), beam_size=1, vad_filter=False,
                                                **({"language": self.language} if self.language else {}))
        return "".join(s.text for s in segments).strip()

    def transcribe_many(self, pieces, progress=None):
        return self.transcribe_texts(pieces, progress=progress)


class TorchASR:
    def __init__(self, model="v3_e2e_rnnt"):
        import gigaam
        self.name = "torch:cpu"
        self.model = gigaam.load_model(model, download_root=str(GIGAAM_DIR))
        self._tmp = tmpfiles.scratch("gigaam_")

    def transcribe(self, audio):
        import soundfile as sf
        p = self._tmp / "piece.wav"
        sf.write(p, audio, SR)
        return _as_text(self.model.transcribe(str(p))).strip()

    def transcribe_many(self, pieces, progress=None):
        out = []
        for k, p in enumerate(pieces, 1):
            out.append(self.transcribe(p))
            if progress:
                progress(k, len(pieces))
        return out


def make_asr(cfg):
    """Создаёт бэкенд по config.json; при ошибке откатывается к следующему по списку."""
    model = cfg.get("asr_model", "v3_e2e_rnnt")
    backend = cfg.get("asr_backend", "auto")
    device = normalize_device(cfg.get("asr_device", "CPU"))
    pad = cfg.get("pad_to_seconds", 0)
    batch = cfg.get("asr_batch", 1)
    allow_npu = bool(cfg.get("asr_allow_npu", False))
    ort_threads = int(cfg.get("ort_threads", 0) or 0)
    if ort_threads < 0:
        raise ValueError("ort_threads не может быть отрицательным")
    if ort_threads == 0 and "cpu_budget_percent" in cfg:
        from resource_limits import threads_per_job
        ort_threads = threads_per_job(cfg.get("max_heavy_jobs", 2), cfg["cpu_budget_percent"])
    if backend == "auto":
        order = [("openvino", device)]
        if device != "CPU":          # при явном выборе процессора DirectML не пробуем: он всегда GPU
            order.append(("dml", None))
        order += [("onnx-cpu", None), ("torch", None)]
    else:
        order = [(backend, device), ("onnx-cpu", None), ("torch", None)]
    import transcript                    # возможности моделей (transcript.asr_model_caps)
    if not transcript.asr_model_caps(model)["torch"]:
        # у пакета gigaam (PyTorch) Whisper нет
        order = [o for o in order if o[0] != "torch"]
    errors = []
    for b, d in order:
        try:
            if b == "torch":
                return TorchASR(model), errors
            prov = {"onnx-cpu": "cpu"}.get(b, b)
            quant = cfg.get("asr_quant") if b != "onnx-cpu" else cfg.get("asr_quant_cpu", cfg.get("asr_quant"))
            return OnnxASR(model, device=d or "CPU", provider=prov, pad_to=pad if b != "onnx-cpu" else 0,
                           batch=batch, quant=quant, language=cfg.get("asr_language"),
                           allow_npu=allow_npu, ort_threads=ort_threads), errors
        except Exception as ex:
            errors.append(f"{b}{':' + d if d else ''}: {type(ex).__name__}: {ex}")
            print(f"[asr] {errors[-1]} → пробую следующий вариант", file=sys.stderr, flush=True)
    message = "Ни один бэкенд распознавания не запустился:\n" + "\n".join(errors)
    hint = download_hint.certificate_hint("\n".join(errors))
    raise RuntimeError(message + ("\n" + hint if hint else ""))
