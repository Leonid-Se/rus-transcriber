"""Самопроверка программы на этом компьютере: тесты, проверка файлов на личные данные, морфология,
версии Python и SQLite (раздел runtime — наблюдение за частным Python программы), место папки данных (облако,
сетевой диск — предупреждение, не отказ), целостность базы записей (quick_check, БД-4(а)).

Только проверки, произвольных команд нет. Тесты идут в отдельном процессе с отдельной временной папкой данных
(настоящие данные не трогаются), проверка файлов только читает, базу записей — только чтение. В ответе нет
запрещённых слов: только где нарушение и какого оно вида.

    python selfcheck.py            # то же из командной строки
"""
import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PureWindowsPath

HERE = Path(__file__).resolve().parent
TESTS_TIMEOUT = 720            # 12 мин: предел, о котором пишет шаг 11 install.ps1 (решение владельца 24.11.2026)
JOBS_ENV = "RT_SELFCHECK_JOBS"  # число процессов с тестами: 1 — по-старому, одним процессом; без значения — по ядрам (до 4)
GROUP_MARGIN = 60              # запас: группы запускателя должны закончиться (и быть убиты) раньше предела самопроверки
MORPH_SAMPLE = ["Если", "Есть", "Тетрадями", "Quartzline", "Москва"]
MORPH_EXPECT = ["Quartzline", "Москва"]


def parse_unittest(text):
    """Итог unittest из его вывода: число тестов, падения, ошибки, пропуски, имена упавших.

    expected_failures — тесты с @unittest.expectedFailure (записанные известные ограничения),
    они не падения; unexpected_successes — такой тест вдруг прошёл (unittest считает это неуспехом,
    имён в обычном выводе не печатает: их показывает запуск тестов с -v).
    """
    ran = re.search(r"Ran (\d+) tests? in ([\d.]+)s", text)
    res = {"ran": int(ran.group(1)) if ran else 0, "seconds": float(ran.group(2)) if ran else None,
           "ok": bool(re.search(r"^OK\b", text, re.M)), "failures": 0, "errors": 0, "skipped": 0,
           "expected_failures": 0, "unexpected_successes": 0}
    m = re.search(r"^(?:OK|FAILED) \(([^)]*)\)", text, re.M)
    if m:
        # Название поля — целиком, с пробелами: «expected failures=2» не должно попасть в failures
        for k, v in re.findall(r"([a-z][a-z ]*)=(\d+)", m.group(1)):
            k = k.strip().replace(" ", "_")
            if k in res:
                res[k] = int(v)
    failed = []
    for block in re.split(r"^=+\n", text, flags=re.M)[1:]:
        head = block.splitlines()[0] if block.strip() else ""
        hm = re.match(r"(FAIL|ERROR): (\S+) \(([^)]+)\)", head)
        if not hm:
            continue
        body = block.split("\n" + "-" * 70, 1)[-1]
        last = [l for l in body.strip().splitlines() if l.strip() and not l.startswith(("Ran ", "OK", "FAILED"))]
        why = next((l for l in reversed(last) if re.match(r"\s*\w*(Error|Exception)\b", l)), last[-1] if last else "")
        failed.append({"kind": hm.group(1), "test": f"{hm.group(3)}", "why": why.strip()[:300]})
    slow = re.findall(r"^\s*([\d.]+)s\s+(\S+) \(([^)]+)\)", text.split("Slowest test durations", 1)[-1], re.M) \
        if "Slowest test durations" in text else []
    if slow:
        res["slowest"] = [{"sec": float(t), "test": full} for t, _, full in slow[:5]]
    res["failed"] = failed[:10]
    if len(failed) > 10:
        res["failed_more"] = len(failed) - 10
    return res


