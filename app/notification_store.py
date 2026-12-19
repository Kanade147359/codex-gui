"""Durable user notifications for the single-owner GUI.

Task triggers write alongside the business update, including guarded and scheduled
updates. The delivery worker only reads the committed journal. No Codex log is used.
"""
import json
from contextlib import contextmanager
from urllib.parse import quote

LABELS = {
    "input": ("action", "追加の入力が必要です", "completion-gate"),
    "question": ("action", "Codex からの質問に回答してください", "codex-requests"),
    "approval": ("action", "Codex の操作を確認してください", "codex-requests"),
    "review": ("action", "完了結果の確認が必要です", "completion-gate"),
    "authentication": ("action", "Codex の認証を更新してください", ""),
    "semantic_blocked": ("action", "作業を続けるために確認が必要です", "completion-gate"),
    "failed": ("warning", "タスクが失敗しました", "recovery-section"),
    "retry_limit": ("warning", "自動再試行の上限に達しました", "recovery-section"),
    "scheduled_blocked": ("warning", "予約した指示を実行できません", "schedule-box"),
    "dependency": ("warning", "依存関係により後続タスクが停止しています", "deps-section"),
    "quota": ("warning", "Codex の利用枠を待っています", "quota-banner"),
    "storage": ("warning", "空き容量または inode の確保を待っています", ""),
    "stalled": ("warning", "実行中に進捗が観測されていません", "logs"),
    "process": ("warning", "実行プロセスに異常が発生しました", "recovery-section"),
    "pull_request": ("complete", "タスクのプルリクエストが作成されました", ""),
    "success": ("complete", "タスクが成功しました", "completion-gate"),
    "quota_recovered": ("complete", "Codex の利用枠が回復しました", ""),
    "storage_recovered": ("complete", "タスクの実行に必要な容量が確保されました", ""),
    "resolved": ("complete", "対応事項が解消しました", ""),
    "queued": ("info", "タスクがキューに入りました", ""),
    "started": ("info", "タスクが開始しました", ""),
    "released": ("info", "依存条件を満たしました", "deps-section"),
    "retry": ("info", "再試行を予約しました", "recovery-section"),
    "recovery_started": ("info", "再試行を開始しました", "recovery-section"),
    "recovery_success": ("info", "再試行でタスクが回復しました", "recovery-section"),
    "stopped": ("info", "タスクが停止しました", ""),
    "test": ("info", "テスト通知", ""),
    "summary": ("info", "通知の定期サマリー", ""),
}

NOW = "CAST(strftime('%s','now') AS INTEGER)"
SCHEMA = """
CREATE TABLE IF NOT EXISTS gui_notice_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gui_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    kind TEXT NOT NULL,
    operation TEXT NOT NULL DEFAULT '',
    created INTEGER NOT NULL,
    resolved INTEGER,
    seen INTEGER,
    sendable INTEGER NOT NULL DEFAULT 1,
    resume_at INTEGER
);
CREATE INDEX IF NOT EXISTS gui_notices_unread ON gui_notices(kind,id) WHERE seen IS NULL;
CREATE INDEX IF NOT EXISTS gui_notices_open ON gui_notices(task_id, kind, operation) WHERE resolved IS NULL;
CREATE INDEX IF NOT EXISTS gui_notices_open_kind ON gui_notices(kind,task_id) WHERE resolved IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS gui_notices_operation ON gui_notices(kind, operation)
    WHERE kind IN ('question','approval') AND operation<>'';
CREATE INDEX IF NOT EXISTS gui_notices_age ON gui_notices(created);
CREATE INDEX IF NOT EXISTS gui_notices_success ON gui_notices(id) WHERE kind='success' AND sendable=1;
CREATE TABLE IF NOT EXISTS gui_notice_pr_seen (pr TEXT PRIMARY KEY, task_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS gui_notice_pr_task ON gui_notice_pr_seen(task_id);
CREATE TABLE IF NOT EXISTS gui_notice_success (task_id TEXT PRIMARY KEY, execution TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gui_notice_activity (
    task_id TEXT PRIMARY KEY, phase TEXT NOT NULL, observed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gui_notice_requests (
    operation TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
    attempt INTEGER, turn TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gui_notice_sessions (
    id TEXT PRIMARY KEY, revision TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gui_notice_devices (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, endpoint TEXT NOT NULL UNIQUE,
    public_key TEXT NOT NULL, auth TEXT NOT NULL, name TEXT NOT NULL,
    newest INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gui_notice_delivery (
    channel TEXT NOT NULL, destination TEXT NOT NULL, notice INTEGER NOT NULL,
    state TEXT NOT NULL, due INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
    claim TEXT, lease INTEGER, result TEXT, updated INTEGER NOT NULL,
    duplicate INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(channel, destination, notice)
);
CREATE INDEX IF NOT EXISTS gui_notice_due ON gui_notice_delivery(state, due);
CREATE INDEX IF NOT EXISTS gui_notice_destination ON gui_notice_delivery(channel, destination, state);
CREATE INDEX IF NOT EXISTS gui_notice_delivery_age ON gui_notice_delivery(updated);
CREATE INDEX IF NOT EXISTS gui_notice_delivery_event ON gui_notice_delivery(notice);
"""

