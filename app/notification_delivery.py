"""Delivery policy and SQLite outbox. Network I/O runs outside every transaction."""
import asyncio
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from . import notification_store as store
from .notification_transport import DeliveryError, Outbound, target_revision
from .procinfo import process_identity

logger = logging.getLogger(__name__)
PRIORITY = {"info": 0, "complete": 1, "warning": 2, "action": 3}
PRIORITY_TEXT = {"action": "要対応", "warning": "警告", "complete": "完了", "info": "情報"}
CHANNELS = ("push", "ntfy")
DEFAULT_EVENTS = [kind for kind, (priority, _, _) in store.LABELS.items()
                  if priority in ("action", "warning", "complete")]
ACTIVE = {*store.ACTIVE, "dependency", "scheduled_blocked", "question", "approval", "stalled"}
_BATCH = 80
_RETRY_LIMIT = 6


class Channel(BaseModel):
    enabled: bool = False
    events: list[str] = Field(default_factory=lambda: DEFAULT_EVENTS.copy(), max_length=len(store.LABELS))
    minimum: Literal["info", "complete", "warning", "action"] = "complete"
    summary: bool = False

    @field_validator("events")
    @classmethod
    def event_names(cls, kinds):
        if any(k not in store.LABELS or k in ("test", "summary") for k in kinds):
            raise ValueError("無効な通知イベントです")
        return list(dict.fromkeys(kinds))

    def allows(self, kind):
        return (self.enabled and (self.summary if kind == "summary" else kind in self.events
                and PRIORITY[store.LABELS[kind][0]] >= PRIORITY[self.minimum]))


