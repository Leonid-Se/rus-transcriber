"""Synthetic queue-state prototype. Not connected to the application or real data."""
import json
import os
import re
import tempfile
from pathlib import Path

import jobslots


_ID = re.compile(r"[a-z0-9_-]{1,48}")


class SyntheticQueue:
    def __init__(self, directory):
        self.directory = Path(directory)
        if not self.directory.is_dir() or self.directory.is_symlink():
            raise ValueError("synthetic queue directory required")

    def _path(self, job_id):
        if not _ID.fullmatch(job_id):
            raise ValueError("invalid synthetic job id")
        return self.directory / (job_id + ".request")

    def _load(self, path):
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid request file")
        with path.open(encoding="utf-8") as f:
            record = json.load(f)
        if record.get("state") not in ("queued", "starting", "running", "cancelled", "interrupted"):
            raise ValueError("invalid request state")
        return record

    def _save(self, path, record):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                         prefix=".queue-", suffix=".tmp", delete=False) as f:
            temp = Path(f.name)
            try:
                json.dump(record, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                f.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            if path.is_symlink():
                raise ValueError("request became a link")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def submit(self, job_id, payload):
        path = self._path(job_id)
        with jobslots.file_lock(self.directory / ".queue.lock"):
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                             prefix=".queue-", suffix=".tmp", delete=False) as f:
                temp = Path(f.name)
                try:
                    json.dump({"state": "queued", "payload": payload}, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                except BaseException:
                    f.close()
                    temp.unlink(missing_ok=True)
                    raise
            try:
                if os.name == "nt":
                    os.rename(temp, path)  # Windows rename does not replace an existing destination
                else:
                    os.link(temp, path)  # publish without replacing an existing request
            finally:
                temp.unlink(missing_ok=True)

    def claim(self):
        with jobslots.file_lock(self.directory / ".queue.lock"):
            for path in sorted(self.directory.glob("*.request")):
                record = self._load(path)
                if record["state"] == "queued":
                    record["state"] = "starting"
                    self._save(path, record)
                    return path.stem, record["payload"]
        return None

    def cancel(self, job_id):
        path = self._path(job_id)
        with jobslots.file_lock(self.directory / ".queue.lock"):
            record = self._load(path)
            if record["state"] == "queued":
                record["state"] = "cancelled"
                self._save(path, record)
            return record["state"]

    def mark_running(self, job_id, pid, started):
        if type(pid) is not int or pid <= 0 or type(started) is not int or started < 0:
            raise ValueError("invalid synthetic process identity")
        path = self._path(job_id)
        with jobslots.file_lock(self.directory / ".queue.lock"):
            record = self._load(path)
            if record["state"] != "starting":
                raise ValueError("request is not starting")
            record.update(state="running", pid=pid, started=started)
            self._save(path, record)

    def recover_running(self, identity, alive):
        """List live, stale or unknown records; unknown identity is never treated as dead."""
        with jobslots.file_lock(self.directory / ".queue.lock"):
            results = {}
            for path in sorted(self.directory.glob("*.request")):
                record = self._load(path)
                if record["state"] != "running":
                    continue
                state = alive(record["pid"])
                current = identity(record["pid"]) if state is True else None
                results[path.stem] = ("dead" if state is False else "unknown" if state is not True or current is None
                                      else "live" if current == record["started"] else "stale")
            return results

    def interrupt_starting(self, job_id):
        path = self._path(job_id)
        with jobslots.file_lock(self.directory / ".queue.lock"):
            record = self._load(path)
            if record["state"] == "starting":
                record["state"] = "interrupted"
                self._save(path, record)
            return record["state"]


def synthetic_dispatch_pass(queue, active, limit, spawn):
    """One synthetic dispatcher pass; active subprocesses only, no application integration."""
    active = {job_id: process for job_id, process in active.items() if process.poll() is None}
    while len(active) < max(1, int(limit)):
        item = queue.claim()
        if item is None:
            break
        job_id, payload = item
        try:
            active[job_id] = spawn(job_id, payload)
        except Exception:
            queue.interrupt_starting(job_id)
            raise
    return active
