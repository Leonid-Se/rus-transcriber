"""БД-8б (а): вопрос человеку до запуска, если запись лежит в облачной папке, и его ответы.

Документы записи (стенограмма, конспект) пишутся в подпапку рядом с аудио, `<имя>.rus-transcriber`. В облачной
папке клиент синхронизации их выгрузит. Поэтому до запуска спрашиваем человека: класть документы рядом — для этой
папки с аудио или для всех папок этого облака (слово владельца «Спрашивать раз на папку»; «запоминать ответ за папкой
с аудио, а кнопка «для всех» — для всего облака клиента» — «Да, так»). Хранится только «да»; «нет» — отказ запуска
с советом, ответ не записывается, при следующем запуске вопрос повторится. Режима «только в базе» пока нет (БД-8б (б)).

Отвечает только человек: окно подтверждения (MCP), терминал (rt.py) или кнопка локального экрана. При
confirm_mode=off запуск идёт, но ответ не записывается: это не слово человека. Неполная проверка папки — без
вопроса, предупреждение в ответе запуска. Сетевой диск — отказ: документы там не пишутся (storage.check_local_path).

Ответ привязан к папке, о которой спрошено: он несёт её ключ (answer["folder"]), и если папка документов к моменту
запуска другая — вопрос заново (T276-2, T276-4). Папка документов — папка самого аудиофайла после разрешения ссылок:
там их создаёт worker.py; путь ссылки до разрешения проверяется только на сетевой диск (O268-1). Человек видит путь
папки в окне, в терминале и на экране (T276-3).

«Для всех папок» — для одной учётной записи клиента, а не для всего клиента: личный и рабочий OneDrive (с
библиотеками SharePoint) — разные облака, рабочее могут видеть коллеги (О276-1). Учётную запись знает только корень
SyncRootManager (cloudpaths, `account`); в ключе ответа она хранится хэшем. Не определилась (папка найдена по среде,
реестру клиента, Cloud Files API или по имени) — только «для этой папки» (О276-1, О276-2).
"""
import hashlib
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import cloudpaths

SCOPES = ("folder", "client")
# Клиенты, которых детектор опознаёт по имени: «для всех папок» — только для них. Неизвестный провайдер
# SyncRootManager приходит с общим именем «облако»: общий ключ разрешил бы чужое облако без вопроса (T276b-1)
KNOWN_CLIENTS = frozenset(name for _part, name in cloudpaths._CLIENTS + cloudpaths._NAME_HINTS)
HOW_HUMAN = ("dialog", "terminal", "screen")

_BACKUP_DONE = {}


class CloudQuestion(Exception):
    """Запуск не начат: нужен ответ человека. question — что спросить (в text пути нет, он в folder_path)."""

    def __init__(self, question):
        super().__init__(question["text"])
        self.question = question


class CloudRefusal(Exception):
    """Запуск не начат: в этом месте документы записи не пишутся (сетевой диск)."""


def folder_of(audio_path):
    """Папка с аудио без разрешения ссылок: сетевой путь распознаётся до обращения к серверу (O268-1)."""
    return Path(os.path.abspath(Path(audio_path).expanduser())).parent


def documents_folder(audio_path):
    """Папка, где worker.py создаст `<имя>.rus-transcriber`: папка аудиофайла после разрешения ссылок (как в worker:
    Path(...).expanduser().resolve()); не разрешилось — папка по переданному имени."""
    try:
        return Path(audio_path).expanduser().resolve().parent
    except (OSError, RuntimeError):
        return folder_of(audio_path)


def _windows():
    return os.name == "nt"


def folder_key(folder):
    return os.path.normcase(str(folder))


def client_key(client, account):
    """Ключ ответа «для всех папок»: клиент и хэш учётной записи (номер учётной записи в базу не попадает)."""
    name = (client or "").strip().casefold()
    digest = hashlib.sha256(f"{name}!{(account or '').strip().casefold()}".encode("utf-8")).hexdigest()[:16]
    return f"{name}#{digest}"