class Policy(BaseModel):
    push: Channel = Field(default_factory=Channel)
    ntfy: Channel = Field(default_factory=Channel)
    in_app: Channel = Field(default_factory=lambda: Channel(
        enabled=True, minimum="info", events=[k for k in store.LABELS if k not in ("test", "summary")]))
    target: str = Field("", max_length=64)
    zone: str = Field("UTC", max_length=100)
    night: bool = False
    night_start: str = Field("22:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    night_end: str = Field("07:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    urgent_exception: bool = True
    aggregate_minutes: int = Field(5, ge=0, le=120)
    summary_hours: int = Field(24, ge=1, le=168)
    stall_minutes: int = Field(15, ge=5, le=1440)
    retention_days: int = Field(30, ge=1, le=365)
    include_names: bool = False

    @field_validator("zone")
    @classmethod
    def valid_zone(cls, zone):
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("無効なタイムゾーンです") from None
        return zone


def _night_minute(policy, now, zone):
    local = datetime.fromtimestamp(now, zone).strftime("%H:%M")
    start, end = policy.night_start, policy.night_end
    return (start <= local < end) if start < end else (local >= start or local < end)


def quiet_end(policy, now):
    if not policy.night or policy.night_start == policy.night_end:
        return None
    zone = ZoneInfo(policy.zone)
    if not _night_minute(policy, now, zone):
        return None
    # Step on the UTC timeline. Repeated/missing wall minutes at DST boundaries
    # do not skip or invent a suppression interval.
    until = now - now % 60 + 60
    while _night_minute(policy, until, zone):
        until += 60
    return until


class Notifications:
    def __init__(self, db, settings, auth, targets, origin, *, outbound=None, clock=time.time):
        self.db, self.settings, self.auth = db, settings, auth
        self.targets, self.origin = targets, origin
        self.outbound = outbound or Outbound()
        self.clock = clock
        self._job = None
        self._wake = None
        self._stopping = False
        self._maintenance_due = 0
        self.probe = None
        self._probe_task = None
        self._probe_due = 0
        self.pull_requests = None
        self._pr_job = None
        self._pr_due = 0

    def policy(self, c):
        return Policy.model_validate_json(store.meta(c, "policy", "{}"))

    def _authorized(self, c, channel, policy):
        if (self.settings.notification_external_disabled or not self.auth.current(c)
                or store.meta(c, "external_revision") != self.auth.revision):
            return False
        if channel == "ntfy":
            selected = self.targets.get(policy.target)
            return bool(selected and store.meta(c, "target_revision") == target_revision(selected))
        return True

    def save(self, new, external_authorized):
        with store.transaction(self.db) as c:
            old = self.policy(c)
            changed_target = False
            if external_authorized:
                target = self.targets.get(new.target)
                if (new.target or new.ntfy.enabled) and target is None:
                    raise ValueError("管理者が許可した送信先を選んでください")
                changed_auth = store.meta(c, "external_revision") != self.auth.revision
                revision = target_revision(target) if target else ""
                changed_target = old.target != new.target or store.meta(c, "target_revision", "") != revision
                store.set_meta(c, "external_revision", self.auth.revision)
                store.set_meta(c, "target_revision", revision)
            else:
                changed_auth = False
                if new.push != old.push or new.ntfy != old.ntfy or new.target != old.target:
                    raise PermissionError
            for channel in CHANNELS:
                previous, setting = getattr(old, channel), getattr(new, channel)
                changed_destination = channel == "ntfy" and changed_target
                if changed_auth or changed_destination or previous.enabled != setting.enabled:
                    store.set_meta(c, f"cursor.{channel}", str(store.latest(c)))
                    c.execute("""UPDATE gui_notice_delivery SET state='cancelled',result='configuration_changed',
                                 updated=?,claim=NULL,lease=NULL
                                 WHERE channel=? AND state IN ('pending','sending')""", (int(self.clock()), channel))
                if (previous.summary != setting.summary or previous.enabled != setting.enabled
                        or new.summary_hours != old.summary_hours or changed_auth or changed_destination):
                    store.set_meta(c, f"summary.{channel}", str(int(self.clock()) + new.summary_hours * 3600))
            store.set_meta(c, "policy", new.model_dump_json())
        self.wake()

    def wake(self):
        if self._wake:
            self._wake.set()

    def start(self):
        self._wake = asyncio.Event()
        self._stopping = False
        self._job = asyncio.create_task(self._loop(), name="codex-gui-notification-delivery")

    async def stop(self):
        self._stopping = True
        self.wake()
        if self._job:
            await self._job
            self._job = None
        for task in (self._probe_task, self._pr_job):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._probe_task = self._pr_job = None

    async def _probe_quota(self):
        try:
            await self.probe()
        except Exception:
            logger.warning("Notification quota check failed")

    async def _loop(self):
        while not self._stopping:
            self._wake.clear()
            try:
                pending = await self.tick()
                now = int(self.clock())
                if self.probe and now >= self._probe_due and (not self._probe_task or self._probe_task.done()):
                    self._probe_due = now + 60
                    with self.db._lock:
                        quota_wait = self.db._conn.execute(
                            "SELECT 1 FROM gui_notices WHERE kind='quota' AND resolved IS NULL LIMIT 1").fetchone()
                    if quota_wait:
                        self._probe_task = asyncio.create_task(self._probe_quota())
                if self.pull_requests and now >= self._pr_due and (not self._pr_job or self._pr_job.done()):
                    self._pr_due = now + 5
                    self._pr_job = asyncio.create_task(self._probe_pr())
            except Exception:
                # Exceptions from transport libraries can embed endpoint URLs or
                # credentials. The worker diagnoses errors by sanitized codes.
                logger.error("Notification worker iteration failed")
                pending = False
            if not pending and not self._stopping:
                try:
                    await asyncio.wait_for(self._wake.wait(), 2)
                except asyncio.TimeoutError:
                    pass

    async def _probe_pr(self):
        try:
            await self.pull_requests.tick()
        except Exception:
            logger.warning("Notification PR check failed")

    def _destinations(self, c, channel, policy, now):
        if channel == "ntfy":
            return [{"id": policy.target, "newest": 0}]
        return c.execute("""SELECT d.* FROM gui_notice_devices d JOIN gui_notice_sessions s ON s.id=d.session
                          WHERE s.expires>? AND s.revision=?""", (now, self.auth.revision)).fetchall()

    def _enqueue(self, c, channel, ids, destinations, due, now):
        c.executemany("""INSERT OR IGNORE INTO gui_notice_delivery(channel,destination,notice,state,due,updated)
                         VALUES (?,?,?,'pending',?,?)""",
                      ((channel, d["id"], notice, due, now) for notice in ids
                       for d in destinations if notice > d["newest"]))

    def test(self, channel, session):
        now = int(self.clock())
        with store.transaction(self.db) as c:
            policy = self.policy(c)
            if not getattr(policy, channel).enabled or not self._authorized(c, channel, policy):
                raise ValueError("先に配信経路を有効にして保存してください")
            dest = self._destinations(c, channel, policy, now)
            if channel == "push":
                dest = [device for device in dest if device["session"] == session]
            if not dest:
                raise ValueError("有効な端末が登録されていません")
            if c.execute("""SELECT 1 FROM gui_notice_delivery d JOIN gui_notices n ON n.id=d.notice
                WHERE d.channel=? AND n.kind='test' AND n.created>? LIMIT 1""", (channel, now - 10)).fetchone():
                raise ValueError("直前のテスト結果をお待ちください")
            notice = c.execute("INSERT INTO gui_notices(kind,created,sendable) VALUES ('test',?,0)", (now,)).lastrowid
            self._enqueue(c, channel, [notice], dest, now, now)
        self.wake()

    def _project(self, c, policy, now):
        backlog = False
        if self.settings.notification_external_disabled:
            latest = str(store.latest(c))
            for channel in CHANNELS:
                if store.meta(c, f"cursor.{channel}") != latest:
                    store.set_meta(c, f"cursor.{channel}", latest)
            c.execute("""UPDATE gui_notice_delivery SET state='cancelled',result='configuration_changed',updated=?
                         WHERE state='pending'""", (now,))
            return False
        for channel in CHANNELS:
            prefs = getattr(policy, channel)
            if not prefs.enabled or not self._authorized(c, channel, policy):
                continue
            cursor = int(store.meta(c, f"cursor.{channel}", "0"))
            rows = c.execute("SELECT * FROM gui_notices WHERE id>? ORDER BY id LIMIT ?", (cursor, _BATCH)).fetchall()
            destinations = self._destinations(c, channel, policy, now)
            for row in rows:
                kind = row["kind"]
                if row["sendable"] and prefs.allows(kind):
                    priority = store.LABELS[kind][0]
                    due = row["created"]
                    window = policy.aggregate_minutes * 60
                    if window and priority in ("warning", "info"):
                        # Fixed windows coalesce independent events. Warnings
                        # also have time to clear before the next window closes.
                        floor = due + 30 if priority == "warning" else due
                        due = (floor // window + 1) * window
                    self._enqueue(c, channel, [row["id"]], destinations, due, now)
            if rows:
                store.set_meta(c, f"cursor.{channel}", str(rows[-1]["id"]))
            backlog |= len(rows) == _BATCH
            summary = int(store.meta(c, f"summary.{channel}", str(now + policy.summary_hours * 3600)))
            if prefs.summary and destinations and now >= summary:
                store.set_meta(c, f"summary.{channel}", str(now + policy.summary_hours * 3600))
                notice = c.execute("INSERT INTO gui_notices(kind,created,sendable) VALUES ('summary',?,0)", (now,)).lastrowid
                self._enqueue(c, channel, [notice], destinations, now, now)
        return backlog

    def _maintenance(self, c, policy, now):
        if self._maintenance_due > now:
            return
        self._maintenance_due = now + 30
        for row in c.execute("""SELECT a.task_id,t.status,t.pid,t.proc_identity FROM gui_notice_activity a
                                JOIN tasks t ON t.id=a.task_id WHERE t.status IN ('running','starting')
                                AND a.phase IN ('thinking','starting') AND t.completion_pending=0
                                AND a.observed<=?
                                AND NOT EXISTS (SELECT 1 FROM gui_notices n WHERE n.task_id=a.task_id
                                                AND n.kind='stalled' AND n.resolved IS NULL)
                                ORDER BY a.observed LIMIT 100""", (now - policy.stall_minutes * 60,)).fetchall():
            if row["status"] == "starting" or (row["proc_identity"] and
                    process_identity(row["pid"]) == row["proc_identity"]):
                store.signal(c, row["task_id"], "stalled", True, now)
        for row in c.execute("SELECT id,task_id FROM gui_notices WHERE kind='dependency' AND resolved IS NULL "
                             "ORDER BY id LIMIT 100").fetchall():
            if not store.impact(c, row["task_id"]):
                c.execute("UPDATE gui_notices SET resolved=? WHERE id=?", (now, row["id"]))
        self._purge(c, "n.created < ?", (now - policy.retention_days * 86400,), limit=500)
        c.execute("""DELETE FROM gui_notice_delivery AS d WHERE updated<? AND state<>'sending'
                     AND (state<>'pending' OR NOT EXISTS (SELECT 1 FROM gui_notices n WHERE n.id=d.notice))""",
                  (now - policy.retention_days * 86400,))
        c.execute("DELETE FROM gui_notice_sessions WHERE expires<=?", (now,))
        if self.auth.current(c):
            c.execute("DELETE FROM gui_notice_sessions WHERE revision<>?", (self.auth.revision,))
        elif not self.auth.enabled:
            c.execute("DELETE FROM gui_notice_sessions")
        c.execute("DELETE FROM gui_notice_devices WHERE session NOT IN (SELECT id FROM gui_notice_sessions)")

    @staticmethod
    def _purge(c, extra, args=(), *, limit=None):
        active = ",".join("?" for _ in ACTIVE)
        selected = f"""SELECT n.id FROM gui_notices n WHERE {extra}
                     AND (n.resolved IS NOT NULL OR n.kind NOT IN ({active}) OR NOT {store.VISIBLE})
                     AND NOT EXISTS (SELECT 1 FROM gui_notice_delivery d WHERE d.notice=n.id AND d.state='sending')"""
        if limit:
            selected += " ORDER BY n.created,n.id LIMIT ?"
            args = (*args, *ACTIVE, limit)
        else:
            args = (*args, *ACTIVE)
        c.execute(f"DELETE FROM gui_notices WHERE id IN ({selected})", args)

    def clear(self):
        with store.transaction(self.db) as c:
            self._purge(c, "1")
            c.execute("DELETE FROM gui_notice_delivery WHERE notice NOT IN (SELECT id FROM gui_notices) AND state<>'sending'")

    def _eligible(self, c, row, policy, now):
        channel, kind = row["channel"], row["kind"]
        if (not kind or not self._authorized(c, channel, policy)
                or (row["task_id"] and not row["task_exists"])
                or (kind in ACTIVE and row["resolved"] is not None)):
            return False
        if kind == "dependency" and not store.impact(c, row["task_id"]):
            return False
        if kind == "test":
            return getattr(policy, channel).enabled
        return getattr(policy, channel).allows(kind)

    def _claim(self, now):
        claimed = []
        with store.transaction(self.db) as c:
            policy = self.policy(c)
            self._maintenance(c, policy, now)
            backlog = self._project(c, policy, now)
            c.execute("""UPDATE gui_notice_delivery SET state=CASE WHEN tries>=? THEN 'failed' ELSE 'pending' END,
                         duplicate=1, result='response_unknown',claim=NULL,lease=NULL,updated=?
                         WHERE state='sending' AND lease<=?""", (_RETRY_LIMIT, now, now))
            night_ends = quiet_end(policy, now)
            rows = c.execute("""SELECT d.*,n.kind,n.task_id,n.resolved,n.created,n.resume_at,t.name,
                                t.id IS NOT NULL AS task_exists FROM gui_notice_delivery d
                                LEFT JOIN gui_notices n ON n.id=d.notice LEFT JOIN tasks t ON t.id=n.task_id
                                WHERE d.state='pending' AND d.due<=? AND NOT EXISTS (
                                  SELECT 1 FROM gui_notice_delivery inflight WHERE inflight.channel=d.channel
                                  AND inflight.destination=d.destination AND inflight.state='sending')
                                ORDER BY d.due,d.notice LIMIT ?""", (now, _BATCH)).fetchall()
            batches = {}
            for row in rows:
                key = row["channel"], row["destination"]
                address = self._address(c, policy, *key, now)
                if address is None or not self._eligible(c, row, policy, now):
                    self._update(c, [row], "cancelled", now, "suppressed")
                    continue
                urgent = store.LABELS[row["kind"]][0] == "action"
                if night_ends and row["kind"] != "test" and not (urgent and policy.urgent_exception):
                    # Re-evaluate while suppressed, including changed settings and cleared conditions.
                    self._update(c, [row], "pending", now, "quiet_hours", due=min(night_ends, now + 60))
                    continue
                # Tests get an independent message even when other notifications are ready.
                batch_key = (*key, row["kind"] if row["kind"] in ("test", "summary") else "")
                if batch_key not in batches:
                    if len(batches) >= 8 or any(k[:2] == key for k in batches):
                        continue
                    batches[batch_key] = []
                batch = batches[batch_key]
                if len(batch) < 20:
                    batch.append(row)
            for (channel, destination, _), batch in batches.items():
                claim = secrets.token_hex(16)
                c.executemany("""UPDATE gui_notice_delivery SET state='sending',claim=?,lease=?,tries=tries+1,updated=?
                                      WHERE channel=? AND destination=? AND notice=?""",
                              ((claim, now + 120, now, channel, destination, row["notice"]) for row in batch))
                claimed.append((channel, destination, claim))
        return claimed, backlog or len(rows) == _BATCH

    def _address(self, c, policy, channel, destination, now):
        if channel == "ntfy":
            return self.targets.get(destination) if destination == policy.target else None
        return c.execute("""SELECT d.* FROM gui_notice_devices d JOIN gui_notice_sessions s ON s.id=d.session
                            WHERE d.id=? AND s.revision=? AND s.expires>?""",
                         (destination, self.auth.revision, now)).fetchone()

    @staticmethod
    def _update(c, rows, state, now, result, *, due=None, duplicate=False):
        c.executemany("""UPDATE gui_notice_delivery SET state=?, result=?, updated=?, due=COALESCE(?,due),
                         duplicate=MAX(duplicate,?), claim=NULL, lease=NULL
                         WHERE channel=? AND destination=? AND notice=?""",
                      ((state, result, now, due, int(duplicate), r["channel"], r["destination"], r["notice"])
                       for r in rows))

    def _payload(self, c, batch, policy, now):
        first = max(batch, key=lambda r: PRIORITY[store.LABELS[r["kind"]][0]])
        priority, message, _ = store.LABELS[first["kind"]]
        kind, task = first["kind"], first["task_id"]
        if len(batch) > 1:
            message += f" ほか {len(batch)-1} 件"
        if kind == "summary":
            counts = c.execute(f"""SELECT count(*) FROM gui_notices n WHERE n.created>? AND n.sendable=1
                                  AND {store.VISIBLE}""", (now - policy.summary_hours * 3600,)).fetchone()[0]
            message += f" {counts} 件"
        if task and kind in ("failed", "dependency", "retry_limit", "authentication"):
            blocked = store.impact(c, task)
            if blocked:
                message += f" 後続 {blocked} 件"
        if policy.include_names and first["name"] and len(batch) == 1:
            message += " " + " ".join(first["name"][:100].split())
        if first["resume_at"] and first["resume_at"] > now:
            message += " 再開見込み " + datetime.fromtimestamp(first["resume_at"], timezone.utc).strftime("%m-%d %H:%M UTC")
        when = datetime.fromtimestamp(first["created"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        suffix = f"/notifications/open/{first['notice']}" if len(batch) == 1 and task else "/notifications"
        return {"body": f"{PRIORITY_TEXT[priority]} · {message}\n{when}", "urgent": priority == "action",
                "url": self.origin + suffix if self.origin else ""}

    async def _deliver(self, channel, destination, claim):
        now = int(self.clock())
        # Recheck current authorization, device, task and policy after claiming,
        # immediately before transport. No lock survives across the await.
        with store.transaction(self.db) as c:
            rows = c.execute("""SELECT d.*,n.kind,n.task_id,n.resolved,n.created,n.resume_at,t.name,
                                       t.id IS NOT NULL AS task_exists FROM gui_notice_delivery d
                                LEFT JOIN gui_notices n ON n.id=d.notice LEFT JOIN tasks t ON t.id=n.task_id
                                WHERE d.channel=? AND d.destination=? AND d.claim=? AND d.state='sending'""",
                             (channel, destination, claim)).fetchall()
            policy = self.policy(c)
            address = self._address(c, policy, channel, destination, now)
            batch = [row for row in rows if address is not None and self._eligible(c, row, policy, now)]
            self._update(c, [r for r in rows if r not in batch], "cancelled", now, "suppressed")
            if not batch:
                return
            payload = self._payload(c, batch, policy, now)
            if channel == "push":
                payload["device"] = destination
            private = store.meta(c, "vapid_private")
        error = None
        try:
            await self.outbound.send(channel, address, payload, private, self.settings.notification_vapid_subject, now)
        except DeliveryError as e:
            error = e
        except Exception:
            error = DeliveryError("transport_error")
        now = int(self.clock())
        with store.transaction(self.db) as c:
            if error and error.expires:
                c.execute("DELETE FROM gui_notice_devices WHERE id=?", (destination,))
            current = c.execute("SELECT * FROM gui_notice_delivery WHERE claim=? AND state='sending'", (claim,)).fetchall()
            for row in current:
                if error is None:
                    self._update(c, [row], "accepted", now, "accepted_duplicate_possible" if row["duplicate"] else "accepted")
                elif error.retry and row["tries"] < _RETRY_LIMIT:
                    delay = max(error.delay, min(3600, 10 * 2 ** (row["tries"] - 1)))
                    self._update(c, [row], "pending", now, error.code, due=now + delay, duplicate=error.ambiguous)
                else:
                    result = f"exhausted_{error.code}" if error.retry else error.code
                    self._update(c, [row], "failed", now, result, duplicate=error.ambiguous)

    async def tick(self):
        claims, backlog = await asyncio.to_thread(self._claim, int(self.clock()))
        if claims:
            await asyncio.gather(*(self._deliver(*claim) for claim in claims))
        return backlog
