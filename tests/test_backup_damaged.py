"""Резерв базы при повреждённой копии конфликта: создаётся с предупреждением; другое повреждение — отказ."""
import asyncio
import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import confirm
import core
import documents
import rt
import server
import storage
import test_conflict_replace as fixtures

STAGES = ("open", "decided", "history")


class BackupCase(fixtures.ScreenCase):
    def case(self, scope, stage="open"):
        case = self.conflict(scope)
        if stage != "open":
            self.resolve_directly(case)
        if stage == "history":
            self.materialize(case.rec, scope)
        return case

    def damage(self, case, field="observed_bytes"):
        value = {"observed_bytes": b"damaged", "observed_size": len(case.saved) + 1,
                 "observed_hash": "0" * 64}[field]
        self.break_row(case.scope + "_conflicts", field, value, "conflict_id=?", (case.id,))

    def break_row(self, table, field, value, where="1", args=()):
        """Только синтетическая база теста: повреждение в обход защит."""
        triggers = [tuple(row) for row in self.store.db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,))]
        for name, _ in triggers:
            self.store.db.execute(f'DROP TRIGGER "{name}"')
        self.store.db.execute(f"UPDATE {table} SET {field}=? WHERE {where}", (value, *args))
        for _, sql in triggers:
            self.store.db.execute(sql)

    def destination(self):
        self.count += 1
        return self.base / f"backup-{self.count}.sqlite3"

    def backup(self):
        destination = self.destination()
        return destination, core.backup_store(destination)

    def named(self, report):
        return {(row["scope"], row["conflict_id"]) for row in report.get("damaged_copies", [])}

    def copies(self, database):
        db = sqlite3.connect(database)
        try:
            return {scope: sorted(db.execute(
                f"SELECT conflict_id, observed_bytes, observed_hash, observed_size FROM {scope}_conflicts").fetchall())
                for scope in fixtures.SCOPES}
        finally:
            db.close()

    def mapping(self):
        result = {}
        for (root_id,) in self.store.db.execute("SELECT root_id FROM allowed_roots").fetchall():
            self.count += 1
            result[root_id] = self.base / f"restored-docs-{self.count}"
            result[root_id].mkdir()
        return result


class BackupWarningTests(BackupCase):
    def test_every_kind_of_damaged_copy_is_named_and_source_is_untouched(self):
        damaged = set()
        for scope in fixtures.SCOPES:
            for stage in STAGES:
                for field in ("observed_bytes", "observed_size", "observed_hash"):
                    with self.subTest(scope=scope, stage=stage, field=field):
                        case = self.case(scope, stage)
                        self.damage(case, field)
                        damaged.add((scope, case.id))
                        before = self.copies(self.database)
                        destination, result = self.backup()
                        self.assertTrue(destination.is_file())
                        self.assertEqual(self.named(result["report"]), damaged)
                        self.assertIn(str(len(damaged)), result["warning"][0])
                        self.assertNotIn(case.relative, result["warning"][0], "первая строка идёт агенту: без путей")
                        listed = "\n".join(result["warning"][1:])
                        self.assertIn(case.id, listed)
                        self.assertIn(case.relative, listed)
                        self.assertEqual(self.copies(self.database), before, "рабочая база не меняется")
                        self.assertEqual(self.copies(destination), before, "копии попадают в резерв как есть")
                        self.assertFalse(list(self.base.glob(destination.name + ".incomplete-*")))

    def test_healthy_and_too_large_copies_give_the_previous_answer(self):
        for scope in fixtures.SCOPES:
            self.case(scope, "history")
        big = self.conflict("document", body=b"x" * (documents.MAX_CONFLICT_BYTES + 1))
        self.assertIsNone(big.saved)
        _, result = self.backup()
        self.assertEqual(set(result), {"destination", "report"})
        self.assertEqual(set(result["report"]), {"integrity", "foreign_keys", "schema_version", "inactive"})

    def test_strict_checks_stay_strict_by_default(self):
        for scope in fixtures.SCOPES:
            with self.subTest(scope=scope):
                case = self.case(scope, "history")
                self.damage(case)
                with self.assertRaisesRegex(storage.StorageError, "copy hash mismatch"):
                    storage.validate_copy(self.database)
                destination = self.destination()
                with self.assertRaisesRegex(storage.StorageError, "copy hash mismatch"):
                    self.store.backup(destination)
                self.assertFalse(destination.exists())
                self.break_row(scope + "_conflicts", "observed_bytes", case.saved, "conflict_id=?", (case.id,))