# Predicates use the persisted state. In particular a running completion check is
# neither success nor human review, and retry_wait is never a final failure.
_OUTCOME = "{row}.status='completed' AND {row}.completion_pending=0 AND {row}.notice_compact=0"
ACTIVE = {
    "input": _OUTCOME + " AND {row}.task_outcome='needs_input'",
    "review": _OUTCOME + " AND {row}.notice_managed_review=0 AND {row}.task_outcome IN ('needs_review','incomplete')",
    "semantic_blocked": _OUTCOME + """ AND {row}.task_outcome='blocked'
        AND NOT EXISTS (SELECT 1 FROM scheduled_instructions s WHERE s.task_id={row}.id
                        AND s.started_at IS NOT NULL AND s.status='blocked' AND s.finished_at={row}.finished_at)""",
    "authentication": "{row}.status='failed' AND {row}.last_failure_kind='auth'",
    "failed": "{row}.status='failed' AND {row}.last_failure_kind<>'auth' AND {row}.notice_retry_limit=0",
    "retry_limit": "{row}.status='failed' AND {row}.notice_retry_limit=1",
    "quota": "{row}.status='waiting-for-quota'",
    "storage": "{row}.notice_storage_wait=1 AND {row}.status IN ('queued','starting')",
    "process": "{row}.status='retry_wait' AND {row}.notice_process_fault=1",
}
_REVIEW_EVENTS = ("input", "review", "semantic_blocked")
_ACTIONS = tuple(k for k, (priority, _, _) in LABELS.items() if priority == "action")
VISIBLE = "(n.task_id IS NULL OR EXISTS (SELECT 1 FROM tasks WHERE id=n.task_id))"
_EXECUTION = """COALESCE('a:' || (SELECT MAX(id) FROM task_attempts WHERE task_id=NEW.id),
                         't:' || NEW.finished_at, 'legacy')"""
_SUCCESS = _OUTCOME.format(row="NEW") + " AND NEW.task_outcome='success'"
_FAILURES = "'failed','blocked','stopped'"


def _emit(kind, condition, task="NEW.id", columns="", values=""):
    return (f"INSERT INTO gui_notices(task_id,kind,created{columns}) "
            f"SELECT {task},'{kind}',{NOW}{values} WHERE {condition};")


