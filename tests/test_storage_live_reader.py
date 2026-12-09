"""БД-2 (S-1, О-3): читатель живой базы видит записанное другим соединением после своего открытия.

Прежде open_store_readonly на закрытой базе без -wal/-shm открывал её с immutable=1: SQLite считает такой файл
неизменным, и читатель после чужой записи видел прежнее состояние (опыт А — писатель держит соединение, данные в
-wal; опыт Б — писатель записал и закрылся, журнал перенесён в основной файл). Здесь оба опыта детерминированно в
одном процессе: второе соединение пишет между открытием читателя и его запросом. На прежнем коде тесты опытов
падают (читатель видит 1 пользователя вместо 4). Тесты не опираются на отказ Windows переименовать открытый файл.

Снимок (open_snapshot_readonly, validate_copy по умолчанию) — для файлов, которые никто не пишет, — по-прежнему
следов не оставляет. Все базы синтетические, во временной папке.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import core
import db_record  # noqa: E402
import core_screen
import paths
import recordings
import review_pack
import storage


def names(directory):
    return sorted(p.name for p in Path(directory).iterdir())


def add_users(path, count, *, keep_open=False):
    """Другое соединение записывает count пользователей (каждый — отдельная транзакция, поле 64 КБ, чтобы
    записи занимали много страниц, как в опытах 28.11.2026)."""
    writer = storage.open_store(path)
    for _ in range(count):
        writer.db.execute("BEGIN IMMEDIATE")
        writer.db.execute("INSERT INTO local_users VALUES (?, ?, 't', 't')", (str(uuid.uuid4()), "x" * 65536))
        writer.db.execute("COMMIT")
    if keep_open:
        return writer
    writer.close()
    return None


def users(store):
    return store.db.execute("SELECT count(*) FROM local_users").fetchone()[0]


def digest_set(directory, *only):
    """Хэши файлов базы в папке (state.sqlite3*); only — только названные (нет файла — None)."""
    found = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(directory).iterdir()
             if p.is_file() and p.name.startswith("state.sqlite3")}
    return {name: found.get(name) for name in only} if only else found


def count_in_copy(path, base):
    """Сколько пользователей видит байтовая копия одного основного файла (без -wal)."""
    copy = Path(base) / ("copy-" + uuid.uuid4().hex) / "state.sqlite3"
    copy.parent.mkdir()
    copy.write_bytes(Path(path).read_bytes())
    store = storage.open_snapshot_readonly(copy)
    try:
        return users(store)
    finally:
        store.close()


def make_crash_journal(path, base):
    """Пара «основной файл + непустой -wal после сбоя» в отдельной папке (как в тесте №215)."""
    source = Path(base) / ("src-" + uuid.uuid4().hex)
    source.mkdir()
    shutil.copyfile(path, source / "state.sqlite3")
    db = sqlite3.connect(source / "state.sqlite3", isolation_level=None)
    try:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE synthetic_note(x)")
        db.execute("INSERT INTO synthetic_note VALUES (1)")
        crash = Path(base) / ("crash-" + uuid.uuid4().hex)
        crash.mkdir()
        shutil.copyfile(source / "state.sqlite3", crash / "state.sqlite3")
        shutil.copyfile(source / "state.sqlite3-wal", crash / "state.sqlite3-wal")
    finally:
        db.close()
    return crash


class LiveReaderExperiments(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="live-reader-", dir=os.environ.get("TEMP"))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.path = self.base / "state.sqlite3"
        storage.initialize(self.path, initial_display_name="Тест").close()
        self.assertEqual(names(self.base), ["state.sqlite3"])      # закрытая база без служебных файлов

    def test_a_writer_keeps_connection_reader_sees_wal(self):
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(users(reader), 1)
            writer = add_users(self.path, 3, keep_open=True)
            try:
                self.assertEqual(users(reader), 4, "читатель не видит подтверждённое в -wal (immutable)")
            finally:
                writer.close()
            self.assertEqual(users(reader), 4)
        finally:
            reader.close()

    def test_b_writer_writes_and_closes_reader_sees_checkpointed_data(self):
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(users(reader), 1)
            add_users(self.path, 3)
            self.assertEqual(users(reader), 4, "читатель видит прежнее состояние после чужой записи")
            self.assertEqual(users(reader), 4)                 # соседний запрос — без ошибки и то же
            self.assertEqual(reader.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            reader.close()

    def test_live_reader_is_plain_readonly_and_rejects_writes(self):
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(reader.db.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                reader.db.execute("UPDATE restore_guard SET locked=1 WHERE id=1")
        finally:
            reader.close()
        db = storage._connect_live_readonly(self.path)          # и без Store (validate_copy(live=True)) — запрет записи
        try:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO local_users VALUES ('x', 'x', 't', 't')")
        finally:
            db.close()

    def test_live_reader_traces_are_removed_by_next_writer(self):
        # цена mode=ro (опыт Г): на закрытой базе остаются -wal (0 байт) и -shm; основной файл не меняется
        before = self.path.read_bytes()
        storage.open_store_readonly(self.path).close()
        self.assertEqual(self.path.read_bytes(), before)
        left = names(self.base)
        self.assertTrue(set(left) <= {"state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"}, left)
        wal = self.base / "state.sqlite3-wal"
        if wal.exists():
            self.assertEqual(wal.stat().st_size, 0)
        storage.open_store(self.path).close()                  # следующее закрытие соединения на запись
        self.assertEqual(names(self.base), ["state.sqlite3"])

    def test_writer_closing_while_reader_open_moves_journal_into_file(self):
        """S267-1: писатель закрылся, пока читатель открыт, — SQLite при закрытии не последнего соединения журнал не
        переносит, а читатель mode=ro не может; подтверждённое оставалось только в -wal, и байтовая копия одного
        state.sqlite3 его теряла. Теперь журнал переносит сам писатель (Store.close), читатель основной файл и -wal
        не меняет."""
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(users(reader), 1)
            add_users(self.path, 3)
            self.assertEqual(count_in_copy(self.path, self.base), 4)    # копия одного основного файла — всё
            self.assertEqual(users(reader), 4)
            before = digest_set(self.base, "state.sqlite3", "state.sqlite3-wal")
        finally:
            reader.close()
        self.assertEqual(digest_set(self.base, "state.sqlite3", "state.sqlite3-wal"), before)
        self.assertEqual(count_in_copy(self.path, self.base), 4)

    def test_t275_1_journal_appearing_after_wal_check_is_not_moved(self):
        """T275-1: прежде режим выбирался по размеру -wal (нет — mode=rw), и журнал после сбоя, появившийся между
        проверкой и открытием, читатель на запись, закрываясь последним, переносил в основной файл. Теперь читатель
        всегда mode=ro: ни основной файл, ни -wal не меняются (требование №215)."""
        crash = make_crash_journal(self.path, self.base)
        live = self.base / "live"
        live.mkdir()
        target = live / "state.sqlite3"
        shutil.copyfile(crash / "state.sqlite3", target)
        real = storage._connect
        modes = []

        def racing(path, mode):
            modes.append(mode)
            shutil.copyfile(crash / "state.sqlite3-wal", live / "state.sqlite3-wal")   # «сбой» в окне
            return real(path, mode)

        with mock.patch.object(storage, "_connect", racing):
            db = storage._connect_live_readonly(target)
        before = digest_set(live, "state.sqlite3", "state.sqlite3-wal")
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM synthetic_note").fetchone()[0], 1)
        finally:
            db.close()
        self.assertEqual(modes, ["ro"])
        self.assertGreater((live / "state.sqlite3-wal").stat().st_size, 0)
        self.assertEqual(digest_set(live, "state.sqlite3", "state.sqlite3-wal"), before)

    def test_t275_1_writer_crash_while_reader_open_journal_is_kept(self):
        """T275-1 без подмены: читатель открыт, другой процесс пишет и обрывается без закрытия; читатель, закрываясь
        последним, журнал после сбоя не переносит — основной файл и -wal прежние, данные в -wal целы."""
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(users(reader), 1)
            code = ("import sqlite3, os, sys, uuid\n"
                    "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
                    "db.execute('PRAGMA wal_autocheckpoint=0')\n"
                    "for _ in range(3):\n"
                    "    db.execute('INSERT INTO local_users VALUES (?, ?, ?, ?)', (str(uuid.uuid4()), 'x' * 65536, 't', 't'))\n"
                    "os._exit(1)\n")
            self.assertEqual(subprocess.run([sys.executable, "-c", code, str(self.path)]).returncode, 1)
            self.assertGreater((self.base / "state.sqlite3-wal").stat().st_size, 0)
            before = digest_set(self.base, "state.sqlite3", "state.sqlite3-wal")
            self.assertEqual(users(reader), 4)
        finally:
            reader.close()
        self.assertEqual(digest_set(self.base, "state.sqlite3", "state.sqlite3-wal"), before)
        storage.open_store(self.path).close()                  # программа при открытии на запись доводит журнал
        self.assertEqual(names(self.base), ["state.sqlite3"])
        self.assertEqual(count_in_copy(self.path, self.base), 4)

    def test_t275_3_reader_order_does_not_leave_data_only_in_journal(self):
        """T275-3: первый читатель открыт на закрытой базе, писатель пишет, второй читатель открыт при непустом
        -wal; писатель и первый закрываются, второй — последним. Прежде копия одного основного файла видела 1 из 4."""
        r1 = storage.open_store_readonly(self.path)
        self.addCleanup(r1.close)
        self.assertEqual(users(r1), 1)
        writer = add_users(self.path, 3, keep_open=True)
        r2 = storage.open_store_readonly(self.path)
        self.addCleanup(r2.close)
        self.assertEqual(users(r2), 4)
        writer.close()
        r1.close()
        before = digest_set(self.base, "state.sqlite3", "state.sqlite3-wal")
        r2.close()
        self.assertEqual(digest_set(self.base, "state.sqlite3", "state.sqlite3-wal"), before)
        self.assertEqual(count_in_copy(self.path, self.base), 4)
        # читатель, открытый при уже непустом -wal и закрывшийся после писателя, — то же
        writer = add_users(self.path, 2, keep_open=True)
        reader = storage.open_store_readonly(self.path)
        self.addCleanup(reader.close)
        self.assertEqual(users(reader), 6)
        writer.close()
        reader.close()
        self.assertEqual(count_in_copy(self.path, self.base), 6)

    def test_reader_inside_read_transaction_keeps_newer_pages_in_journal(self):
        """Остаток S267-1: пока у читателя открыта транзакция чтения, перенос (PASSIVE) не трогает страницы новее
        её снимка — они остаются в -wal до следующего закрытия писателя. Закрытие писателя при этом не ждёт и не
        падает."""
        reader = storage.open_store_readonly(self.path)
        self.addCleanup(reader.close)
        reader.db.execute("BEGIN")
        self.assertEqual(users(reader), 1)
        add_users(self.path, 3)
        self.assertEqual(count_in_copy(self.path, self.base), 1)
        reader.db.execute("ROLLBACK")
        storage.open_store(self.path).close()                  # следующее закрытие писателя переносит остальное
        self.assertEqual(count_in_copy(self.path, self.base), 4)
        reader.close()

    def test_writer_close_inside_transaction_still_closes(self):
        writer = storage.open_store(self.path)
        writer.db.execute("BEGIN IMMEDIATE")
        writer.db.execute("INSERT INTO local_users VALUES ('x', 'x', 't', 't')")
        writer.close()                                         # незавершённая транзакция откатывается, перенос пропущен
        reader = storage.open_store_readonly(self.path)
        try:
            self.assertEqual(users(reader), 1)
        finally:
            reader.close()

    def test_immutable_snapshot_touches_nothing_and_says_journal_ignored(self):
        """open_immutable_snapshot (источник Лаборатории): ни на закрытой базе, ни при открытом писателе рядом ничего
        не создаётся и не меняется; непустой -wal не читается, и это сказано признаком journal_ignored."""
        store = storage.open_immutable_snapshot(self.path)
        try:
            self.assertEqual((users(store), store.journal_ignored), (1, False))
            self.assertEqual(store.db.execute("PRAGMA query_only").fetchone()[0], 1)
        finally:
            store.close()
        self.assertEqual(names(self.base), ["state.sqlite3"])
        writer = add_users(self.path, 3, keep_open=True)
        self.addCleanup(writer.close)
        before = digest_set(self.base)
        self.assertIn("state.sqlite3-shm", before)
        store = storage.open_immutable_snapshot(self.path)
        try:
            self.assertEqual((users(store), store.journal_ignored), (1, True))     # журнал не учтён — и это сказано
        finally:
            store.close()
        self.assertEqual(digest_set(self.base), before)                          # -wal и -shm не тронуты

    def test_snapshot_reader_leaves_no_traces(self):
        store = storage.open_snapshot_readonly(self.path)
        try:
            self.assertEqual(users(store), 1)
            self.assertEqual(store.db.execute("PRAGMA query_only").fetchone()[0], 1)
        finally:
            store.close()
        storage.validate_copy(self.path)                     # по умолчанию — снимок
        storage.validate_copy(self.path, live=False)
        self.assertEqual(names(self.base), ["state.sqlite3"])

    def test_snapshot_reader_with_journal_still_reads_it(self):
        # снимок с -wal рядом (не наш случай, но страховка): immutable=1 не годится, читается обычным mode=ro
        writer = add_users(self.path, 3, keep_open=True)
        try:
            store = storage.open_snapshot_readonly(self.path)
            try:
                self.assertEqual(users(store), 4)
            finally:
                store.close()
        finally:
            writer.close()

    def test_validate_copy_live_sees_data_of_open_writer(self):
        writer = storage.open_store(self.path)
        try:
            writer.db.execute("UPDATE local_users SET display_name='ИЗМЕНЕНО'")
            reader_check = storage.validate_copy(self.path, live=True)
            self.assertEqual(reader_check["integrity"], "ok")
            store = storage.open_store_readonly(self.path)
            try:
                self.assertEqual(store.db.execute("SELECT display_name FROM local_users").fetchone()[0], "ИЗМЕНЕНО")
            finally:
                store.close()
        finally:
            writer.close()


class LiveReaderUpperLevel(unittest.TestCase):
    """Экран и проверка версий карточек: чужая запись между открытием читателя и его запросами видна."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="live-screen-", dir=os.environ.get("TEMP")))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.db = self.base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = storage.initialize(self.db, initial_display_name="Тест")
        self.first = self.make_recording(self.store, "Первая.wav")
        self.store.close()
        self.assertEqual(names(self.base), sorted(["state.sqlite3", "Записи"]))     # база закрыта, следов нет

    def make_recording(self, store, name):
        source = self.base / "Записи" / name
        source.parent.mkdir(exist_ok=True)
        source.write_bytes(b"synthetic")
        layout = recordings.document_layout(source, "")
        layout["root"].mkdir()
        root_id, doc_paths = recordings.prepare_new_layout(store, layout["root"], layout["paths"])
        ident = str(uuid.uuid4())
        data = {"file": str(source), "duration": "00:00:02", "speakers": ["Спикер 1"], "quality": {},
                "review": [], "review_done": False,
                "segments": [{"start": 0, "end": 2, "speaker": "Спикер 1",
                              "words": [{"w": "слово", "s": 0, "e": 1}, {"w": "второе", "s": 1, "e": 2}]}]}
        recordings.commit_worker_result(
            store, db_record.with_place_uids(data), source, root_id, recordings.operation_context(store, "model"), recording_id=ident,
            operation_id=str(uuid.uuid4()), generated_at="2026-01-01T00:00:00Z", document_paths=doc_paths)
        recordings.materialize_recording(store, ident)
        return ident

    def change_text(self, store, ident):
        current = store.get_current(ident)
        transcript = current["transcript"]["payload"]
        transcript["segments"][0]["words"][1]["w"] = "исправлено"
        binding = recordings.document_binding(store, ident)
        store.commit_change_with_document(
            ident, {"source_revision": current["transcript"]["revision"],
                    "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(store, "human"),
            transcript=transcript, review=current["review"]["payload"], root_id=binding["root_id"],
            generated_at="2026-01-01T00:02:00Z")

    def write_after_reader_opens(self, action):
        """Подменить recordings.open_store: открыть первого читателя как обычно, затем другое соединение пишет и
        держит соединение до конца теста (опыт А: подтверждённое лежит только в -wal), и только потом вызывающий
        выполняет запросы. Прежний читатель immutable=1 -wal не читал вовсе, поэтому видел прежнее состояние
        независимо от того, какие страницы успел прочитать до записи."""
        real = recordings.open_store
        writers = []

        def opened(path=None, readonly=False):
            store = real(path, readonly=readonly)
            if readonly and not writers:
                writer = real(path)
                writers.append(writer)
                self.addCleanup(writer.close)
                action(writer)
            return store
        return mock.patch.object(recordings, "open_store", side_effect=opened)

    def test_recording_list_sees_recording_added_by_another_connection(self):
        with self.write_after_reader_opens(lambda writer: self.make_recording(writer, "Вторая.wav")):
            listed = core_screen.recording_list()
        self.assertEqual(listed["total"], 2)
        self.assertEqual(sorted(item["name"] for item in listed["items"]), ["Вторая.wav", "Первая.wav"])

    def test_recording_view_sees_new_text_revision(self):
        with self.write_after_reader_opens(lambda writer: self.change_text(writer, self.first)):
            view = core_screen.recording_view(self.first)
        self.assertEqual(view["recording"]["source_revision"], 2)

    def test_transcript_revisions_see_new_revision(self):
        store = storage.open_store(self.db)
        try:
            binding = recordings.document_binding(store, self.first)
        finally:
            store.close()
        json_path = Path(binding["root"]) / binding["paths"]["json"]
        with self.write_after_reader_opens(lambda writer: self.change_text(writer, self.first)):
            revisions = review_pack.transcript_revisions(json_path)
        self.assertEqual(revisions, {1, 2})

    def test_backup_inspection_stays_a_snapshot_without_traces(self):
        store = storage.open_store(self.db)
        try:
            store.backup(self.base / "backup.sqlite3")
        finally:
            store.close()
        before = names(self.base)
        info = core.inspect_backup(self.base / "backup.sqlite3")
        self.assertEqual(info["recordings"], 1)
        core.inspect_backup(self.base / "backup.sqlite3")      # повторное открытие резерва — тоже без следов
        self.assertEqual(names(self.base), before)
        self.assertNotIn("backup.sqlite3-shm", before)

    def test_working_database_given_as_backup_is_read_live(self):
        with mock.patch.object(storage, "open_snapshot_readonly",
                               side_effect=AssertionError("рабочая база прочитана как снимок")):
            info = core.inspect_backup(self.db)
        self.assertEqual(info["recordings"], 1)
        self.assertFalse(info["restore_guard_locked"])

    def second_name(self):
        link = self.base / ("state.sqlite3.incomplete-" + uuid.uuid4().hex)
        try:
            os.link(self.db, link)
        except OSError as ex:
            self.skipTest(f"жёсткую ссылку здесь не создать: {ex}")
        return link

    def test_second_name_of_working_database_is_not_opened(self):
        """T267-1: через второе имя SQLite не видит журнал программы (читал бы прежнее) и заводит второй журнал
        того же файла. Просмотр «резерва» и восстановление из него — отказ, файл не открывается."""
        link = self.second_name()
        writer = add_users(self.db, 3, keep_open=True)       # программа пишет и держит соединение: данные в -wal
        self.addCleanup(writer.close)
        before = names(self.base)
        with mock.patch.object(storage, "_connect", side_effect=AssertionError("второе имя открыто SQLite")):
            with self.assertRaisesRegex(core.CoreError, "второе имя рабочей базы"):
                core.inspect_backup(link)
            with self.assertRaisesRegex(core.CoreError, "второе имя рабочей базы"):
                core.restore_from_backup(link, self.base / "другая.sqlite3", {"root": str(self.base)}, "user")
        self.assertEqual(names(self.base), before)
        self.assertNotIn(link.name + "-wal", before)

    def test_working_database_under_its_own_name_is_still_read(self):
        """Рабочая база под своим именем (в Windows — в любом регистре) читается живым чтением, не отказ."""
        writer = add_users(self.db, 3, keep_open=True)
        self.addCleanup(writer.close)
        given = self.db.with_name(self.db.name.upper()) if os.name == "nt" else self.db
        self.assertEqual(len(core.inspect_backup(given)["users"]), 4)

    def test_recording_view_reads_header_and_text_of_one_revision(self):
        """T267-3: новая ревизия, сохранённая между сводкой и текстом, не даёт ответ из двух состояний."""
        real = recordings.load_recording
        calls = []

        def write_first(store, recording_id):
            if not calls:
                writer = storage.open_store(self.db)
                try:
                    self.change_text(writer, recording_id)
                finally:
                    writer.close()
            calls.append(1)
            return real(store, recording_id)
        with mock.patch.object(recordings, "load_recording", side_effect=write_first):
            view = core_screen.recording_view(self.first)
        self.assertEqual(len(calls), 2)                     # первая пара не совпала — прочитано заново
        self.assertEqual((view["recording"]["source_revision"], view["data"]["source_revision"]), (2, 2))
        self.assertEqual(view["recording"]["review_revision"], view["data"]["review_revision"])

        def write_always(store, recording_id):
            writer = storage.open_store(self.db)
            try:
                self.change_text(writer, recording_id)
            finally:
                writer.close()
            return real(store, recording_id)
        with mock.patch.object(recordings, "load_recording", side_effect=write_always):
            with self.assertRaisesRegex(core.CoreError, "сейчас меняется"):
                core_screen.recording_view(self.first)


    def test_recording_view_text_and_document_are_of_one_state(self):
        """T275-6: новая ревизия и новая привязка документа, сохранённые после чтения текста, но до чтения
        привязки, не дают ответ «текст прежний, документ новый»."""
        real = recordings.document_binding
        calls = []

        def write_before_binding(store, recording_id):
            if not calls and store.db.execute("PRAGMA query_only").fetchone()[0]:
                writer = storage.open_store(self.db)
                try:
                    self.change_text(writer, recording_id)
                finally:
                    writer.close()
                calls.append(1)
            return real(store, recording_id)
        with mock.patch.object(recordings, "document_binding", side_effect=write_before_binding):
            view = core_screen.recording_view(self.first)
        self.assertEqual(calls, [1])
        store = storage.open_store_readonly(self.db)
        try:
            latest = recordings.document_binding(store, self.first)["document_revision"]
        finally:
            store.close()
        self.assertEqual((view["recording"]["source_revision"], view["data"]["source_revision"]), (2, 2))
        self.assertEqual(view["data"]["document_revision"], latest)
        self.assertEqual(view["data"]["segments"][0]["words"][1]["w"], "исправлено")

    def test_failed_comparison_with_working_database_refuses_without_opening(self):
        """T275-8: сравнение с рабочей базой не удалось (ошибка доступа) — отказ, файл не открывается как снимок."""
        store = storage.open_store(self.db)
        try:
            store.backup(self.base / "backup.sqlite3")
        finally:
            store.close()
        import core_conflicts
        backup = self.base / "backup.sqlite3"
        # T275b-1: «нет файла» при сравнении (компонент пути временно недоступен) — тоже отказ, а не «другой файл»
        for error in (PermissionError("synthetic"), FileNotFoundError("synthetic")):
            with mock.patch.object(core_conflicts.os.path, "samefile", side_effect=error), \
                    mock.patch.object(storage, "_connect", side_effect=AssertionError("файл открыт SQLite")):
                with self.assertRaisesRegex(core.CoreError, "Не удалось проверить, не второе ли"):
                    core.inspect_backup(backup)
                with self.assertRaisesRegex(core.CoreError, "Не удалось проверить, не второе ли"):
                    core_conflicts.restore_from_backup(backup, self.base / "куда.sqlite3", {"x": str(self.base)}, "u")
        with mock.patch.object(storage, "_connect", side_effect=AssertionError("файл открыт SQLite")):
            with self.assertRaisesRegex(core.CoreError, "Не удалось проверить, не второе ли"):
                core.inspect_backup(self.base / "нет такого.sqlite3")
        self.assertEqual(core.inspect_backup(backup)["recordings"], 1)
        # рабочей базы нет — второго имени у неё нет: резерв читается
        with mock.patch.object(paths, "STATE_DB", self.base / "нет базы.sqlite3"):
            self.assertEqual(core.inspect_backup(backup)["recordings"], 1)
        self.assertFalse((self.base / "куда.sqlite3").exists())



    def test_live_validation_uses_one_snapshot(self):
        """Б29-2: событие, подтверждённое другим соединением между запросами проверки, не даёт ложного отказа."""
        class Proxy:
            def __init__(self, inner):
                self._inner, self.done = inner, False

            def execute(self, sql, *args):
                if not self.done and "SELECT count(*) FROM review_events" in sql:
                    self.done = True
                    writer = storage.open_store(self_db)
                    try:
                        writer.append_review_event(self_first, {"kind": "listen", "synthetic": True}, str(uuid.uuid4()),
                                                   recordings.operation_context(writer, "human"))
                    finally:
                        writer.close()
                return self._inner.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._inner, name)
        self_db, self_first = self.db, self.first
        real = storage._connect_live_readonly
        with mock.patch.object(storage, "_connect_live_readonly", lambda path: Proxy(real(path))):
            self.assertEqual(storage.validate_copy(self.db, live=True)["integrity"], "ok")

    def test_live_validation_closes_connection_when_snapshot_fails(self):
        """T279-2: отказ при открытии снимка не оставляет соединение открытым."""
        closed = []

        class Failing:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args):
                if sql == "BEGIN":
                    raise sqlite3.OperationalError("synthetic")
                return self._inner.execute(sql, *args)

            def close(self):
                closed.append(True)
                self._inner.close()

            def __getattr__(self, name):
                return getattr(self._inner, name)
        real = storage._connect_live_readonly
        with mock.patch.object(storage, "_connect_live_readonly", lambda path: Failing(real(path))):
            with self.assertRaises(storage.StorageError):
                storage.validate_copy(self.db, live=True)
        self.assertEqual(closed, [True])