class AutoBackupDamagedTests(BackupCase):
    def test_auto_backup_with_damaged_copy_is_marked_and_reported(self):
        """T266-13: авторезерв базы с повреждённой копией правки — копия помечена, человек предупреждён."""
        import autobackup
        import dbguard
        from datetime import datetime, timezone
        case = self.case("document")
        self.damage(case)
        dbguard._forget_all()
        self.addCleanup(dbguard._forget_all)
        now = datetime.now(timezone.utc)
        result = autobackup.start_daily(now=now, tz=timezone.utc, background=False,
                                        config={"db_backup_auto": True, "db_backup_max_gb": 1.0})
        self.assertEqual(result["state"], "added", result)
        folder = autobackup.Folder(self.database)
        entry = folder.load_manifest()["copies"][-1]
        self.assertEqual(entry["damaged_copies"], 1)
        lines = autobackup.status_view(self.database)["lines"]
        self.assertTrue(any("повреждённые сохранённые правки (1)" in line for line in lines), lines)
        self.assertFalse(any(str(self.base) in line for line in lines), "без путей")


class OtherDamageTests(BackupCase):
    def other_damage(self, kind):
        case = self.case("document")
        self.case("conspect")
        if kind == "transcript":
            self.break_row("transcript_revisions", "payload_hash", "0" * 64)
        elif kind == "conspect":
            self.break_row("conspect_revisions", "md", b"damaged")
        elif kind == "queue":    # проверяется уже после копий конфликтов
            self.break_row("conspect_outbox", "expected_previous_hashes", '{"md":"x"}')
        elif kind == "document registry":
            self.break_row("file_locations", "canonical_path", str(self.base / "другое"),
                           "relative_path=?", (case.relative,))
        else:
            self.store.db.execute("PRAGMA foreign_keys=OFF")
            self.break_row("conspect_conflicts", "revision", 99)
            self.store.db.execute("PRAGMA foreign_keys=ON")
        return case

    def check(self, kind, with_copy):
        case = self.other_damage(kind)
        if with_copy:
            self.damage(case)
        destination = self.destination()
        with self.assertRaises(storage.StorageError):
            core.backup_store(destination)
        self.assertFalse(destination.exists())

    def test_transcript(self):
        self.check("transcript", False)

    def test_transcript_with_damaged_copy(self):
        self.check("transcript", True)

    def test_conspect(self):
        self.check("conspect", False)

    def test_conspect_with_damaged_copy(self):
        self.check("conspect", True)

    def test_queue(self):
        self.check("queue", False)

    def test_queue_with_damaged_copy(self):
        self.check("queue", True)

    def test_document_registry(self):
        self.check("document registry", False)

    def test_document_registry_with_damaged_copy(self):
        self.check("document registry", True)

    def test_foreign_key(self):
        self.check("foreign key", False)

    def test_foreign_key_with_damaged_copy(self):
        self.check("foreign key", True)