def _triggers():
    inserted = [_emit("queued", "NEW.status IN ('queued','waiting_dependencies')")]
    updated = []
    for kind, predicate in ACTIVE.items():
        new, old = (predicate.format(row=row) for row in ("NEW", "OLD"))
        reset = f"NOT ({new}) AND ({old})"
        # Authentication can be cleared while the task remains failed. A fresh
        # failure after the next execution has a new state transition.
        updated.append(f"""UPDATE gui_notices SET resolved={NOW}
            WHERE task_id=NEW.id AND kind='{kind}' AND resolved IS NULL AND {reset};""")
        entered = f"({new}) AND NOT ({old})"
        metadata = (",resume_at", ",NEW.notice_quota_until") if kind == "quota" else ("", "")
        updated.append(_emit(kind, entered, columns=metadata[0], values=metadata[1]))
        inserted.append(_emit(kind, new, columns=metadata[0], values=metadata[1]))
    actions = ",".join(f"'{k}'" for k in _REVIEW_EVENTS)
    resolved = " OR ".join(f"(({ACTIVE[k].format(row='OLD')}) AND NOT ({ACTIVE[k].format(row='NEW')}))"
                           for k in _REVIEW_EVENTS)
    updated += [
        _emit("resolved", f"({resolved}) AND NEW.completion_pending=0 AND NOT ({_SUCCESS})"
                         f" AND EXISTS(SELECT 1 FROM gui_notices WHERE task_id=NEW.id AND kind IN ({actions}))"),
        _emit("storage_recovered", "OLD.notice_storage_wait=1 AND NEW.notice_storage_wait=0 "
                                    "AND NEW.status IN ('queued','starting','running')"),
        _emit("queued", "NEW.status='queued' AND OLD.status NOT IN ('queued','starting')"),
        _emit("released", "NEW.status='queued' AND OLD.status='waiting_dependencies'"),
        _emit("started", "NEW.status='running' AND OLD.status<>'running'"),
        _emit("retry", "(NEW.status='retry_wait' AND OLD.status<>'retry_wait') OR "
                       "(NEW.status='queued' AND OLD.status IN ('failed','interrupted','waiting-for-quota') "
                       "AND NEW.last_retry_at IS NOT OLD.last_retry_at)"),
        _emit("recovery_started", "NEW.status='running' AND OLD.status<>'running' "
                                  "AND NEW.last_retry_at IS NOT NULL AND NEW.retry_count>0"),
        _emit("stopped", "NEW.status='stopped' AND OLD.status<>'stopped'"),
    ]
    fresh = f"{_SUCCESS} AND NOT EXISTS (SELECT 1 FROM gui_notice_success WHERE task_id=NEW.id AND execution={_EXECUTION})"
    updated += [_emit("success", fresh), _emit("recovery_success", f"{fresh} AND NEW.retry_count>0"),
                f"""INSERT OR REPLACE INTO gui_notice_success(task_id,execution)
                    SELECT NEW.id,{_EXECUTION} WHERE ({fresh});"""]
    # A stopped prerequisite has no fault notification of its own. Roots with a
    # final failure already have an alert; its impact is calculated at delivery.
    updated += [f"""INSERT INTO gui_notices(task_id,kind,created)
      SELECT root.id,'dependency',{NOW} FROM (
        WITH RECURSIVE upstream(id,status) AS (
          SELECT p.id,p.status FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id
          WHERE d.task_id=NEW.id AND p.status IN ({_FAILURES})
          UNION
          SELECT p.id,p.status FROM upstream u JOIN task_dependencies d ON d.task_id=u.id
          JOIN tasks p ON p.id=d.depends_on_task_id WHERE u.status='blocked' AND p.status IN ({_FAILURES})
        ) SELECT id,status FROM upstream
      ) root
      WHERE NEW.status='blocked' AND OLD.status<>'blocked' AND root.status IN ('failed','stopped')
        AND NOT EXISTS (SELECT 1 FROM gui_notices n WHERE n.task_id=root.id
                        AND n.kind IN ('failed','retry_limit','authentication','dependency')
                        AND n.resolved IS NULL AND n.sendable=1);""",
        f"""UPDATE gui_notices SET resolved={NOW} WHERE task_id=NEW.id AND kind='dependency'
             AND resolved IS NULL AND OLD.status IN ({_FAILURES}) AND NEW.status NOT IN ({_FAILURES});""",
        f"""UPDATE gui_notices SET resolved={NOW} WHERE task_id=NEW.id AND kind='stalled'
             AND resolved IS NULL AND OLD.status<>NEW.status;
            DELETE FROM gui_notice_activity WHERE task_id=NEW.id AND OLD.status<>NEW.status;"""]
    return (
        ("task_insert", "AFTER INSERT", "".join(inserted)),
        ("task_state", "AFTER UPDATE OF status,task_outcome,completion_pending,notice_storage_wait,notice_managed_review ON tasks "
                       "WHEN OLD.status IS NOT NEW.status OR OLD.task_outcome IS NOT NEW.task_outcome OR "
                       "OLD.completion_pending IS NOT NEW.completion_pending OR "
                       "OLD.notice_storage_wait IS NOT NEW.notice_storage_wait OR "
                       "OLD.notice_managed_review IS NOT NEW.notice_managed_review", "".join(updated)),
        ("scheduled_state", "AFTER UPDATE OF status ON scheduled_instructions WHEN OLD.status<>NEW.status",
         f"""INSERT INTO gui_notices(task_id,kind,created)
             SELECT p.id,'dependency',{NOW}
             FROM scheduled_instruction_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id
             WHERE d.scheduled_instruction_id=NEW.id AND NEW.status='blocked' AND p.status IN ({_FAILURES})
               AND NOT EXISTS (SELECT 1 FROM gui_notices n WHERE n.task_id=p.id AND n.resolved IS NULL
                 AND n.sendable=1 AND n.kind IN ('failed','retry_limit','authentication','dependency'));
             INSERT INTO gui_notices(task_id,kind,created,operation)
             SELECT NEW.task_id,'scheduled_blocked',{NOW},CAST(NEW.id AS TEXT)
             WHERE NEW.status='blocked' AND NOT EXISTS (
                 SELECT 1 FROM scheduled_instruction_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id
                 WHERE d.scheduled_instruction_id=NEW.id AND p.status IN ({_FAILURES}));
             UPDATE gui_notices SET resolved={NOW} WHERE NEW.status='cancelled' AND OLD.status='blocked'
               AND kind='scheduled_blocked' AND operation=CAST(NEW.id AS TEXT) AND resolved IS NULL;"""),
        ("task_delete", "AFTER DELETE", """DELETE FROM gui_notice_success WHERE task_id=OLD.id;
               DELETE FROM gui_notice_pr_seen WHERE task_id=OLD.id;
               DELETE FROM gui_notice_activity WHERE task_id=OLD.id;
               DELETE FROM gui_notice_requests WHERE task_id=OLD.id;"""),
    )