def parse_parallel(text):
    """Итог tests/run_parallel.py: счёт — из его итоговых строк (последние «Ran…» и «OK/FAILED»), упавшие тесты —
    из полного вывода упавших групп, которые запускатель печатает выше итога; нарушения запуска — отдельным списком."""
    cut = text.rfind("\nRan ")
    head, tail = (text[:cut], text[cut:]) if cut >= 0 else ("", text)
    res = parse_unittest(tail)
    res["failed"] = parse_unittest(head)["failed"][:10]
    res.pop("failed_more", None)
    problems = [l.strip()[:300] for l in text.splitlines() if l.startswith(("НАРУШЕНИЕ:", "РАСКЛАДКА:"))]
    if problems:
        res["run_problems"] = problems[:5]
    groups = re.search(r"^групп (\d+)", tail, re.M)
    if groups:
        res["groups"] = int(groups.group(1))
    return res


def _jobs_setting():
    """Сколько процессов с тестами: None — один (по настройке или на одном ядре), 0 — по ядрам, N ≥ 2 — столько групп."""
    raw = os.environ.get(JOBS_ENV, "").strip()
    if raw.isdigit():
        return None if int(raw) <= 1 else int(raw)
    if sys.platform == "linux":
        from resource_limits import cpu_budget
        count = cpu_budget()["effective"]
        return None if count < 2 else min(4, count)
    return None if (os.cpu_count() or 1) < 2 else 0


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=60)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_tree(cmd, cwd, env, timeout):
    """Запуск с выводом; при истечении срока убивается всё дерево процессов (запускатель и его группы). -> (код, текст)."""
    kwargs = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", **kwargs)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=30)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise
    return proc.returncode, out


def _run_tests_parallel(timeout, jobs):
    """Набор по группам модулей (tests/run_parallel.py). -> (результат, None) или (None, причина): тогда — последовательно."""
    launcher = HERE / "tests" / "run_parallel.py"
    if not launcher.is_file():
        return None, "нет tests/run_parallel.py"
    cmd = [sys.executable, "-B", str(launcher), "--timeout", str(max(60, timeout - GROUP_MARGIN))]
    if jobs:
        cmd += ["--jobs", str(jobs)]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    try:
        code, text = _run_tree(cmd, HERE, env, timeout)
    except subprocess.TimeoutExpired:
        return {"ran": 0, "ok": False, "error": f"тесты не уложились в {timeout // 60} мин ({timeout} с)"}, None
    except OSError as ex:
        return None, f"не удалось запустить параллельный запуск: {ex}"
    res = parse_parallel(text)
    res["exit_code"] = code
    res["ok"] = bool(res["ok"]) and code == 0
    res["mode"] = "parallel"
    if not res["ran"]:                                       # запускатель не дошёл до итога: раскладка, запуск, вывод
        return None, f"параллельный запуск не дал итога (код {code}): {text.strip()[-300:]}"
    return res, None


def _run_tests_sequential(timeout):
    with tempfile.TemporaryDirectory(prefix="rt-selfcheck-") as sandbox:
        root = Path(sandbox)
        data, temp = root / "data", root / "tmp"
        data.mkdir()
        temp.mkdir()
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        try:
            cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
            if sys.version_info >= (3, 12):
                cmd += ["--durations", "5"]                # самые медленные тесты — в ответ
            # stdin=DEVNULL: тестам не нужен ввод; из терминала (например, шаг 11 установщика)
            # тест, ждущий ответа человека, иначе зависал бы на скрытом вопросе
            r = subprocess.run(cmd, cwd=str(HERE), env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                               creationflags=0x08000000 if os.name == "nt" else 0)
            res = parse_unittest(r.stderr + "\n" + r.stdout)
            res["exit_code"] = r.returncode
            res["mode"] = "sequential"
            if not res["ran"]:
                res["output_tail"] = (r.stderr or r.stdout)[-800:]
        except subprocess.TimeoutExpired:
            res = {"ran": 0, "ok": False, "error": f"тесты не уложились в {timeout // 60} мин ({timeout} с)"}
        except OSError as ex:
            res = {"ran": 0, "ok": False, "error": f"не удалось запустить тесты: {ex}"}
    return res