def client_label(client, account):
    """Как назвать облако человеку: клиент и учётная запись (OneDrive — личная или рабочая, у других — без номера).

    В реестре учётная запись OneDrive идёт с идентификатором корня: «Personal|<32 hex>», «Business1|<32 hex>». В
    подпись (вопрос — окно, экран, ответ ИИ-агенту; колонка client в базе) идёт только слот до «|», рабочий — лишь
    в виде BusinessN; идентификатор остаётся только в хэше ключа (О276-5)."""
    slot = (account or "").split("|")[0].strip()
    if client == "OneDrive":
        if slot.casefold() == "personal":
            return "OneDrive (личная учётная запись)"
        if re.fullmatch(r"business\d{1,3}", slot, re.IGNORECASE):
            return f"OneDrive (рабочая учётная запись {slot})"
        if slot.casefold().startswith("business"):
            return "OneDrive (рабочая учётная запись)"
    return f"{client} (только эта учётная запись)"


def _where(info, client):
    if info.get("basis") == "name":
        return (f"в папке, которая по имени похожа на облачную ({client}); если эта папка не синхронизируется, "
                "можно ответить «да»")
    return f"в облачной папке {client}" if client else "в облачной папке (клиент облака не опознан)"


def check(store, audio_path):
    """Что нужно до запуска записи audio_path.

    {"state": "ok"} — можно (папка не облачная или ответ уже есть); {"state": "ok", "warning": текст} — можно, но
    проверка папки неполная; {"state": "ask", ...} — нужен ответ человека; сетевой диск — CloudRefusal."""
    given = folder_of(audio_path)
    info = cloudpaths.classify(given)
    if info.get("kind") == cloudpaths.NETWORK:
        raise CloudRefusal(_NETWORK_TEXT)
    folder = documents_folder(audio_path)
    if folder_key(folder) != folder_key(given):     # аудио — ссылка: решает место документов, не место ссылки (T276-4)
        info = cloudpaths.classify(folder)
    kind = info.get("kind")
    if kind == cloudpaths.NETWORK:
        raise CloudRefusal(_NETWORK_TEXT)
    if kind == cloudpaths.UNKNOWN:
        # на Windows «неизвестно» — всегда сбой проверки (частичный или общий): молча не пропускаем (T276-5);
        # вне Windows признаков облака пока нет — без шума
        if info.get("basis") or _windows():
            return {"state": "ok", "warning": "Не удалось до конца проверить, не облачная ли папка с записью: "
                                              "если она синхронизируется, документы записи рядом с аудио тоже "
                                              "выгрузятся в облако."}
        return {"state": "ok"}
    if kind != cloudpaths.CLOUD:
        return {"state": "ok"}
    client = info.get("client") or ""
    if client not in KNOWN_CLIENTS:      # не опознан — ответ только для этой папки (T276b-1)
        client = ""
    account = info.get("account") or ""
    ckey = ""
    if client and account and info.get("basis") != "name":
        # «для всех папок» — только одной учётной записи клиента; не определилась или признак по имени — нет (О276-1, -2)
        ckey = client_key(client, account)
        client = client_label(client, account)
    fkey = folder_key(folder)            # настоящая папка: та же папка через ссылку получает тот же ответ
    if store.cloud_decision("folder", fkey) is not None:
        return {"state": "ok"}
    if ckey and store.cloud_decision("client", ckey) is not None:
        return {"state": "ok"}
    scopes = ["folder", "client"] if ckey else ["folder"]
    text = (f"Запись лежит {_where(info, client)}. Документы записи (стенограмма, конспект) программа кладёт рядом с аудио, "
            "в подпапку «<имя записи>.rus-transcriber», и клиент синхронизации выгрузит их в облако. Нужен ответ "
            "человека: класть документы рядом — для этой папки"
            + (f" или для всех папок {client}" if ckey else "")
            + " — или не запускать (перенесите запись в локальную папку вне облака и запустите оттуда). "
            "Режима «без файлов рядом» пока нет.")
    return {"state": "ask", "client": client, "client_key": ckey, "basis": info.get("basis") or "", "folder": fkey,
            "folder_path": str(folder), "scopes": scopes, "text": text}


_NETWORK_TEXT = ("Запись лежит на сетевом диске: документы записи там не пишутся, обработка не запущена. "
                 "Скопируйте запись на локальный диск и запустите оттуда.")