class RestoreWarningTests(BackupCase):
    def test_restore_and_next_backup_name_the_same_copies(self):
        damaged = set()
        for scope in fixtures.SCOPES:
            for stage in STAGES:
                case = self.case(scope, stage)
                self.damage(case)
                damaged.add((scope, case.id))
        backup, _ = self.backup()
        info = core.inspect_backup(backup)
        self.assertEqual(self.named(info), damaged)
        self.assertIn(str(len(damaged)), info["warning"][0])
        destination = self.base / "restored.sqlite3"
        result = core.restore_from_backup(backup, destination, self.mapping(), info["users"][0]["user_id"])
        self.assertEqual(self.named(result["validation"]), damaged)
        self.assertEqual(result["warning"][:len(info["warning"])], info["warning"])
        self.assertTrue(result["conspects"]["conflicts"])
        self.assertEqual(self.copies(destination), self.copies(backup))
        restored = storage.open_store(destination)
        try:
            again = restored.backup(self.destination(), allow_damaged_copies=True)
        finally:
            restored.close()
        self.assertEqual(self.named(again), damaged)

    def test_healthy_backup_has_nothing_to_warn_about(self):
        self.case("document", "history")
        backup, _ = self.backup()
        info = core.inspect_backup(backup)
        self.assertEqual((info["damaged_copies"], info["warning"]), ([], []))
        result = core.restore_from_backup(
            backup, self.base / "restored.sqlite3", self.mapping(), info["users"][0]["user_id"])
        self.assertNotIn("warning", result)
        self.assertNotIn("damaged_copies", result["validation"])

    def test_restore_never_replaces_the_only_intact_edit(self):
        """В новую папку заранее скопировали правку, а её копия в базе повреждена."""
        case = self.case("document", "history")
        self.damage(case)
        backup, _ = self.backup()
        mapping = self.mapping()
        edit = mapping[case.rec.root_id] / case.relative
        edit.parent.mkdir(parents=True, exist_ok=True)
        edit.write_bytes(case.saved)
        destination = self.base / "restored.sqlite3"
        user = core.inspect_backup(backup)["users"][0]["user_id"]
        with self.assertRaises(core.CoreError):
            core.restore_from_backup(backup, destination, mapping, user)
        self.assertEqual(hashlib.sha256(edit.read_bytes()).digest(), hashlib.sha256(case.saved).digest())
        self.assertFalse(destination.exists())


