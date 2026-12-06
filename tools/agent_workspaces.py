"""Local, opt-in task registry and fail-closed post-merge worktree housekeeping.

No model calls. The configuration and registry live OUTSIDE the repository.
GitHub workflows and native Claude cleanup remain responsible for their own scope.
"""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

SESSION_PAGES = 10  # session.list pages of 100 per checkout; more is treated as unverifiable

def command(args, cwd=None, timeout=30):
    p = subprocess.run([str(x) for x in args], cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode:
        raise RuntimeError("command failed")  # Never log command bodies, paths or credentials.
    return p.stdout.strip()


def git(repo, *args):
    return command(["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", repo, *args])


def write_json(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def registry_lock(state, timeout=20, name="registry.lock"):
    state.mkdir(parents=True, exist_ok=True)
    with (state / name).open("a+b") as f:
        # Locking a byte beyond EOF is supported; reading or writing it before
        # locking races with another process on Windows.
        f.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


@contextmanager
def checkout_locks(state, *cwds):
    keys = sorted({hashlib.sha256(norm_path(p).encode()).hexdigest() for p in cwds})
    with ExitStack() as stack:
        for key in keys:
            stack.enter_context(registry_lock(state, name="checkout-" + key + ".lock"))
        yield


@contextmanager
def task_lock(state, path, *cwds):
    """Always record first, then sorted canonical paths; registry is taken only inside."""
    with registry_lock(state, name=path.stem + ".lock"):
        with checkout_locks(state, *cwds):
            yield


def linked(path):
    try:
        s = path.lstat()
        return path.is_symlink() or bool(getattr(s, "st_file_attributes", 0) & 0x400)
    except FileNotFoundError:
        return False


def safe_checkout(repo, cwd):
    """Only direct children of the two approved roots; reject junctions on the path."""
    repo, raw = Path(repo).resolve(), Path(cwd).absolute()
    if any(c in str(raw) for c in "\r\n\0"):
        return False
    # Inspect the path as written: resolving first would hide a junction and let it
    # masquerade as the directory it points to.
    for p in (raw, *raw.parents):
        if linked(p):
            return False
    cwd = raw.resolve()
    allowed = {repo / ".claude/worktrees", repo / ".opencode/worktrees"}
    parent = os.path.normcase(str(cwd.parent))
    if parent not in {os.path.normcase(str(p)) for p in allowed}:
        return False
    return os.path.normcase(str(cwd)) != os.path.normcase(str(repo))


def checkout_info(repo, cwd, allow_locked=False):
    if not safe_checkout(repo, cwd):
        raise ValueError("outside allowed checkout roots")
    root = Path(git(cwd, "rev-parse", "--show-toplevel")).resolve()
    if root != Path(cwd).resolve():
        raise ValueError("not a checkout root")
    common = Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    expected = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if common != expected:
        raise ValueError("different repository")
    branch = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch in ("main", "master") or branch.startswith("-"):
        raise ValueError("protected branch")
    inventory = git(repo, "worktree", "list", "--porcelain")
    entries = [e for e in inventory.split("\n\n") if e.strip()]
    entry = next((e for e in entries if e.splitlines()[0].removeprefix("worktree ") ==
                  str(root).replace("\\", "/")), None)
    if entry is None:
        # Native POSIX paths do not need slash conversion.
        entry = next((e for e in entries if e.splitlines()[0] == "worktree " + str(root)), None)
    if entry is None or any(line.startswith("prunable") or
                            (line.startswith("locked") and not allow_locked)
                            for line in entry.splitlines()):
        raise ValueError("checkout locked or not registered")
    return {"branch": branch, "head": git(cwd, "rev-parse", "HEAD")}


def process_token(pid):
    """Windows process creation time prevents accidental PID-reuse matches."""
    if not pid:
        return None
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return "alive"
        except ProcessLookupError:
            return None
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetProcessTimes.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_void_p, ctypes.c_void_p)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k.OpenProcess(0x1000, False, int(pid))
    if not h:
        if ctypes.get_last_error() == 87:  # Invalid PID: process gone.
            return None
        raise RuntimeError("process status unavailable")
    try:
        values = [ctypes.c_ulonglong() for _ in range(4)]
        if not k.GetProcessTimes(h, *(ctypes.byref(x) for x in values)):
            raise RuntimeError("process status unavailable")
        return str(values[0].value)
    finally:
        k.CloseHandle(h)


def claude_owner():
    """Find the real Claude ancestor, not the short-lived shell running a hook."""
    if os.name != "nt":
        return None
    script = ("$p=$PID; for($i=0;$i -lt 12;$i++){"
              "$x=Get-CimInstance Win32_Process -Filter \"ProcessId=$p\";"
              "if(-not $x){break}; if($x.Name -like 'claude*'){"
              "[Console]::Write($x.ProcessId);break};$p=$x.ParentProcessId}")
    out = command(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
    return int(out) if out.isdigit() else None


def norm_path(p):
    """Canonical comparison/lock key; resolves short (8.3) names Git may print differently."""
    try:
        return os.path.normcase(str(Path(p).resolve()))
    except OSError:
        return os.path.normcase(str(Path(p).absolute()))


def worktree_entries(repo_root):
    """Parsed `git worktree list --porcelain`; the first entry is the main clone."""
    entries = []
    for block in git(repo_root, "worktree", "list", "--porcelain").split("\n\n"):
        lines = [x for x in block.splitlines() if x.strip()]
        if not lines or not lines[0].startswith("worktree "):
            continue
        entry = {"path": lines[0][len("worktree "):], "head": None, "branch": None,
                 "detached": False, "locked": False}
        for x in lines[1:]:
            if x.startswith("HEAD "):
                entry["head"] = x[5:]
            elif x.startswith("branch "):
                entry["branch"] = x[7:].removeprefix("refs/heads/")
            elif x == "detached":
                entry["detached"] = True
            elif x.startswith("locked"):
                entry["locked"] = True
        entries.append(entry)
    return entries


def in_main(path, head):
    """Is this commit already in the last fetched origin/main? No fetch: a stale ref only keeps more."""
    p = subprocess.run(["git", "--no-optional-locks", "-C", str(path), "merge-base",
                        "--is-ancestor", head, "refs/remotes/origin/main"],
                       capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode not in (0, 1):
        raise RuntimeError("command failed")
    return p.returncode == 0


def pr_state(repo, branch, head):
    """Read-only GitHub state of the PR whose head is exactly this commit."""
    raw = command(["gh", "pr", "list", "--repo", repo["github"], "--head", branch,
                   "--state", "all", "--limit", "100",
                   "--json", "state,headRefOid,isCrossRepository,baseRefName"])
    rows = [p for p in json.loads(raw) if not p["isCrossRepository"]]
    if not rows:
        return "none"
    same = [p for p in rows if p["headRefOid"] == head]
    if not same:
        return "head-differs"
    states = {p["state"] for p in same}
    if "OPEN" in states:
        return "open"
    if any(p["state"] == "MERGED" and p["baseRefName"] == "main" for p in same):
        return "merged"
    return "closed"


class Manager:
    def __init__(self, config):
        self.config = config
        self.state = Path(config["state"])
        if any(linked(p) for p in (self.state, *self.state.parents)):
            raise ValueError("linked registry")
        self.state.mkdir(parents=True, exist_ok=True)

    def record_path(self, tool, session):
        key = hashlib.sha256((tool + ":" + session).encode()).hexdigest()
        return self.state / (key + ".json")

    @staticmethod
    def moved_path(path, cwd):
        """Where a session's earlier binding is kept after it moved to another checkout."""
        key = hashlib.sha256(os.path.normcase(str(cwd)).encode()).hexdigest()[:16]
        return path.with_name(f"{path.stem}-moved-{key}.json")

    def check_move(self, root, cwd, tool, session, path):
        """Allow an OpenCode session's explicit move (session.move) to another checkout.

        Claude hooks report whatever directory a session is in, so for Claude a different
        directory is never taken as a move. The target is either this session's own earlier
        checkout or a fresh one: clean, with no commits outside origin/main, held by no
        other session. Taking over such a checkout cannot make anyone's work look ownerless.
        """
        if tool != "opencode":
            raise ValueError("task binding cannot be silently replaced")
        with registry_lock(self.state):
            own = path.stem
            for other_path in self.state.glob("*.json"):
                if other_path.stem.split("-moved-")[0] == own:
                    continue
                other = json.loads(other_path.read_text(encoding="utf-8"))
                if (isinstance(other, dict) and not other.get("removed") and
                        os.path.normcase(str(other.get("cwd"))) == os.path.normcase(str(cwd))):
                    raise ValueError("checkout bound to another session")
            earlier = self.moved_path(path, str(cwd))
            if earlier.exists() and not json.loads(earlier.read_text(encoding="utf-8")).get("removed"):
                return
        if git(cwd, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            raise ValueError("new checkout is not clean")
        try:
            git(root, "merge-base", "--is-ancestor", git(cwd, "rev-parse", "HEAD"), "origin/main")
        except RuntimeError:
            raise ValueError("new checkout has own commits") from None

    def repo_for(self, cwd):
        return next((r for r in self.config["repos"] if safe_checkout(r["root"], cwd)), None)

    def sandbox_path(self, cwd):
        key = hashlib.sha256(
            str(Path(cwd).resolve()).casefold().replace("\\", "/").encode()).hexdigest()[:12]
        return self.state / "sandboxes" / key

    @staticmethod
    def bare_hook_sandbox(p):
        """Only the empty data/temp folders a shell hook makes before registration succeeds."""
        return all(
            c.name in ("data", "temp") and c.is_dir() and not linked(c) and not any(c.iterdir())
            for c in p.iterdir())

    def prepare_sandbox(self, cwd):
        p = self.sandbox_path(cwd)
        if any(linked(x) for x in (p, p.parent)):
            raise ValueError("linked sandbox")
        marker = p / "workspace-sandbox.marker"
        if p.exists() and not marker.is_file() and not self.bare_hook_sandbox(p):
            raise ValueError("sandbox not owned")
        if marker.exists() and (linked(marker) or marker.read_text(encoding="ascii").strip() != p.name):
            raise ValueError("sandbox not owned")
        p.mkdir(parents=True, exist_ok=True)
        marker.write_text(p.name + "\n", encoding="ascii")
        for sub in ("data", "temp"):
            if linked(p / sub):
                raise ValueError("linked sandbox")
            (p / sub).mkdir(exist_ok=True)
        return p

    def api(self, operation, body=None, **params):
        args = [self.config["opencode"], "api", operation]
        for k, v in params.items():
            args += ["--param", f"{k}={v}"]
        if body is not None:
            args += ["--data", json.dumps(body)]
        raw = command(args)
        return json.loads(raw) if raw else None

    def register(self, tool, session, cwd, owner=None, project=None):
        path = self.record_path(tool, session)
        # Serialize this session before reading its old path. A move protects both paths.
        with registry_lock(self.state, name=path.stem + ".lock"):
            with registry_lock(self.state):
                old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            with checkout_locks(self.state, cwd, old.get("cwd", cwd)):
                return self.register_checkout(tool, session, cwd, owner, project)

    def register_checkout(self, tool, session, cwd, owner, project):
        """Registration under the session and both checkout locks, not registry.lock."""
        raw = Path(cwd).absolute()
        repo = self.repo_for(raw)
        cwd = raw.resolve()
        if not repo or str(cwd).casefold() in {
                str(Path(p).absolute()).casefold() for p in repo.get("excluded", [])}:
            return {"status": "ignored"}
        path = self.record_path(tool, session)
        old = {}
        if path.exists():
            old = json.loads(path.read_text(encoding="utf-8"))
            if old["cwd"] == str(cwd) and old.get("removed"):
                raise ValueError("task binding cannot be silently replaced")
        info = checkout_info(repo["root"], cwd, allow_locked=True)
        if old and old["cwd"] != str(cwd):
            self.check_move(repo["root"], cwd, tool, session, path)
            # The old record stays as a separate file: sweep keeps judging the old
            # checkout by it, so its unsaved work is never treated as ownerless.
            with registry_lock(self.state):
                write_json(self.moved_path(path, old["cwd"]), old)
                self.moved_path(path, str(cwd)).unlink(missing_ok=True)
            old = {}
        self.prepare_sandbox(cwd)
        base = old.get("base_head")
        if not old:
            try:
                candidate = git(repo["root"], "rev-parse", "origin/main")
                base = candidate if candidate == info["head"] else None
            except RuntimeError:
                base = None
        token = process_token(owner) if owner else None
        data = {"schema": 1, "repo": repo["root"], "cwd": str(cwd), "tool": tool,
                "session": session, "project": project, "owner": owner, "owner_token": token,
                "branch": info["branch"], "base_head": base,
                "released": False, "updated": time.time()}
        with registry_lock(self.state):
            write_json(path, data)
        return {"status": "registered"}

    def release(self, tool, session):
        p = self.record_path(tool, session)
        with registry_lock(self.state, name=p.stem + ".lock"):
            with registry_lock(self.state):
                if p.exists():
                    data = json.loads(p.read_text(encoding="utf-8"))
                    data.update(released=True, updated=time.time())
                    write_json(p, data)
        return {"status": "released"}

    def session_page(self, data, cursor=None):
        page = self.api("session.list", directory=data["cwd"], limit=100,
                        **({"cursor": cursor} if cursor else {}))
        rows = page.get("data") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("unexpected session page")
        return rows, (page.get("cursor") or {}).get("next")

    def opencode_sessions(self, data):
        sessions, cursor = [], None
        for read in range(SESSION_PAGES):
            rows, cursor = self.session_page(data, cursor)
            sessions += rows
            # OpenCode 2.4 returns a next cursor even on the last page: an empty page ends the list.
            if not rows or not cursor:
                break
        else:
            raise RuntimeError("too many sessions")
        if read:
            # The list is ordered by update time and not frozen: a session updated while
            # paging moves in front of the pages already read. Read the first page again.
            fresh = {s["id"]: s for s in sessions}
            fresh.update((s["id"], s) for s in self.session_page(data)[0])
            sessions = list(fresh.values())
        own =self.api("session.get", sessionID=data["session"])["data"]
        if own["location"]["directory"] == data["cwd"] and all(s["id"] != own["id"] for s in sessions):
            sessions.append(own)
        for s in sessions:
            t = s["time"]
            if t.get("busy", 0) > t.get("idle", 0):
                raise ValueError("active session")
            if not t.get("archived") and time.time() - t["updated"] / 1000 < 120:
                raise ValueError("recent session")
        return sessions

    def merged_pr(self, repo, branch, head):
        raw = command(["gh", "pr", "list", "--repo", repo["github"], "--head", branch,
                       "--state", "merged", "--limit", "100",
                       "--json", "number,headRefOid,isCrossRepository,baseRefName,mergeCommit"])
        matches = [p for p in json.loads(raw) if p["headRefOid"] == head
                   and not p["isCrossRepository"] and p["baseRefName"] == "main"
                   and p.get("mergeCommit", {}).get("oid")]
        if not matches:
            raise ValueError("no matching merged PR")
        opened = json.loads(command(["gh", "pr", "list", "--repo", repo["github"],
                                     "--head", branch, "--state", "open", "--json", "number"]))
        if opened:
            raise ValueError("open PR")
        # A deleted remote is not evidence. Fetch and verify the merge commit instead.
        git(repo["root"], "fetch", "origin")
        pr = matches[0]
        git(repo["root"], "merge-base", "--is-ancestor", pr["mergeCommit"]["oid"], "origin/main")
        remote = git(repo["root"], "ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if remote and remote.split()[0] != head:
            raise ValueError("remote branch changed")
        return pr

    def sweep_one(self, path, apply=False, check_pr=True):
        """`check_pr=False` (dry run only) skips the merged-PR proof and its fetch, for inventory."""
        if apply and not check_pr:
            raise ValueError("merged PR check required")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("removed"):
            if apply:
                with registry_lock(self.state):
                    self.finish_removed(path, data)
            return "already-removed"
        repo = next((r for r in self.config["repos"]
                     if os.path.normcase(str(Path(r["root"]).resolve())) ==
                     os.path.normcase(str(Path(data["repo"]).resolve()))), None)
        if not repo or str(Path(data["cwd"]).resolve()).casefold() in {
                str(Path(p).absolute()).casefold() for p in repo.get("excluded", [])}:
            raise ValueError("unmanaged checkout")
        cwd = Path(data["cwd"])
        if not cwd.exists():
            return "missing-kept"  # Do not prune metadata or delete a branch on missing paths.
        info = checkout_info(repo["root"], cwd)
        if info["branch"] != data["branch"]:
            raise ValueError("branch changed")
        if git(cwd, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            raise ValueError("unsaved or ignored files")
        sessions = []
        if data["tool"] == "claude":
            if data.get("owner"):
                if process_token(data["owner"]) == data.get("owner_token"):
                    raise ValueError("active Claude process")
            elif not data.get("released"):
                raise ValueError("owner unknown")
        elif data["tool"] == "opencode":
            if not data.get("project"):
                raise ValueError("project unknown")
            sessions = self.opencode_sessions(data)
        else:
            raise ValueError("owner unknown")
        own_archived = False
        if data["tool"] == "opencode":
            own = self.api("session.get", sessionID=data["session"])["data"]
            own_archived = bool(own["time"].get("archived"))
        unchanged_finished = (info["head"] == data.get("base_head")
                              and (data.get("released") or own_archived))
        pr = (None if unchanged_finished or not check_pr
              else self.merged_pr(repo, info["branch"], info["head"]))
        if not apply:
            return "would-remove"
        # Slow checks do not hold any locks. Protect this task before rechecking it.
        with task_lock(self.state, path, data["cwd"]):
            return self.remove_checkout(path, data, repo, info, sessions, pr)

    def finish_removed(self, path, data):
        """Under registry.lock: after 30 days, the record of a removed task.

        The record was read before the lock; if the session registered again since, the file
        holds its new binding and stays.
        """
        if json.loads(path.read_text(encoding="utf-8")) != data:
            raise ValueError("task record changed during verification")
        if time.time() - path.stat().st_mtime > 30 * 86400:
            path.unlink()  # Bounded retention for completed task metadata, never for checkouts.

    def remove_checkout(self, path, data, repo, info, sessions, pr):
        """Second half of sweep_one, under task locks: local rechecks, then removal."""
        with registry_lock(self.state):
            if json.loads(path.read_text(encoding="utf-8")) != data:
                raise ValueError("task record changed during verification")
            # Never remove while another registered owner is active.
            for other_path in self.state.glob("*.json"):
                if other_path == path:
                    continue
                other = json.loads(other_path.read_text(encoding="utf-8"))
                if other.get("cwd") == data["cwd"] and not other.get("removed"):
                    raise ValueError("another registered owner")
        cwd = Path(data["cwd"])
        if checkout_info(repo["root"], cwd) != info or git(
                cwd, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            raise ValueError("checkout changed during verification")
        if data["tool"] == "claude":
            if data.get("owner"):
                if process_token(data["owner"]) == data.get("owner_token"):
                    raise ValueError("active Claude process")
            elif not data.get("released"):
                raise ValueError("owner unknown")
        if data["tool"] == "opencode":
            self.opencode_sessions(data)  # Local OpenCode calls, well under a second each.
            for s in sessions:
                if s["location"]["directory"] == data["cwd"]:
                    self.api("session.move", {"directory": repo["root"]}, sessionID=s["id"])
                    self.api("session.update", {"archived": True}, sessionID=s["id"])
            # V2 can keep a loaded location after its worktree is removed; a
            # later global reload then fails on the missing directory.
            # Evict only our idle checkout before removal, never other locations.
            query = "/api/debug/location?location%5Bdirectory%5D=" + quote(data["cwd"], safe="")
            command([self.config["opencode"], "api", "delete", query])
            self.api("worktree.remove", {"projectID": data["project"],
                                        "directory": data["cwd"], "force": False})
        else:
            git(repo["root"], "worktree", "remove", str(cwd))
        data.update(removed=True, pr=pr["number"] if pr else None, updated=time.time())
        try:
            with registry_lock(self.state):
                write_json(path, data)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
            return "removed-record-unconfirmed"
        # Record successful checkout removal before attempting branch deletion.
        # A changed or undeletable branch remains intact and is reported separately.
        status = "removed"
        try:
            actual = git(repo["root"], "rev-parse", "refs/heads/" + info["branch"])
            if actual == info["head"]:
                git(repo["root"], "branch", "-D" if pr else "-d", info["branch"])
            else:
                status = "removed-branch-kept"
        except RuntimeError:
            status = "removed-branch-kept"
        # Updating main is best effort and never resets a busy/modified checkout.
        if git(repo["root"], "branch", "--show-current") == "main" and not git(
                repo["root"], "status", "--porcelain", "--untracked-files=all"):
            try:
                git(repo["root"], "merge", "--ff-only", "origin/main")
            except RuntimeError:
                pass
        return status

    def sweep(self, apply=False):
        results = []
        for p in self.state.glob("*.json"):
            branch, cwd = None, None
            try:
                record = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("invalid task record")
                branch = record.get("branch") if isinstance(record.get("branch"), str) else None
                cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else None
                status = self.sweep_one(p, apply)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as ex:
                status = "kept-unverified"
                reason = str(ex) if isinstance(ex, ValueError) and type(ex) is ValueError else type(ex).__name__
                results.append({"task": p.stem, "branch": branch, "cwd": cwd,
                                "status": status, "reason": reason})
                continue
            entry = {"task": p.stem, "branch": branch, "cwd": cwd, "status": status}
            if status in ("removed", "removed-branch-kept", "removed-record-unconfirmed"):
                # The cleaner never deletes sandboxes: the session and the OpenCode shell hook
                # write to them without any lock, so no order of checks proves one unused. It is
                # named once, in the pass that removed its checkout; later, `inventory` lists it.
                try:
                    left = self.sandbox_path(cwd)
                    if left.exists() and not Path(cwd).exists():
                        entry["sandbox"] = str(left)
                except OSError:
                    pass  # Only a note for the report; the status itself is verified.
            results.append(entry)
        write_json(self.state / "last-sweep.result", {"time": time.time(), "results": results})
        return results

    def removable(self, record_path, cwd, head):
        """The dry-run checks of sweep (clean with ignored files, Claude owner, OpenCode sessions),
        then HEAD still the commit whose PR was checked: a newer commit is unproven work."""
        try:
            return (self.sweep_one(record_path, check_pr=False) == "would-remove"
                    and git(cwd, "rev-parse", "HEAD") == head)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
            return False

    def inventory(self, github=True):
        """Read-only survey of every worktree: never removes, moves or writes anything in Git.

        `hint` is only a suggestion for a human: review-removal | keep | check | ok.
        Any check that cannot be made leaves the worktree on keep/check, never on removal.
        Unclaimed task sandboxes follow the worktrees, as `sandbox-leftover` when sources are
        complete, otherwise `sandbox-ownership-unknown` (hint `check`): never deleted here.
        """
        records, owners = {}, {}
        complete = True
        for p in self.state.glob("*.json"):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                complete = False
                continue
            if not isinstance(r, dict) or not isinstance(r.get("cwd"), str):
                complete = False
                continue
            if isinstance(r, dict) and isinstance(r.get("cwd"), str) and not r.get("removed"):
                key = norm_path(r["cwd"])
                records[key] = r
                owners.setdefault(key, []).append(p)
        rows, in_use = [], set()
        # `survey` repositories are only listed here: hooks, register and sweep never see them.
        for repo, survey in ([(r, False) for r in self.config["repos"]] +
                             [(r, True) for r in self.config.get("survey", [])]):
            excluded = {norm_path(p) for p in repo.get("excluded", [])}
            try:
                entries = worktree_entries(repo["root"])
            except (OSError, RuntimeError, subprocess.SubprocessError):
                complete = False
                rows.append({"kind": "repo-unreadable", "worktree": repo["root"], "hint": "check"})
                continue
            for index, e in enumerate(entries):
                path = e["path"]
                exists = Path(path).exists()
                try:
                    managed = index > 0 and not survey and safe_checkout(repo["root"], path)
                except OSError:
                    managed = False
                kind = ("main-clone" if index == 0 else "survey-only" if survey
                        else "managed-root" if managed else "outside-roots")
                changes = None
                if exists:
                    try:
                        changes = len(git(path, "status", "--porcelain",
                                          "--untracked-files=all").splitlines())
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                key = norm_path(path)
                if exists:
                    in_use.add(self.sandbox_path(path).name)
                record = records.get(key)
                registration = ("-" if index == 0 else "survey-only" if survey
                                else "excluded" if key in excluded
                                else "registered" if record else "unregistered")
                if survey:
                    record = None  # Another repository: this registry says nothing about it.
                owner_active = False
                if record and record.get("tool") == "claude" and record.get("owner"):
                    try:
                        owner_active = process_token(record["owner"]) == record.get("owner_token")
                    except (OSError, RuntimeError, ValueError, TypeError):
                        owner_active = True  # Unknown liveness is treated as alive.
                pr = "-"
                if github and index > 0 and e["branch"] and e["head"]:
                    try:
                        pr = pr_state(repo, e["branch"], e["head"])
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError,
                            subprocess.SubprocessError):
                        pr = "unknown"
                # For a human only: is the head already in the last fetched origin/main (e.g. a
                # detached copy whose work was pushed to main without a PR)? Unknown is None.
                merged_main = None
                if index > 0 and exists and e["head"]:
                    try:
                        merged_main = in_main(path, e["head"])
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                if index == 0:
                    hint = "ok" if e["branch"] == "main" and changes == 0 else "check"
                elif not exists:
                    hint = "check"
                elif (pr == "merged" and registration == "registered" and not e["locked"]
                      and len(owners.get(key, [])) == 1 and self.removable(owners[key][0], path, e["head"])):
                    hint = "review-removal"
                else:
                    # Unregistered, excluded and survey copies have no verifiable owner or session.
                    hint = "keep"
                rows.append({"kind": kind, "worktree": path, "branch": e["branch"],
                             "head": (e["head"] or "")[:12], "detached": e["detached"],
                             "locked": e["locked"], "missing": not exists, "changes": changes,
                             "registration": registration, "owner_active": owner_active,
                             "pr": pr, "in_main": merged_main, "hint": hint})
        in_use.update(self.sandbox_path(r["cwd"]).name for r in records.values())
        sandboxes = self.state / "sandboxes"
        for p in sorted(sandboxes.iterdir()) if sandboxes.is_dir() else []:
            if p.name not in in_use:
                rows.append({"kind": "sandbox-leftover" if complete else "sandbox-ownership-unknown",
                             "worktree": str(p), "branch": None,
                             "head": "", "detached": False, "locked": False, "missing": False,
                             "changes": None, "registration": "-", "owner_active": False,
                             "pr": "-", "in_main": None, "hint": "check"})
        return rows


REPORT_PREFIX = "AgentWorkspaceReport "
INVENTORY_PREFIX = "AgentWorkspaceInventory "
REPORT_PREFIXES = (REPORT_PREFIX, INVENTORY_PREFIX)
REPORT_REASONS = {
    "outside allowed checkout roots", "not a checkout root", "different repository",
    "protected branch", "checkout locked or not registered", "linked sandbox",
    "sandbox not owned", "active session", "recent session", "no matching merged PR",
    "open PR", "remote branch changed", "unmanaged checkout", "branch changed",
    "unsaved or ignored files", "active Claude process", "owner unknown", "project unknown",
    "another registered owner", "checkout changed during verification",
    "task record changed during verification", "invalid task record",
}
REPORT_STATUS_REASONS = {
    "would-remove": "checks passed; dry-run",
    "removed": "checks passed; removed",
    "removed-branch-kept": "checkout removed; branch retained",
    "removed-record-unconfirmed": "checkout removed; registry update unconfirmed",
    "already-removed": "previously removed",
    "missing-kept": "checkout missing; metadata kept",
}


def append_report_line(path, prefix, entry, now):
    """Append one run; drop only recognized own lines older than 30 days, keep every other line."""
    path = Path(path).absolute()
    if any(linked(p) for p in (path, *path.parents)):
        raise ValueError("linked report")
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    kept = []
    for line in lines:
        owned = next((p for p in REPORT_PREFIXES if line.startswith(p)), None)
        if owned:
            try:
                previous = json.loads(line[len(owned):])
                timestamp = datetime.fromisoformat(previous["time"]).timestamp()
                if timestamp < now - 30 * 86400:
                    continue
            except (ValueError, TypeError, KeyError, OverflowError):
                pass
        kept.append(line)
    line = prefix + json.dumps(entry, ensure_ascii=False) + "\n"
    if len(kept) == len(lines):
        with path.open("a", encoding="utf-8", newline="") as f:
            f.write(line)
    else:
        tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            tmp.write_text("".join(kept) + line, encoding="utf-8", newline="")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def write_report(path, apply, results, now=None):
    """Append a single human-readable run; retain unknown lines and recent runs."""
    now = time.time() if now is None else now
    tasks = []
    for result in results:
        reason = result.get("reason")
        if reason and reason not in REPORT_REASONS:
            reason = "verification failed"
        tasks.append({"branch": result.get("branch"), "worktree": result.get("cwd"),
                      "status": result["status"],
                      "reason": reason or REPORT_STATUS_REASONS.get(result["status"], "unknown"),
                      **({"sandbox": "kept for review: " + result["sandbox"]}
                         if result.get("sandbox") else {})})
    entry = {"time": datetime.fromtimestamp(now, timezone.utc).isoformat(),
             "mode": "apply" if apply else "dry-run", "tasks": tasks}
    append_report_line(path, REPORT_PREFIX, entry, now)


def write_inventory_report(path, rows, now=None):
    """Append one read-only survey of all worktrees. Paths and branch names are local data."""
    now = time.time() if now is None else now
    counts = {}
    for row in rows:
        counts[row["hint"]] = counts.get(row["hint"], 0) + 1
    entry = {"time": datetime.fromtimestamp(now, timezone.utc).isoformat(),
             "counts": counts, "worktrees": rows}
    append_report_line(path, INVENTORY_PREFIX, entry, now)


def reason_code(error):
    """Only this module's fixed lowercase reasons: OS and parser errors may carry paths or data."""
    text = str(error) if isinstance(error, (ValueError, RuntimeError)) else ""
    return text if re.fullmatch(r"[a-z][a-z ]{2,60}", text) else "error"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("register")
    p.add_argument("--tool", choices=("claude", "opencode"), required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--cwd", required=True)
    p.add_argument("--project")
    p = sub.add_parser("release")
    p.add_argument("--tool", required=True)
    p.add_argument("--session", required=True)
    p = sub.add_parser("sweep")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--report", type=Path)
    p = sub.add_parser("inventory")
    p.add_argument("--report", type=Path)
    p.add_argument("--no-github", action="store_true")
    sub.add_parser("claude-hook")
    a = parser.parse_args()
    try:
        config = json.loads(Path(a.config).read_text(encoding="utf-8"))
        manager = Manager(config)
        if a.action == "inventory":
            # Read-only: no registry lock, so slow GitHub calls never block other hooks.
            out = manager.inventory(github=not a.no_github)
            if a.report:
                write_inventory_report(a.report, out)
            print(json.dumps(out))  # ASCII-escaped: safe on any console code page
            return 0
        if a.action == "sweep":
            # Each removal protects its own task; registry.lock covers only registry IO.
            out = manager.sweep(a.apply)
            if a.report:
                write_report(a.report, a.apply, out)
            print(json.dumps(out))
            return 0
        if a.action == "register":
            out = manager.register(a.tool, a.session, a.cwd, project=a.project)
        elif a.action == "release":
            out = manager.release(a.tool, a.session)
        else:
            data = json.load(sys.stdin)
            if data.get("hook_event_name") == "SessionEnd":
                out = manager.release("claude", data["session_id"])
            else:
                out = manager.register("claude", data["session_id"], data["cwd"], claude_owner())
        # Hooks must not inject registry paths or task metadata into the model context.
        if a.action != "claude-hook":
            print(json.dumps(out))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"Workspace maintenance deferred ({reason_code(e)}); no unverified checkout removed.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
