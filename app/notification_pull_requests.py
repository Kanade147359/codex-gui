"""Opt-in confirmation of existing GitHub pull requests for completed task branches."""
import asyncio
from datetime import datetime
import json
import re
import secrets
import shutil

from . import notification_store as store
from .ssh_agent import child_env

_REPO = r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}"
_REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)(" + _REPO + r")")
_SHA = re.compile(r"[a-f0-9]{40,64}")


def allowed_repositories(raw):
    repositories = {name.strip().lower() for name in raw.split(",") if name.strip()}
    if any(not re.fullmatch(_REPO, name) or name.split("/")[1] in (".", "..") for name in repositories):
        raise ValueError("CODEX_GUI_NOTIFICATION_GITHUB_REPOS に owner/repo を指定してください")
    return repositories


async def _read(*argv):
    env = child_env({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
                     "GIT_TERMINAL_PROMPT": "0", "GH_PAGER": "cat"})
    env.pop("GH_DEBUG", None)
    process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                   env=env)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 8)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode or len(stdout) > 128 * 1024:
        raise OSError("PR lookup failed")
    return stdout.decode("utf-8", errors="replace").strip()


class PullRequests:
    def __init__(self, db, repositories, clock, read=_read):
        self.db, self.repositories, self.clock, self.read = db, repositories, clock, read
        self.gh = shutil.which("gh")
        self.revision = ",".join(sorted(repositories))
        with store.transaction(db) as c:
            if store.meta(c, "pr_repositories", "") != self.revision:
                store.set_meta(c, "pr_repositories", self.revision)
                store.set_meta(c, "pr_cursor", str(store.latest(c)))
                store.set_meta(c, "pr_check", "{}")

    def _claim(self, now):
        claim = secrets.token_hex(12)
        with store.transaction(self.db) as c:
            if store.meta(c, "pr_repositories", "") != self.revision:
                return None
            job = json.loads(store.meta(c, "pr_check", "{}"))
            if job.get("due", 0) > now:
                return None
            cursor = int(store.meta(c, "pr_cursor", "0"))
            row = c.execute("""SELECT n.id AS notice,t.id,t.repository,t.branch,t.created_at
                FROM gui_notices n JOIN tasks t ON t.id=n.task_id
                WHERE n.id>? AND n.kind='success' AND n.sendable=1 ORDER BY n.id LIMIT 1""", (cursor,)).fetchone()
            if not row:
                return None
            tries = job.get("tries", 0) + 1 if job.get("notice") == row["notice"] else 1
            store.set_meta(c, "pr_check", json.dumps(dict(claim=claim, notice=row["notice"], due=now + 35, tries=tries)))
            return row, claim, tries

    async def _verify(self, task):
        if not self.gh or not task["branch"].startswith(f"codex-gui/{task['id']}-"):
            return None, []
        try:
            remote = await self.read("git", "-C", task["repository"], "config", "--get", "remote.origin.url")
        except OSError:
            return None, []
        matched = _REMOTE.fullmatch(remote.removesuffix(".git"))
        if not matched or matched[1].lower() not in self.repositories:
            return None, []
        repository = matched[1].lower()
        head = await self.read("git", "-C", task["repository"], "rev-parse", "--verify", "refs/heads/" + task["branch"])
        if not _SHA.fullmatch(head):
            return None, []
        raw = await self.read(self.gh, "pr", "list", "--repo", "github.com/" + repository,
                              "--state", "all", "--head", task["branch"], "--limit", "10",
                              "--json", "number,headRefName,headRefOid,createdAt")
        candidates = json.loads(raw)
        if not isinstance(candidates, list):
            raise ValueError("invalid PR response")
        created = datetime.fromisoformat(task["created_at"].replace("Z", "+00:00"))
        numbers = []
        for pr in candidates:
            if (isinstance(pr, dict) and type(pr.get("number")) is int and pr["number"] > 0
                    and pr.get("headRefName") == task["branch"] and pr.get("headRefOid") == head
                    and datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00")) >= created):
                numbers.append(pr["number"])
        return repository, numbers

    async def tick(self):
        now = int(self.clock())
        pending = self._claim(now)
        if pending is None:
            return
        task, claim, tries = pending
        failed = False
        try:
            repository, numbers = await asyncio.wait_for(self._verify(task), timeout=25)
        except (OSError, ValueError, KeyError, TypeError, asyncio.TimeoutError):
            repository, numbers, failed = None, [], True
        with store.transaction(self.db) as c:
            job = json.loads(store.meta(c, "pr_check", "{}"))
            if job.get("claim") != claim or store.meta(c, "pr_repositories", "") != self.revision:
                return
            if failed and tries < 3:
                job.update(due=now + tries * 60)
                store.set_meta(c, "pr_check", json.dumps(job))
                return
            if c.execute("SELECT 1 FROM tasks WHERE id=?", (task["id"],)).fetchone():
                for number in numbers:
                    key = f"{repository}#{number}"
                    if c.execute("INSERT OR IGNORE INTO gui_notice_pr_seen VALUES (?,?)", (key, task["id"])).rowcount:
                        c.execute("INSERT INTO gui_notices(task_id,kind,created) VALUES (?,'pull_request',?)",
                                  (task["id"], int(self.clock())))
            store.set_meta(c, "pr_cursor", str(task["notice"]))
            store.set_meta(c, "pr_check", "{}")