@unittest.skipUnless(os.name == "nt", "замена существующей базы при восстановлении пока только в Windows")
class RestoreAfterLiveReader(unittest.TestCase):
    """Пустые -wal и -shm у закрытой базы оставляют обрыв процесса и живое чтение (mode=ro).
    Восстановление поверх такой базы проходит, а поздний отказ называет их точно, не как «внесённый журнал»."""

    def setUp(self):
        import core_conflicts
        self.core_conflicts = core_conflicts
        self.base = Path(tempfile.mkdtemp(prefix="live-restore-", dir=os.environ.get("TEMP")))
        self.addCleanup(shutil.rmtree, self.base, True)
        for name in ("r1", "r2"):
            (self.base / name).mkdir()
        self.db = self.base / "state.sqlite3"
        store = storage.initialize(self.db, initial_display_name="Тест")
        try:
            store.register_root(self.base / "r1")
            self.user_id = store.current_identity()["user_id"]
            self.backup = self.base / "b1.sqlite3"
            store.backup(self.backup, allow_damaged_copies=True)
            self.root_id = store.db.execute("SELECT root_id FROM allowed_roots").fetchone()[0]
        finally:
            store.close()
        add_users(self.db, 2)
        storage.open_store_readonly(self.db).close()        # живой читатель оставил пустой -wal и -shm
        self.assertIn("state.sqlite3-shm", names(self.base))
        self.assertEqual((self.base / "state.sqlite3-wal").stat().st_size, 0)

    def restore(self):
        return core.restore_from_backup(self.backup, self.db, {self.root_id: str(self.base / "r2")}, self.user_id,
                                        replace=True)

    def test_restore_over_database_left_by_reader(self):
        result = self.restore()
        saved = Path(result["previous_saved_as"])
        store = storage.open_snapshot_readonly(saved)
        try:
            self.assertEqual(users(store), 3)                 # прежняя база целиком в before-restore
        finally:
            store.close()
        restored = storage.open_store_readonly(self.db)
        try:
            self.assertEqual(users(restored), 1)              # восстановлен ровно резерв
        finally:
            restored.close()

    def test_late_refusal_names_reader_traces_not_journal(self):
        with mock.patch.object(self.core_conflicts, "_publish", side_effect=OSError("synthetic failure")):
            with self.assertRaises(core.CoreError) as caught:
                self.restore()
        message = str(caught.exception)
        self.assertIn("убраны пустые служебные файлы -wal и -shm", message)
        self.assertNotIn("журнал прежней базы (-wal) внесён", message)
        store = storage.open_store_readonly(self.db)
        try:
            self.assertEqual(users(store), 3)                 # прежняя база на месте со всеми данными
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