def require(store, audio_path, answer=None):
    """Проверка перед запуском. answer — {"scope": "folder"|"client", "how": "dialog"|"terminal"|"screen"|"off",
    "folder": ключ папки из вопроса}: ответ, полученный слоем управления от человека (или режим off). Без нужного
    ответа или с ответом о другой папке — CloudQuestion.

    Возвращает (warnings, allowed): allowed — ключ папки документов, если запуск разрешён ответом при этом вызове
    (записанным или в режиме off без записи), иначе None; worker сверяет его со своей папкой."""
    state = check(store, audio_path)
    if state["state"] == "ok":
        return ([state["warning"]] if state.get("warning") else []), None
    if not answer:
        raise CloudQuestion(state)
    scope, how = answer.get("scope"), answer.get("how")
    if scope not in state["scopes"] or answer.get("folder") != state["folder"]:
        raise CloudQuestion(state)       # ответ не на этот вопрос: папка документов другая или не названа
    if how == "off":
        return ["Ответ о документах в облачной папке не записан: подтверждения выключены (confirm_mode=off), это "
                "не слово человека; при следующем запуске вопрос повторится."], state["folder"]
    if how not in HOW_HUMAN:
        raise CloudQuestion(state)
    ensure_table(store)
    key = state["folder"] if scope == "folder" else state["client_key"]
    store.record_cloud_decision(scope, key, state["client"], state["basis"], how)
    return [], state["folder"]


def prepare_folder(store, audio_path, out_dir, cloud_allowed=None):
    """worker.py до создания `<имя>.rus-transcriber`: папка создаётся только после проверок, которые её примут.

    Облачная папка — с ответом человека или разрешением запуска (cloud_allowed: ключ папки, для которой ответ дан
    при запуске, в том числе при confirm_mode=off; действует только для этой же папки документов); место —
    локальный диск без запрещённых ссылок (documents.checked_root папки с аудио). Отказ — RuntimeError по-русски,
    папка не создана."""
    import documents
    if not cloud_allowed or cloud_allowed != folder_key(Path(out_dir).parent):
        try:
            require(store, audio_path)
        except CloudQuestion as ex:
            raise RuntimeError("Документы записи не созданы: " + str(ex)) from None
        except CloudRefusal as ex:
            raise RuntimeError(str(ex)) from None
    try:
        documents.checked_root(Path(audio_path).parent)
    except ValueError as ex:
        raise RuntimeError("Папку документов рядом с записью создать нельзя: это место программа не принимает "
                           f"({ex}). Скопируйте запись в локальную папку.") from None
    Path(out_dir).mkdir(exist_ok=True)


def summary_lines(question, scope):
    """Что видит человек в окне подтверждения или в терминале: с путём папки, о которой спрошено (T276-3)."""
    client = question.get("client")
    target = (f"во всех папках {client}" if scope == "client" else "в этой папке с аудио")
    return [question["text"], "", "Папка с аудио: " + str(question.get("folder_path") or question.get("folder")), "",
            f"Ответ «да»: класть документы записей рядом с аудио {target}; ответ запомнится, вопрос больше не "
            "появится. «Нет» — обработка не запускается, ничего не записывается."]


def ensure_table(store):
    """Таблица ответов в базе до БД-8б: резерв базы в db-backups, потом пустая таблица (образец ensure_hypotheses).

    Ничего не переносит, не переписывает и не удаляет. Резерв не удался — исключение без создания таблицы: ответ не
    записан, запуск не начат. Резерв удался, а таблица не создалась — следующий вызов только создаёт таблицу."""
    if store.has_cloud_decisions():
        return
    import recordings
    key = recordings._review_events_key(store)
    done = _BACKUP_DONE.get(key)
    if done is None or not done.is_file():
        folder = recordings.review_events_backup_dir(store)
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = folder / f"state-before-cloud-decisions-{stamp}.sqlite3"
        if target.exists():
            target = folder / f"state-before-cloud-decisions-{stamp}-{uuid.uuid4().hex[:8]}.sqlite3"
        store.backup(target, allow_damaged_copies=True)
        _BACKUP_DONE[key] = target
        print("[cloud-decisions] перед таблицей ответов сделан резерв базы (db-backups)", file=sys.stderr, flush=True)
    store.create_cloud_decisions_table()