def run_tests(timeout=TESTS_TIMEOUT):
    """Тесты программы. По умолчанию — параллельно, группами модулей (tests/run_parallel.py, до 4 процессов; у каждой
    группы своя песочница). RT_SELFCHECK_JOBS=1 или один процессор — прежний путь: один процесс `unittest discover`.
    Если параллельный запуск не дошёл до итога (нет файла, не запустился, раскладка), тесты идут последовательно
    на оставшееся время, причина — в поле fallback. Падения тестов в параллельном запуске откатом не «лечатся»."""
    t0 = time.time()
    res, why = None, None
    jobs = _jobs_setting()
    if jobs is not None:
        res, why = _run_tests_parallel(timeout, jobs)
    if res is None:
        left = timeout - (time.time() - t0)
        if why and left < 120:
            res = {"ran": 0, "ok": False, "error": f"параллельный запуск не удался, на последовательный не осталось времени: {why}"[:300]}
        else:
            res = _run_tests_sequential(int(left) if why else timeout)
            if why:
                res["fallback"] = why[:400]
    res["wall_sec"] = round(time.time() - t0, 1)
    return res


def mask(problems):
    """Нарушения без самих слов: где и какого вида."""
    out = []
    for where, why in problems:
        if why.startswith("запрещённое слово"):
            why = "запрещённое слово (само слово не показывается)"
        elif why.startswith("путь с именем пользователя"):
            why = "путь с именем пользователя"
        out.append({"where": where, "why": why})
    return out