class WarningIsShownTests(BackupCase):
    def test_agent_gets_count_and_numbers_without_paths_or_content(self):
        case = self.case("document", "history")
        self.damage(case)
        destination = self.destination()
        with mock.patch.object(confirm, "require", return_value="dialog") as asked:
            raw = asyncio.run(server.backup_state(str(destination)))
        self.assertIn("повреждённые копии правок", "\n".join(asked.call_args.args[2]).casefold())
        answer = json.loads(raw)
        self.assertEqual(answer["report"]["damaged_copies"], {"count": 1, "conflict_ids": [case.id]})
        self.assertEqual(len(answer["warning"]), 1)
        self.assertTrue(destination.is_file())
        for private in (case.relative, case.rec.stem, case.rid):
            self.assertNotIn(private, raw)

    def test_agent_answer_without_damage_is_unchanged(self):
        self.case("document")
        with mock.patch.object(confirm, "require", return_value="dialog"):
            answer = json.loads(asyncio.run(server.backup_state(str(self.destination()))))
        self.assertEqual(set(answer), {"destination", "report"})
        self.assertNotIn("damaged_copies", answer["report"])

    def test_refused_window_creates_nothing(self):
        self.damage(self.case("document"))
        destination = self.destination()
        with mock.patch.object(confirm, "require", side_effect=confirm.NotConfirmed("нет")):
            asyncio.run(server.backup_state(str(destination)))
        self.assertFalse(destination.exists())

    def test_command_warns_after_creation(self):
        case = self.case("conspect", "history")
        self.damage(case)
        shown, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(errors):
            rt.main(["db-backup", str(self.destination())])
        self.assertIn("с предупреждением", shown.getvalue())
        self.assertIn(case.id, errors.getvalue())
        self.assertIn(case.relative, errors.getvalue())

    def test_cloud_destination_is_asked_before_creation_t268_1(self):
        cloud = "Внимание: Файл резерва базы лежит в облачной папке OneDrive: проверка."

        class Tty(io.StringIO):
            def isatty(self):
                return True

        for answer in (False, True):
            with self.subTest(answer=answer):
                destination = self.destination()
                errors = io.StringIO()
                with mock.patch.object(core, "backup_destination_check", return_value={"warning": [cloud], "blocked": False}), \
                        mock.patch.object(rt, "human_ok", return_value=answer) as asked, \
                        mock.patch("sys.stdin", Tty()), contextlib.redirect_stdout(Tty()), \
                        contextlib.redirect_stderr(errors):
                    code = rt.main(["db-backup", str(destination)])
                self.assertIn(cloud, asked.call_args.args[0], "вопрос называет причину")
                self.assertEqual(destination.exists(), answer, "без согласия копия не создаётся")
                if not answer:
                    self.assertEqual(code, 2)
                    self.assertIn("резерв не создан", errors.getvalue())

    def test_script_gets_cloud_warning_before_creation(self):
        cloud = "Внимание: Файл резерва базы лежит в облачной папке OneDrive: проверка."
        destination = self.destination()
        order = []
        real = core.backup_store

        def store(dest):
            order.append("backup")
            return real(dest)
        errors = io.StringIO()
        with mock.patch.object(core, "backup_destination_check", return_value={"warning": [cloud], "blocked": False}), \
                mock.patch.object(core, "backup_store", store), mock.patch.object(rt, "human_ok") as asked, \
                mock.patch.object(rt, "say", lambda m: (order.append("say"), errors.write(m))), \
                contextlib.redirect_stdout(io.StringIO()):
            rt.main(["db-backup", str(destination)])
        asked.assert_not_called()
        self.assertTrue(destination.exists(), "политика «Предупреждать»: скрипт резерв создаёт")
        self.assertEqual(order[0], "say", "предупреждение — до создания копии")
        self.assertIn(cloud, errors.getvalue())

    def test_screen_check_warns_without_creating_t268_1(self):
        cloud = "Внимание: Файл резерва базы лежит в облачной папке OneDrive: проверка."
        destination = self.destination()
        with mock.patch.object(core, "backup_destination_check", return_value={"warning": [cloud], "blocked": False}):
            answer = self.ok("POST", "api/backup/check", {"destination": str(destination)})
        self.assertEqual(answer, {"warning": [cloud], "blocked": False})
        self.assertFalse(destination.exists())
        with mock.patch.object(core, "backup_destination_check", return_value={"warning": [], "blocked": False}):
            self.assertEqual(self.ok("POST", "api/backup/check", {"destination": str(destination)}),
                             {"warning": [], "blocked": False})

    def test_screen_backup_itself_requires_acceptance_t272_2(self):
        # прямой запрос api/backup без api/backup/check: проверка на стороне сервера, не только на странице
        cloud = "Внимание: Файл резерва базы лежит в облачной папке OneDrive: проверка."
        destination = self.destination()
        with mock.patch("cloudpaths.warning", return_value=cloud):
            for accept in (None, False, "true", 1):
                with self.subTest(accept=accept):
                    body = {"destination": str(destination)}
                    if accept is not None:
                        body["accept_warning"] = accept
                    status, _, raw = self.request("POST", "api/backup", body)
                    answer = json.loads(raw)
                    self.assertEqual(status, 409)
                    self.assertEqual(answer["warning"], [cloud])
                    self.assertFalse(destination.exists(), "без согласия копия не создаётся")
            answer = self.ok("POST", "api/backup", {"destination": str(destination), "accept_warning": True})
        self.assertTrue(destination.exists())
        self.assertEqual(answer["warning"][0], cloud)

    def test_background_backup_also_requires_acceptance(self):
        """T272-2 и БД-7 вместе: фоновый запуск api/backup/start без согласия на место с предупреждением — отказ."""
        cloud = "Внимание: Файл резерва базы лежит в облачной папке OneDrive: проверка."
        destination = self.destination()
        with mock.patch("cloudpaths.warning", return_value=cloud):
            for accept in (None, False, "true"):
                with self.subTest(accept=accept):
                    body = {"destination": str(destination)}
                    if accept is not None:
                        body["accept_warning"] = accept
                    status, _, raw = self.request("POST", "api/backup/start", body)
                    self.assertEqual(status, 409)
                    self.assertEqual(json.loads(raw)["warning"], [cloud])
            started = self.ok("POST", "api/backup/start", {"destination": str(destination), "accept_warning": True})
            for _ in range(200):
                task = self.ok("GET", "api/backup/status?task_id=" + started["task_id"])
                if task["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(task["state"], "done", task)
        self.assertTrue(destination.exists())

    def test_network_destination_is_not_offered_anyway_t272_4(self):
        net = "Внимание: Файл резерва базы лежит на сетевом диске: проверка."
        destination = self.destination()
        with mock.patch.object(core, "backup_destination_check", return_value={"warning": [net], "blocked": True}), \
                mock.patch.object(rt, "human_ok") as asked, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(rt.main(["db-backup", str(destination)]), 2)
        asked.assert_not_called()
        self.assertIn(net, errors.getvalue())
        self.assertFalse(destination.exists())

    def test_wizard_warns_before_question_and_after_restore(self):
        case = self.case("document", "history")
        self.damage(case)
        backup, _ = self.backup()
        args = SimpleNamespace(backup=str(backup), dest=str(self.base / "restored.sqlite3"),
                               root=[f"{key}={path}" for key, path in self.mapping().items()])
        errors = io.StringIO()
        with mock.patch.object(rt, "human_ok", return_value=True) as asked, mock.patch.object(rt, "log"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            self.assertEqual(rt.cmd_db_restore(args), 0)
        self.assertIn(case.id, "\n".join(asked.call_args.args[0]))
        self.assertIn(case.id, errors.getvalue())

    def test_screen_answer_has_the_warning(self):
        case = self.case("document")
        self.damage(case)
        answer = self.ok("POST", "api/backup", {"destination": str(self.destination())})
        self.assertIn(case.id, "\n".join(answer["warning"]))

    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_page_shows_warning_as_text(self):
        runner = fixtures.PAGE_RUNNER.replace(
            # БД-8а: сначала проверка места; БД-7: резерв в фоне, отчёт из хода задачи (тот же, что у api/backup)
            '"api/history": {revisions: []}};', '"api/history": {revisions: []}, '
            '"api/backup/check": sc.check || {}, '
            '"api/backup/start": {task_id: "t", state: "running"}, '
            '"api/backup/status": {task_id: "t", state: "done", result: sc.backup}};'
        ).replace('  if (sc.compare || sc.confirm) {', '''  if (sc.backup) {
    await ids["backup"].click();
    await settle();
    const report = ids["backup-report"];
    out.html = report.innerHTML;
    out.text = report.textContent;
    const go = report.querySelectorAll("button")[0];
    if (go) {
      await go.click();
      await settle();
      out.after = report.textContent;
    }
  }
  if (sc.compare || sc.confirm) {''')
        report = {"integrity": "ok", "schema_version": 4}
        name = f"- «<img src=x>.md» — конфликт {uuid.uuid4()}"
        scenarios = {"clean": {"backup": {"destination": "c:/b", "report": report}},
                     "damaged": {"backup": {"destination": "c:/b", "report": report,
                                            "warning": ["Повреждено копий: 1.", name]}},
                     # облако: страница спрашивает своей кнопкой до создания
                     "cloud": {"check": {"warning": ["Внимание: облако <b>x</b>"], "blocked": False},
                               "backup": {"destination": "c:/b", "report": report}},
                     "network": {"check": {"warning": ["Внимание: сетевой диск"], "blocked": True},
                                 "backup": {"destination": "c:/b", "report": report}}}
        result = subprocess.run(
            [shutil.which("node"), "-e", runner],
            input=json.dumps({"html": (fixtures.PROJECT / "workflow.html").read_text(encoding="utf-8"),
                              "scenarios": scenarios}, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)
        self.assertNotIn("с предупреждением", seen["clean"]["text"])
        self.assertIn("с предупреждением", seen["damaged"]["text"])
        self.assertIn(name, seen["damaged"]["text"])
        self.assertNotIn("<img", seen["damaged"]["html"], "имя файла не исполняется как разметка")
        self.assertIn("Резерв ещё не создан", seen["cloud"]["text"])
        self.assertIn("Внимание: облако <b>x</b>", seen["cloud"]["text"], "предупреждение — текстом, не разметкой")
        self.assertNotIn("Проверка копии", seen["cloud"]["text"], "без нажатия резерв не запрашивается")
        self.assertIn("Проверка копии", seen["cloud"]["after"], "кнопка «всё равно» создаёт резерв")
        self.assertNotIn("after", seen["clean"], "без предупреждения лишней кнопки нет")
        self.assertIn("сетевой диск", seen["network"]["text"])
        self.assertNotIn("after", seen["network"], "сетевой диск: «создать всё равно» не предлагается")


    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_page_rereads_health_after_refusal_and_every_five_minutes(self):
        """T264-2, T266-3 (решение владельца 29.11.2026): открытая страница перечитывает состояние базы сразу после
        отказа записи и раз в 5 минут; чтение (GET) повторного запроса не вызывает."""
        runner = fixtures.PAGE_RUNNER.replace(
            "const pageTimeout = (f, delay, ...rest) =>",
            "const delays = [];\n  const pageTimeout = (f, delay, ...rest) => (delays.push(delay), 0) ||"
        ).replace('  if (sc.compare || sc.confirm) {', '''  if (sc.refuse) {
    out.delays = [...delays];
    requests.length = 0;
    await context.api("api/status?id=q").catch(() => {});
    await settle();
    out.afterRead = [...requests];
    requests.length = 0;
    await context.api(sc.refuse, {}).catch(() => {});
    await settle();
    out.afterRefusal = [...requests];
  }
  if (sc.compare || sc.confirm) {''')
        result = subprocess.run(
            [shutil.which("node"), "-e", runner],
            input=json.dumps({"html": (fixtures.PROJECT / "workflow.html").read_text(encoding="utf-8"),
                              "scenarios": {"refused": {"refuse": "api/conflict/resolve",
                                                        "fail": "api/conflict/resolve"}}}, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)["refused"]
        self.assertNotIn("error", seen, seen.get("error"))
        self.assertIn(5 * 60 * 1000, seen["delays"], "таймер перечитывания — 5 минут")
        self.assertEqual(seen["afterRead"], ["api/status"])
        self.assertEqual(seen["afterRefusal"], ["api/conflict/resolve", "api/health"])

    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для проверки JavaScript")
    def test_new_limit_question_with_same_numbers_gets_buttons_again(self):
        """T264e-1: человек ответил, сервер убрал вопрос; позже новый вопрос с теми же числами — снова кнопки, а не
        прежнее «Ответ записан». Тот же вопрос без перерыва — прежний блок (ответ человека не пропадает)."""
        runner = fixtures.PAGE_RUNNER.replace('  if (sc.compare || sc.confirm) {', '''  if (sc.limit) {
    const health = ids["db-health"];
    const buttons = () => health.querySelectorAll("button").map(b => b.textContent);
    out.first = buttons();
    await health.querySelectorAll("button").find(b => b.textContent === "Оставить как есть").click();
    await settle();
    await context.loadHealth();
    await settle();
    out.sameQuestion = health.textContent;
    replies["api/health"] = {lines: []};
    await context.loadHealth();
    await settle();
    replies["api/health"] = sc.limit;
    await context.loadHealth();
    await settle();
    out.again = buttons();
  }
  if (sc.compare || sc.confirm) {''').replace('"api/history": {revisions: []}};',
                                                   '"api/history": {revisions: []}, "api/health": sc.limit || {}};')
        question = {"kind": "limit", "count": 10, "oldest_workday": "2030-03-04", "limit_gb": 1.0, "needed_gb": 2.0}
        result = subprocess.run(
            [shutil.which("node"), "-e", runner],
            input=json.dumps({"html": (fixtures.PROJECT / "workflow.html").read_text(encoding="utf-8"),
                              "scenarios": {"limit": {"limit": {"lines": ["предел"], "question": question}}}},
                             ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)["limit"]
        self.assertNotIn("error", seen, seen.get("error"))
        self.assertIn("Оставить как есть", seen["first"])
        self.assertIn("спрошу при следующем запуске", seen["sameQuestion"], "тот же вопрос — ответ человека виден")
        self.assertEqual(seen["again"], seen["first"], "новый вопрос — снова кнопки")


if __name__ == "__main__":
    unittest.main()