def install(db):
    with db._lock:
        db._conn.executescript(SCHEMA)
        with db._conn as c:
            c.execute("BEGIN IMMEDIATE")
            for name, when, body in _triggers():
                clause = when if " ON " in when else when + " ON tasks"
                c.execute(f"CREATE TRIGGER IF NOT EXISTS gui_notice_{name} {clause} BEGIN {body} END")
            if c.execute("INSERT OR IGNORE INTO gui_notice_meta VALUES ('installed','1')").rowcount:
                for kind, predicate in ACTIVE.items():
                    c.execute(f"""INSERT INTO gui_notices(task_id,kind,created,sendable)
                        SELECT id,?,{NOW},0 FROM tasks WHERE {predicate.format(row='tasks')}""", (kind,))
                c.execute(f"""INSERT OR IGNORE INTO gui_notice_success(task_id,execution)
                    SELECT id,COALESCE('a:' || (SELECT MAX(id) FROM task_attempts WHERE task_id=tasks.id),
                         't:' || finished_at,'legacy') FROM tasks WHERE {_SUCCESS.replace('NEW.', 'tasks.')}""")


@contextmanager
def transaction(db):
    with db._lock, db._conn as c:
        c.execute("BEGIN IMMEDIATE")
        yield c


def meta(c, key, default=None):
    row = c.execute("SELECT value FROM gui_notice_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(c, key, value):
    c.execute("INSERT OR REPLACE INTO gui_notice_meta VALUES (?,?)", (key, value))


def latest(c):
    row = c.execute("SELECT seq FROM sqlite_sequence WHERE name='gui_notices'").fetchone()
    return row[0] if row else 0


def impact(c, task_id):
    return c.execute(f"""WITH RECURSIVE blocked(id) AS (
        SELECT ? UNION
        SELECT d.task_id FROM blocked b JOIN task_dependencies d ON d.depends_on_task_id=b.id
        JOIN tasks t ON t.id=d.task_id AND t.status='blocked')
        SELECT (SELECT COUNT(*)-1 FROM blocked) +
               (SELECT COUNT(DISTINCT s.id) FROM blocked b JOIN scheduled_instruction_dependencies d
                ON d.depends_on_task_id=b.id JOIN scheduled_instructions s ON s.id=d.scheduled_instruction_id
                JOIN tasks t ON t.id=s.task_id WHERE s.status='blocked')""", (task_id,)).fetchone()[0]


def _visible_policy(policy):
    return [k for k in policy.events if policy.allows(k)] + (["test"] if policy.enabled else [])


def count(db, policy):
    with db._lock:
        kinds = _visible_policy(policy)
        marks = ",".join("?" for _ in kinds)
        return db._conn.execute(f"SELECT count(*) FROM gui_notices n WHERE seen IS NULL AND {VISIBLE} "
                                f"AND kind IN ({marks})", kinds).fetchone()[0]


def listing(db, before, action, limit, policy):
    kinds = _visible_policy(policy)
    filters = ["n.id<?", VISIBLE, f"n.kind IN ({','.join('?' for _ in kinds)})"]
    args = [before, *kinds]
    if action:
        filters += ["n.resolved IS NULL", f"n.kind IN ({','.join('?' for _ in _ACTIONS)})"]
        args.extend(_ACTIONS)
    with db._lock:
        c = db._conn
        rows = c.execute(f"""SELECT n.*, t.name FROM gui_notices n LEFT JOIN tasks t ON t.id=n.task_id
                WHERE {' AND '.join(filters)} ORDER BY n.id DESC LIMIT ?""", (*args, limit + 1)).fetchall()
        items = [present(c, row) for row in rows[:limit]]
    return {"items": items, "next": items[-1]["id"] if len(rows) > limit else None}


def present(c, row):
    priority, message, anchor = LABELS[row["kind"]]
    task = row["task_id"]
    affected = (impact(c, task) if task and row["resolved"] is None
                and row["kind"] in ("failed", "retry_limit", "dependency", "authentication") else 0)
    task_path = f"/tasks/{quote(task, safe='')}" if task and row["kind"] == "authentication" else None
    return {"id": row["id"], "kind": row["kind"], "priority": priority, "message": message,
            "task": row["name"], "affected": affected, "created": row["created"], "seen": row["seen"],
            "resolved": row["resolved"], "resume_at": row["resume_at"], "path": path(task, row["kind"], anchor),
            "task_path": task_path}


def path(task, kind, anchor=None):
    if kind == "authentication":
        return "/#codex-login"
    if not task:
        return "/storage" if kind in ("storage", "storage_recovered") else "/notifications"
    anchor = LABELS[kind][2] if anchor is None else anchor
    return f"/tasks/{quote(task, safe='')}" + (f"#{anchor}" if anchor else "")


def mark_read(db, ids, now):
    with transaction(db) as c:
        marks = ",".join("?" for _ in ids)
        c.execute(f"UPDATE gui_notices AS n SET seen=? WHERE seen IS NULL AND id IN ({marks}) AND {VISIBLE}",
                  (now, *ids))


def signal(c, task, kind, active, now, *, operation="", recovered=None, resume_at=None):
    """Apply a structured condition as an edge. Resolve and recur with a new journal ID."""
    if active:
        c.execute("""INSERT INTO gui_notices (task_id,kind,operation,created,resume_at)
            SELECT ?,?,?,?,? WHERE NOT EXISTS (
              SELECT 1 FROM gui_notices WHERE task_id IS ? AND kind=? AND operation=? AND resolved IS NULL)""",
                  (task, kind, operation, now, resume_at, task, kind, operation))
    elif c.execute("""UPDATE gui_notices SET resolved=? WHERE task_id IS ? AND kind=? AND operation=? AND resolved IS NULL""",
                   (now, task, kind, operation)).rowcount and recovered:
        c.execute("INSERT INTO gui_notices(task_id,kind,created) VALUES (?,?,?)", (task, recovered, now))


def _resolve_account_notice(db, kind, recovery, now):
    with db._lock, db._conn as c:
        if c.execute("SELECT 1 FROM gui_notices WHERE kind=? AND resolved IS NULL LIMIT 1", (kind,)).fetchone():
            changed = c.execute("UPDATE gui_notices SET resolved=? WHERE kind=? AND resolved IS NULL",
                                (now, kind)).rowcount
            if changed:
                c.execute("INSERT INTO gui_notices(kind,created) VALUES (?,?)", (recovery, now))


def quota_available(db, now):
    _resolve_account_notice(db, "quota", "quota_recovered", now)


def quota_unavailable(db, now, resume_at):
    with db._lock, db._conn as c:
        c.execute("""INSERT INTO gui_notices(task_id,kind,created,resume_at)
                     SELECT t.id,'quota',?,? FROM tasks t WHERE t.status='waiting-for-quota'
                     AND NOT EXISTS (SELECT 1 FROM gui_notices n WHERE n.task_id=t.id
                                     AND n.kind='quota' AND n.resolved IS NULL)""", (now, resume_at))
        if resume_at:
            c.execute("UPDATE gui_notices SET resume_at=? WHERE kind='quota' AND resolved IS NULL AND resume_at IS NOT ?",
                      (resume_at, resume_at))


def auth_available(db, now):
    _resolve_account_notice(db, "authentication", "resolved", now)


def observe(db, task_id, phase, now):
    with db._lock, db._conn as c:
        c.execute("""INSERT INTO gui_notice_activity VALUES (?,?,?) ON CONFLICT(task_id)
                  DO UPDATE SET observed=excluded.observed,phase=excluded.phase""", (task_id, phase, now))
        c.execute("UPDATE gui_notices SET resolved=? WHERE task_id=? AND kind='stalled' AND resolved IS NULL",
                  (now, task_id))


def open_request(db, operation, task_id, kind, attempt, turn, now):
    with transaction(db) as c:
        count = c.execute("""INSERT OR IGNORE INTO gui_notices(task_id,kind,operation,created)
                              VALUES (?,?,?,?)""", (task_id, kind, operation, now)).rowcount
        if count:
            c.execute("INSERT INTO gui_notice_requests VALUES (?,?,?,?,?)", (operation, task_id, kind, attempt, turn))
        return bool(count)


def close_requests(db, operations, now, *, answered=False):
    if not operations:
        return
    with transaction(db) as c:
        for operation in operations:
            row = c.execute("SELECT * FROM gui_notice_requests WHERE operation=?", (operation,)).fetchone()
            if row:
                signal(c, row["task_id"], row["kind"], False, now, operation=operation,
                       recovered="resolved" if answered else None)
                c.execute("DELETE FROM gui_notice_requests WHERE operation=?", (operation,))


def orphan_requests(db, now):
    with transaction(db) as c:
        c.execute("""UPDATE gui_notices SET resolved=? WHERE resolved IS NULL AND operation IN
                  (SELECT operation FROM gui_notice_requests)""", (now,))
        c.execute("DELETE FROM gui_notice_requests")