def run_check_repo():
    p = HERE / "tools" / "check_repo.py"
    if not p.exists():
        return {"ok": False, "error": "нет tools/check_repo.py"}
    try:
        spec = importlib.util.spec_from_file_location("rt_check_repo", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        problems, words, is_git = m.check(False)
    except Exception as ex:
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"[:300]}
    if not words:
        # на домашней установке приватный список запрещённых слов недоступен: это не поломка.
        # Проверка путей и формата выполнена; проверку слов владелец делает на своей машине.
        return {"ok": not problems, "partial": True, "words": 0, "violations": len(problems),
                "where": mask(problems)[:20], "mode": "git" if is_git else "папка без git",
                "note": "список запрещённых слов пуст — проверка слов не выполнена (проверка путей выполнена)"}
    return {"ok": not problems, "words": len(words), "violations": len(problems),
            "where": mask(problems)[:20], "mode": "git" if is_git else "папка без git"}


def run_morph():
    try:
        import pymorphy3  # noqa: F401
    except Exception as ex:
        return {"ok": False, "pymorphy3": False, "error": f"pymorphy3 не установлен: {ex}"[:200]}
    try:
        import transcript
        got = [w for w in MORPH_SAMPLE if transcript.vocab_candidate(w)]
    except Exception as ex:
        return {"ok": False, "pymorphy3": True, "error": f"{type(ex).__name__}: {ex}"[:300]}
    return {"ok": got == MORPH_EXPECT, "pymorphy3": True, "got": got, "expected": MORPH_EXPECT}


# Ошибка WAL-reset SQLite (https://sqlite.org/wal.html, раздел 11): есть в 3.7.0–3.51.2, исправлена в 3.51.3;
# исправление перенесено в 3.50.7 и 3.44.6 (и более поздние выпуски этих веток). БД-3а: показать, не отказывать.
WAL_RESET_FIX = (3, 51, 3)
WAL_RESET_BACKPORTS = {(3, 50): 7, (3, 44): 6}


def wal_reset_fixed(version):
    """True — в этой версии SQLite ошибка WAL-reset исправлена, False — нет, None — версию разобрать не удалось."""
    try:
        parts = [int(x) for x in str(version).split(".")[:3]]
    except ValueError:
        return None
    if len(parts) < 2:
        return None
    v = tuple(parts + [0] * (3 - len(parts)))
    if v >= WAL_RESET_FIX:
        return True
    backport = WAL_RESET_BACKPORTS.get(v[:2])
    return backport is not None and v[2] >= backport


def run_storage():
    """Версия SQLite (БД-3а) и место папки данных (БД-8а): облако, сеть или локальный диск. Только читает.

    Папка данных проверяется, только если модуль paths уже загружен (сервер, rt.py): сам selfcheck его не
    импортирует, чтобы не создавать каталоги в папке данных по умолчанию, когда настоящая папка задана иначе
    (установщик запускает selfcheck без RUS_TRANSCRIBER_DATA). Предупреждения не меняют ok."""
    import sqlite3
    version = sqlite3.sqlite_version
    fixed = wal_reset_fixed(version)
    out = {"sqlite": version, "wal_reset_fixed": fixed, "warnings": [], "labels": []}
    if fixed is False:
        out["warnings"].append(
            f"SQLite {version} без исправления ошибки WAL-reset (исправлена в 3.51.3, а также в 3.50.7 и 3.44.6): "
            "при одновременной работе с базой нескольких соединений программы (в разных потоках или процессах — сервер сам держит соединения в разных потоках) база может, очень редко, повредиться. "
            "Это не авария: держите резервы базы; переход на исправленную SQLite готовится отдельно.")
        out["labels"].append("SQLite без исправления WAL-reset")
    paths_mod = sys.modules.get("paths")
    if paths_mod is None or not hasattr(paths_mod, "DATA_DIR"):
        out["data_dir"] = {"kind": "not_checked", "note": "папка данных не проверялась: самопроверка запущена "
                                                          "вне сервера и rt.py"}
        return out
    import cloudpaths
    out["data_dir"] = cloudpaths.classify(paths_mod.DATA_DIR)
    found = cloudpaths.data_dir_warnings(paths_mod.DATA_DIR)
    out["warnings"].extend(found)
    if found:
        out["labels"].append("папка данных или резервов в облаке или на сетевом диске")
    return out


def _runtime_expectations():
    from buildinfo import installation_root

    spec = json.loads((installation_root(HERE) / "runtime-versions.json").read_text(encoding="utf-8"))
    versions = {component["name"]: component["version"] for component in spec["components"]}
    python_minor = tuple(map(int, versions["python"].split(".")[:2]))
    dll = spec["sqlite_dll"]
    return python_minor, versions["sqlite"], PureWindowsPath(dll["path"]).parts, dll["sha256"]


def _loaded_sqlite_dll():
    if os.name != "nt":
        return None
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    kernel.GetModuleHandleW.restype = ctypes.c_void_p
    kernel.GetModuleFileNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
    kernel.GetModuleFileNameW.restype = ctypes.c_uint32
    handle = kernel.GetModuleHandleW("sqlite3.dll")
    if handle:
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel.GetModuleFileNameW(handle, buffer, len(buffer))
        if 0 < length < len(buffer):
            return Path(buffer.value)
    return None


def run_runtime():
    """Версии среды, путь и хэш загруженной SQLite, предупреждения. Проверка только читает."""
    import hashlib
    import sqlite3
    from buildinfo import installation_root

    python_minor, expected_sqlite, dll_parts, expected_hash = _runtime_expectations()
    version = sqlite3.sqlite_version
    expected_python = "%d.%d" % python_minor
    out = {"python": platform.python_version(), "sqlite": version, "wal_reset_fixed": wal_reset_fixed(version),
           "expected": {"python": expected_python, "sqlite": expected_sqlite}, "warnings": []}
    prefix = Path(sys.base_prefix).resolve()
    program = installation_root(HERE)
    out["private_runtime"] = prefix == (program / "runtime").resolve()
    out["sqlite_dll_sha256"] = None
    if dll := _loaded_sqlite_dll():
        try:
            if dll.resolve() == prefix.joinpath(*dll_parts).resolve():
                out["sqlite_dll_sha256"] = hashlib.sha256(dll.read_bytes()).hexdigest()
                if out["private_runtime"] and out["sqlite_dll_sha256"] != expected_hash:
                    out["warnings"].append("Хэш загруженной SQLite не совпадает с закреплённым.")
            elif out["private_runtime"]:
                out["warnings"].append("Загружена SQLite из неожиданного пути.")
        except OSError:
            pass
    if tuple(sys.version_info[:2]) != python_minor:
        out["warnings"].append(f"Python {out['python']}: ожидается Python {expected_python} из частного runtime.")
    if version != expected_sqlite:
        out["warnings"].append(f"SQLite {version}: ожидается SQLite {expected_sqlite} из частного runtime.")
    if not out["private_runtime"] and (program / ".venv").exists():
        out["warnings"].append("Окружение .venv построено не на частном Python программы (папка runtime).")
    return out


def run_database():
    """БД-4(а): quick_check базы записей этой установки — только чтение: основной файл и -wal не меняются, -shm
    может появиться или измениться (живой читатель, БД-2).

    Как и папка данных в run_storage: только если модуль paths уже загружен (сервер, rt.py). Сам selfcheck его не
    импортирует: установщик запускает selfcheck.py без RUS_TRANSCRIBER_DATA, и импорт paths создал бы каталоги
    в папке данных по умолчанию, а проверялась бы не та база."""
    paths_mod = sys.modules.get("paths")
    if paths_mod is None or not hasattr(paths_mod, "STATE_DB"):
        return _database_presence()
    try:
        import autobackup
        import dbguard
        report = dbguard.self_check_report()
        report["autobackup"] = autobackup.self_check_report()    # строки для человека; ok не меняют
        return report
    except Exception as ex:
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"[:300]}



def _database_presence(here=None):
    """Вне сервера и rt.py — только наличие базы по пути из паспорта установки, без импорта paths (он создал бы
    каталоги). Паспорт есть лишь у установленной копии: там базу создал установщик, и её отсутствие — потеря,
    которую обновление не исправляет. В клоне паспорта нет — база не проверяется."""
    try:
        import buildinfo
        data = buildinfo.installed_data_dir(Path(here) if here is not None else HERE)
    except Exception as ex:
        return {"ok": False, "error": f"паспорт установки не прочитан: {type(ex).__name__}: {ex}"[:300]}
    if data is None:
        return {"ok": True, "state": "not_checked",
                "note": "база записей не проверялась: самопроверка запущена вне сервера и rt.py"}
    db = data / "state.sqlite3"                    # то же имя, что paths.STATE_DB
    if db.is_file():
        return {"ok": True, "state": "present",
                "note": "база записей на месте; целостность проверяют сервер и rt.py db-init --check"}
    return {"ok": False, "state": "missing",
            "error": "базы записей нет в папке данных из паспорта установки. Установщик её не пересоздаёт: "
                     "не запускайте обработку и восстановите базу из резерва (rt.py db-restore) или попросите помощи."}


def run(version=None, tests=True, repo=True, morph=True, storage=True, database=True, runtime=True):
    out = {"version": version, "python": platform.python_version(), "program": HERE.name}
    try:
        import buildinfo
        out["build"] = buildinfo.identity(HERE)
    except Exception:
        out["build"] = {"release": None, "commit": None, "source_state": "unknown",
                        "payload_sha256": None, "manifest_status": "unknown"}
    if tests:
        out["tests"] = run_tests()
    if repo:
        out["check_repo"] = run_check_repo()
    if morph:
        out["morphology"] = run_morph()
    if database:
        out["database"] = run_database()
    parts = [k for k in ("tests", "check_repo", "morphology", "database") if k in out]
    out["ok"] = all(out[k].get("ok") for k in parts)
    bad = [k for k in parts if not out[k].get("ok")]
    out["summary"] = "всё в порядке" if out["ok"] else "не в порядке: " + ", ".join(bad)
    if storage:
        try:
            out["storage"] = run_storage()
        except Exception as ex:      # предупреждения не должны ломать самопроверку
            out["storage"] = {"error": f"{type(ex).__name__}: {ex}"[:300], "warnings": [], "labels": []}
        labels = out["storage"].pop("labels", [])
        if labels:
            out["summary"] += "; предупреждения: " + "; ".join(labels) + " (подробно — storage.warnings)"
    if runtime:
        try:
            out["runtime"] = run_runtime()
        except Exception as ex:      # наблюдение не должно ломать самопроверку
            out["runtime"] = {"error": f"{type(ex).__name__}: {ex}"[:300], "warnings": []}
        if out["runtime"]["warnings"]:
            out["summary"] += "; среда Python и SQLite отличается от рассчитанной (подробно — runtime.warnings)"
    return out


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    r = run()
    print(json.dumps(r, ensure_ascii=False, indent=1))
    sys.exit(0 if r["ok"] else 1)
