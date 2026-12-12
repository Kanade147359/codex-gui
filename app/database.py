"""SQLite persistence for tasks and recently used repositories."""
import logging
import json
import sqlite3
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

from .models import (
    DEPENDENCY_FAILED_STATUSES, InvalidTransition, SCHEDULED_CANCELLABLE, SCHEDULED_IDLE_TASK_STATUS, SCHEDULED_OPEN, SCHEDULED_WAITING,
    STATUSES, can_transition, now_iso,
)

log = logging.getLogger(__name__)


class DependencyError(ValueError):
    """A dependency edge that must not exist. `code`: "self" | "duplicate" | "cycle" | "missing"."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code

class ScheduledError(ValueError):
    """A scheduled instruction that must not exist. `code`: "empty" | "self" | "duplicate" | "missing" | "no_task"."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class _Rollback(Exception):
    """Raised inside a transaction to undo it (the conditional UPDATE that had to go with another one did not match)."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS artifact_gc_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dry_run INTEGER NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    released_bytes INTEGER NOT NULL DEFAULT 0,
    report_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repository TEXT NOT NULL,
    worktree TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    prompt TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    reasoning_effort TEXT NOT NULL DEFAULT 'default',
    auto_approval INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    pid INTEGER,
    exit_code INTEGER,
    git_summary TEXT NOT NULL DEFAULT '',
    worktree_removed INTEGER NOT NULL DEFAULT 0,
    branch_deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    codex_thread_id TEXT,
    last_turn_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_repo_created ON tasks(repository, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_name ON tasks(name COLLATE NOCASE);
-- One row per completed Codex turn. The *_tokens columns are that turn's own usage;
-- total_json is the thread total exactly as the CLI reported it (the baseline for the next turn).
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    session INTEGER NOT NULL,
    thread_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    cached_input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_write_input_tokens INTEGER,
    reasoning_output_tokens INTEGER,
    total_json TEXT NOT NULL,
    UNIQUE (task_id, turn)
);
-- Rate-limit snapshots (from account/rateLimits/read and its push updates), so that usage can be analysed later.
-- Display and analysis only: nothing reads this table to steer the number of tasks.
CREATE TABLE IF NOT EXISTS rate_limit_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    reason TEXT NOT NULL,
    task_id TEXT,
    plan_type TEXT,
    limit_id TEXT,
    primary_used_percent REAL,
    primary_window_mins INTEGER,
    primary_resets_at INTEGER,
    secondary_used_percent REAL,
    secondary_window_mins INTEGER,
    secondary_resets_at INTEGER,
    ordinary_usage_allowed INTEGER,
    reached_type TEXT,
    available_resets INTEGER
);
-- Many-to-many prerequisites: task_id starts only after every depends_on_task_id has completed (policy all_success).
-- The edges form a DAG: add_dependencies() refuses self edges, duplicates and anything that would close a cycle.
CREATE TABLE IF NOT EXISTS task_dependencies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (task_id, depends_on_task_id),
    CHECK (task_id != depends_on_task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_dependencies_parent ON task_dependencies (depends_on_task_id);
-- A follow-up turn for the EXISTING Codex thread of `task_id`, sent when every depends_on task has completed AND the
-- thread is idle (see models.SCHEDULED_*). Not a task dependency: the task itself is never made to wait for these.
-- Zero dependency rows = "send when the thread is idle". service_tier is explicit ("default" = Standard, "priority" = Fast).
-- blocked_reason explains blocked / failed / cancelled rows. Order of sending per task: created_at, then id (FIFO).
CREATE TABLE IF NOT EXISTS scheduled_instructions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,
    service_tier TEXT NOT NULL DEFAULT 'default',
    created_at TEXT NOT NULL,
    ready_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    blocked_reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'user'
);
CREATE INDEX IF NOT EXISTS idx_scheduled_instructions_task ON scheduled_instructions (task_id, status);
CREATE TABLE IF NOT EXISTS scheduled_instruction_dependencies (
    scheduled_instruction_id INTEGER NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    UNIQUE (scheduled_instruction_id, depends_on_task_id)
);
CREATE INDEX IF NOT EXISTS idx_scheduled_deps_task ON scheduled_instruction_dependencies (depends_on_task_id);
-- One row per run of a Codex turn (the first run, an instruction, an automatic or manual retry, a restart recovery).
-- Kept apart from `turns`, which is token usage: an interrupted attempt may have no usage at all.
CREATE TABLE IF NOT EXISTS task_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    trigger_kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    exit_code INTEGER,
    result TEXT NOT NULL DEFAULT 'running',
    failure_kind TEXT NOT NULL DEFAULT '',
    failure_message TEXT NOT NULL DEFAULT '',
    codex_thread_id TEXT,
    was_resume INTEGER NOT NULL DEFAULT 0,
    service_tier TEXT,
    reasoning_effort TEXT,
    git_head TEXT,
    git_status TEXT,
    unpushed INTEGER,
    UNIQUE (task_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS idx_task_attempts_task ON task_attempts (task_id);
-- Context-efficiency events of a task: cache misses, large tool outputs, context jumps, compactions, retry-guard stops.
CREATE TABLE IF NOT EXISTS context_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    turn INTEGER,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS context_events_task ON context_events (task_id, id);
-- GUI-wide settings (the configurable thresholds of Cache Health / Tool Output Guard).
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY, filename TEXT NOT NULL, extension TEXT NOT NULL, media_type TEXT NOT NULL,
    width INTEGER NOT NULL, height INTEGER NOT NULL, size INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, prompt TEXT NOT NULL,
    attachment_ids TEXT NOT NULL DEFAULT '[]', kind TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_messages_task ON task_messages(task_id, id);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY, source_task_id TEXT NOT NULL, relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL, size INTEGER NOT NULL, created_at TEXT NOT NULL, revision TEXT NOT NULL DEFAULT '',
    UNIQUE(source_task_id, relative_path, sha256)
);
CREATE TABLE IF NOT EXISTS artifact_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, source_task_id TEXT NOT NULL,
    relative_path TEXT NOT NULL, attachment_id TEXT, artifact_id TEXT,
    UNIQUE(task_id, source_task_id, relative_path)
);
CREATE INDEX IF NOT EXISTS idx_pending_artifact_sources ON artifact_requests(source_task_id)
    WHERE attachment_id IS NULL;
CREATE TABLE IF NOT EXISTS recent_repos (
    path TEXT PRIMARY KEY,
    last_used TEXT NOT NULL
);
"""

TASK_COLUMNS = (
    "id name repository worktree branch base_ref base_sha prompt model reasoning_effort "
    "auto_approval status pid exit_code git_summary worktree_removed branch_deleted "
    "created_at started_at finished_at codex_thread_id last_turn_at "
    "service_tier model_verbosity web_search_enabled web_search_mode sandbox network_access adaptive_reasoning context_guard writable_dirs feature_flags "
    "latest_input_tokens latest_cached_input_tokens latest_output_tokens context_tokens context_window "
    "five_hour_used_before five_hour_used_after weekly_used_before weekly_used_after quota_overlap "
    "last_prompt status_detail failure_source "
    "dependency_policy auto_retry_enabled max_retries retry_count next_retry_at last_failure_kind last_failure_message "
    "last_exit_code last_retry_at pending_turn claimed_by claimed_at worktree_pending checkout_pinned proc_identity "
    "allow_subagents tool_output_preset tool_output_limit skills_preset skills_budget tool_profile tool_profile_config "
    "tool_profile_check cwd_subdir stop_reason compactions last_cache_activity_at last_request_input long_context_ack "
    "task_outcome outcome_reason outcome_source completion_checked_at manual_override manual_override_at manual_override_by "
    "completion_contract completion_checks semantic_result completion_pending "
    "evidence_result evidence_reason approval_source approved_at "
    "provider provider_session_id provider_options provider_usage provider_subagents"
).split()

# Deliberately omit prompts, completion artifacts, tool configuration and process/session state.
TASK_LIST_COLUMNS = (
    "id name repository branch provider model reasoning_effort service_tier status git_summary branch_deleted "
    "created_at started_at finished_at last_turn_at context_tokens context_window context_guard compactions "
    "status_detail task_outcome outcome_reason retry_count max_retries next_retry_at last_failure_message"
).split()
TASK_LIST_SORTS = {
    "created_desc": "created_at DESC, rowid DESC", "created_asc": "created_at, rowid",
    "name_asc": "name COLLATE NOCASE, rowid", "name_desc": "name COLLATE NOCASE DESC, rowid DESC",
    "status": "status, created_at DESC, rowid DESC",
}


def _task_list_filter(repository: str, status: str, q: str) -> tuple[str, list]:
    clauses, params = [], []
    for column, value in (("repository", repository), ("status", status)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    if q.strip():
        pattern = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in ("id", "name", "repository", "branch")) + ")")
        params.extend([pattern] * 4)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params

# Columns added after the first release: (name, definition) applied to databases that lack them.
# service_tier holds Codex's own id: "default" is Standard speed, "priority" is Fast.
TASK_MIGRATIONS = [
    ("provider", "TEXT NOT NULL DEFAULT 'codex' CHECK(provider IN ('codex','claude'))"),
    ("provider_session_id", "TEXT"),
    ("provider_options", "TEXT NOT NULL DEFAULT '{}'"),
    ("provider_usage", "TEXT NOT NULL DEFAULT '{}'"),
    ("provider_subagents", "TEXT NOT NULL DEFAULT '[]'"),
    ("evidence_result", "TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(evidence_result IN ('PASS','FAIL','UNKNOWN'))"),
    ("evidence_reason", "TEXT NOT NULL DEFAULT 'Completion has not been checked.'"),
    ("approval_source", "TEXT NOT NULL DEFAULT ''"), ("approved_at", "TEXT"),
    ("task_outcome", "TEXT NOT NULL DEFAULT 'needs_review' CHECK(task_outcome IN ('success','blocked','needs_input','incomplete','needs_review'))"),
    ("outcome_reason", "TEXT NOT NULL DEFAULT 'Completion has not been checked.'"),
    ("outcome_source", "TEXT NOT NULL DEFAULT 'unverified'"),
    ("completion_checked_at", "TEXT"), ("manual_override", "INTEGER NOT NULL DEFAULT 0"),
    ("manual_override_at", "TEXT"), ("manual_override_by", "TEXT NOT NULL DEFAULT ''"),
    ("completion_contract", "TEXT NOT NULL DEFAULT '{}'"),
    ("completion_checks", "TEXT NOT NULL DEFAULT '[]'"), ("semantic_result", "TEXT NOT NULL DEFAULT ''"),
    ("completion_pending", "INTEGER NOT NULL DEFAULT 0"),
    ("codex_thread_id", "TEXT"), ("last_turn_at", "TEXT"),
    ("service_tier", "TEXT NOT NULL DEFAULT 'default'"),
    ("model_verbosity", "TEXT NOT NULL DEFAULT 'low'"),
    ("web_search_enabled", "INTEGER NOT NULL DEFAULT 0"),
    # "cached" | "live" | "disabled". Empty on tasks that predate it: web_search_enabled then decides (live / disabled).
    ("web_search_mode", "TEXT NOT NULL DEFAULT ''"),
    ("sandbox", "TEXT NOT NULL DEFAULT 'workspace-write'"),
    # Network inside the workspace-write sandbox. Tasks that predate it keep what they had: no network.
    ("network_access", "INTEGER NOT NULL DEFAULT 0"),
    ("adaptive_reasoning", "INTEGER NOT NULL DEFAULT 1"),
    ("context_guard", "INTEGER NOT NULL DEFAULT 1"),
    ("writable_dirs", "TEXT NOT NULL DEFAULT ''"),
    ("feature_flags", "TEXT NOT NULL DEFAULT ''"),
    ("latest_input_tokens", "INTEGER"), ("latest_cached_input_tokens", "INTEGER"), ("latest_output_tokens", "INTEGER"),
    ("context_tokens", "INTEGER"), ("context_window", "INTEGER"),
    ("five_hour_used_before", "REAL"), ("five_hour_used_after", "REAL"),
    ("weekly_used_before", "REAL"), ("weekly_used_after", "REAL"),
    ("quota_overlap", "INTEGER NOT NULL DEFAULT 0"),
    ("last_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("status_detail", "TEXT NOT NULL DEFAULT ''"),
    # "codex": the last turn ended as failed by Codex's own account (not quota); "gui": the GUI / app-server broke.
    ("failure_source", "TEXT NOT NULL DEFAULT ''"),
    # dependencies
    ("dependency_policy", "TEXT NOT NULL DEFAULT 'all_success'"),
    # automatic recovery: retry_count = retries used so far (1 = the first retry is scheduled or ran)
    ("auto_retry_enabled", "INTEGER NOT NULL DEFAULT 1"), ("max_retries", "INTEGER NOT NULL DEFAULT 3"),
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"), ("next_retry_at", "TEXT"),
    ("last_failure_kind", "TEXT NOT NULL DEFAULT ''"), ("last_failure_message", "TEXT NOT NULL DEFAULT ''"),
    ("last_exit_code", "INTEGER"), ("last_retry_at", "TEXT"),
    # JSON of the turn that is queued / running / to be retried: {"prompt", "resume_thread", "thread_id", "kind"}
    ("pending_turn", "TEXT"),
    # which GUI process claimed this queued task (atomic: only one claim succeeds), and when
    ("claimed_by", "TEXT"), ("claimed_at", "TEXT"),
    # Older pending tasks waited for dependencies and follow the ref at first checkout.
    ("worktree_pending", "INTEGER NOT NULL DEFAULT 0"),
    # Only storage or gate deferral preserves the commit validated at submission.
    ("checkout_pinned", "INTEGER NOT NULL DEFAULT 0"),
    # "<boot id>:<start ticks>" of the process `pid` refers to (see procinfo): a bare pid can be reused
    ("proc_identity", "TEXT"),
    # Context Efficiency. Frozen at task creation: the same Codex config goes into every thread/start|resume of the task.
    # allow_subagents defaults to 1 (Codex's own behaviour) so that tasks created before these settings keep running as they were.
    ("allow_subagents", "INTEGER NOT NULL DEFAULT 1"),
    ("tool_output_preset", "TEXT NOT NULL DEFAULT 'default'"), ("tool_output_limit", "INTEGER"),
    ("skills_preset", "TEXT NOT NULL DEFAULT 'default'"), ("skills_budget", "INTEGER"),
    ("tool_profile", "TEXT NOT NULL DEFAULT 'full'"), ("tool_profile_config", "TEXT NOT NULL DEFAULT ''"),
    ("tool_profile_check", "TEXT NOT NULL DEFAULT ''"),   # JSON: what the verification probe measured (or "" = not verified)
    ("cwd_subdir", "TEXT NOT NULL DEFAULT ''"),            # relative sub-directory of the worktree Codex runs in ("" = its root)
    ("stop_reason", "TEXT NOT NULL DEFAULT ''"),           # retry guard: why the last turn must not simply be retried
    ("compactions", "INTEGER NOT NULL DEFAULT 0"),
    ("last_cache_activity_at", "TEXT"),                    # last request that wrote to or read from the prompt cache
    ("last_request_input", "INTEGER"),                     # input size of the latest model request (not the thread total)
    ("long_context_ack", "TEXT NOT NULL DEFAULT ''"),      # long-context zone the user chose to Continue in
]

ATTEMPT_COLUMNS = (
    "task_id attempt_number trigger_kind started_at finished_at exit_code result failure_kind failure_message "
    "codex_thread_id was_resume service_tier reasoning_effort git_head git_status unpushed provider provider_session_id"
).split()

# The two conditions of the dependency policy "all_success", evaluated inside the UPDATE that acts on them so that the
# check and the state change are one atomic step: no parent can change in between, and two evaluators cannot both win.
_ALL_COMPLETED = ("NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
                  "WHERE d.task_id = tasks.id AND (p.status != 'completed' OR p.task_outcome != 'success' OR p.completion_pending != 0))")
_ANY_FAILED = ("EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
               "WHERE d.task_id = tasks.id AND p.status IN (%s))" % ", ".join(f"'{s}'" for s in sorted(DEPENDENCY_FAILED_STATUSES)))

# The same idea for scheduled instructions. `a` is the alias (or table name) of the scheduled_instructions row in the
# statement that uses them. The conditions are part of the UPDATE that acts on them, so a state change and the check
# that justified it are one atomic step (two evaluators, or the scheduler and a request, cannot both win).
_FAILED_LIST = ", ".join(f"'{s}'" for s in sorted(DEPENDENCY_FAILED_STATUSES))


def _si_deps_done(a: str) -> str:
    return ("NOT EXISTS (SELECT 1 FROM scheduled_instruction_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
            f"WHERE d.scheduled_instruction_id = {a}.id AND (p.status != 'completed' OR p.task_outcome != 'success' OR p.completion_pending != 0))")


def _si_deps_failed(a: str) -> str:
    return ("EXISTS (SELECT 1 FROM scheduled_instruction_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
            f"WHERE d.scheduled_instruction_id = {a}.id AND p.status IN ({_FAILED_LIST}))")


_SCHEDULE_READY = ("EXISTS (SELECT 1 FROM scheduled_instructions s WHERE s.task_id = tasks.id "
                   "AND s.id = COALESCE(json_extract(tasks.pending_turn, '$.scheduled_id'), s.id) "
                   f"AND s.status = 'running' AND {_si_deps_done('s')})")


def _si_target_idle(a: str) -> str:
    """The target thread can take a turn now: its task is completed, has a recorded thread and a worktree."""
    return (f"EXISTS (SELECT 1 FROM tasks t WHERE t.id = {a}.task_id AND t.status = '{SCHEDULED_IDLE_TASK_STATUS}' "
            "AND COALESCE(t.provider_session_id, CASE WHEN t.provider='codex' THEN t.codex_thread_id END, '') != '' AND t.worktree_removed = 0 AND t.worktree_pending = 0 AND t.completion_pending = 0)")


def _si_head_of_queue(a: str) -> str:
    """Nothing of the same task is running, and no older instruction of it is ready: the FIFO rule, per thread."""
    return (f"NOT EXISTS (SELECT 1 FROM scheduled_instructions o WHERE o.task_id = {a}.task_id AND "
            f"(o.status = 'running' OR (o.status = 'ready' AND (o.created_at < {a}.created_at OR "
            f"(o.created_at = {a}.created_at AND o.id < {a}.id)))))")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


TURN_COLUMNS = (
    "task_id turn session thread_id created_at input_tokens cached_input_tokens output_tokens "
    "cache_write_input_tokens reasoning_output_tokens total_json "
    "turn_id kind status model reasoning_effort started_at finished_at cache_hit_rate "
    "service_tier verbosity tool_profile requests max_request_input requests_json tool_calls large_tool_outputs "
    "tool_output_tokens_est compactions idle_before_seconds provider"
).split()

# kind: "turn" (an instruction) or "compact" (thread compaction, which also spends tokens).
TURN_MIGRATIONS = [
    ("provider", "TEXT NOT NULL DEFAULT 'codex'"),
    ("turn_id", "TEXT"), ("kind", "TEXT NOT NULL DEFAULT 'turn'"), ("status", "TEXT NOT NULL DEFAULT 'completed'"),
    ("model", "TEXT"), ("reasoning_effort", "TEXT"), ("started_at", "TEXT"), ("finished_at", "TEXT"),
    ("cache_hit_rate", "REAL"),
    # what was REQUESTED for this turn (Standard/Fast can change inside one thread) and what the turn did
    ("service_tier", "TEXT"), ("verbosity", "TEXT"), ("tool_profile", "TEXT"),
    ("requests", "INTEGER"), ("max_request_input", "INTEGER"), ("requests_json", "TEXT"),
    ("tool_calls", "INTEGER"), ("large_tool_outputs", "INTEGER"), ("tool_output_tokens_est", "INTEGER"),
    ("compactions", "INTEGER"), ("idle_before_seconds", "INTEGER"),
]

LIMIT_COLUMNS = (
    "ts reason task_id plan_type limit_id primary_used_percent primary_window_mins primary_resets_at "
    "secondary_used_percent secondary_window_mins secondary_resets_at ordinary_usage_allowed reached_type "
    "available_resets"
).split()


_STORAGE_ACTIVE = """status IN ('starting', 'running')
                     OR (status = 'queued' AND claimed_by IS NOT NULL AND claimed_by != '')"""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self._listeners: list[Callable[[str, str, str], None]] = []
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(tasks)")}
        if columns and "provider" not in columns:
            backup = Path(str(path) + ".pre-providers.bak")
            if not backup.exists():
                self.backup(backup)
        try:
            self._conn.executescript(SCHEMA)
            self._migrate()
        except Exception:
            self._conn.close()
            raise
        self._conn.execute("""CREATE TABLE IF NOT EXISTS completion_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
            actor TEXT NOT NULL, created_at TEXT NOT NULL, previous_outcome TEXT NOT NULL,
            outcome TEXT NOT NULL, reason TEXT NOT NULL)""")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS completion_approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
            semantic_status TEXT NOT NULL, evidence_result TEXT NOT NULL,
            approval_source TEXT NOT NULL, approved_at TEXT NOT NULL, reason TEXT NOT NULL,
            task_outcome TEXT NOT NULL, actor TEXT NOT NULL, completion_checks TEXT NOT NULL)""")
        self._conn.commit()
        from .autopilot.ledger import migrate
        migrate(self)

    def _migrate(self) -> None:
        # A pre-atomic save could have persisted a shorter retention period
        # with the old permission. Never infer consent for that pair.
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("""UPDATE app_settings SET value = 'false'
                WHERE key = 'artifact_gc.auto_delete' AND value = 'true'
                AND NOT EXISTS (SELECT 1 FROM app_settings
                    WHERE key = 'artifact_gc.policy_version' AND value = '1')""")
            for table, migrations in (("tasks", TASK_MIGRATIONS), ("turns", TURN_MIGRATIONS),
                                      ("attachments", [("kind", "TEXT NOT NULL DEFAULT 'image'"),
                                                       ("task_id", "TEXT"), ("sha256", "TEXT NOT NULL DEFAULT ''"),
                                                       ("artifact_id", "TEXT")]),
                                      ("scheduled_instructions", [("attachment_ids", "TEXT NOT NULL DEFAULT '[]'")]),
                                      ("task_attempts", [("provider", "TEXT NOT NULL DEFAULT 'codex'"), ("provider_session_id", "TEXT")])):
                have = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                legacy_completion_upgrade = table == "tasks" and "task_outcome" not in have
                for name, definition in migrations:
                    if name not in have:
                        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                if legacy_completion_upgrade:
                    self._conn.execute("""UPDATE tasks SET task_outcome = 'success', outcome_source = 'legacy',
                        outcome_reason = 'Completed before Completion Gate was introduced.' WHERE status = 'completed'""")
        # claimed_by may only exist after the task migration. Index just the
        # small set reserving space, even when the unclaimed queue is large.
        with self._lock, self._conn:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS idx_storage_active ON tasks(id) WHERE {_STORAGE_ACTIVE}")
        self._migrate_provider_sessions()
        self._migrate_scheduled_retries()

    def _migrate_scheduled_retries(self):
        """An older GUI could queue a manual retry while leaving its instruction failed."""
        from .recovery import RECOVERY_PROMPT
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            rows = self._conn.execute("""SELECT id, status, provider, provider_session_id, codex_thread_id, pending_turn FROM tasks
                WHERE status IN ('queued','starting','running','retry_wait','failed','stopped')
                AND pending_turn IS NOT NULL AND EXISTS (SELECT 1 FROM scheduled_instructions s
                    WHERE s.task_id=tasks.id AND s.started_at IS NOT NULL)""").fetchall()
            for task in rows:
                try:
                    pending = json.loads(task["pending_turn"])
                except (TypeError, ValueError):
                    continue
                if (not isinstance(pending, dict) or "scheduled_launch" in pending or pending.get("started")
                        or pending.get("trigger") not in ("auto_retry", "restart_recovery", "manual_retry")
                        or pending.get("prompt") == RECOVERY_PROMPT):
                    continue
                row = self.legacy_scheduled_retry(dict(task), pending.get("prompt"), pending.get("resume_thread"))
                if not row:
                    continue
                if row["id"] is None and task["status"] in ("queued", "retry_wait"):
                    self._conn.execute("""UPDATE tasks SET status='failed', next_retry_at=NULL,
                        finished_at=?, status_detail='Cannot identify the scheduled instruction for this retry.'
                        WHERE id=?""", (now_iso(), task["id"]))
                if row["status"] == "failed" and task["status"] not in ("failed", "stopped"):
                    self._conn.execute("""UPDATE scheduled_instructions SET status='running',
                        finished_at=NULL, blocked_reason='' WHERE id=? AND status='failed'
                        AND NOT EXISTS (SELECT 1 FROM scheduled_instructions WHERE task_id=? AND status='running')""",
                        (row["id"], task["id"]))
                pending.update(scheduled_launch=True, scheduled_id=row["id"])
                self._conn.execute("UPDATE tasks SET pending_turn=? WHERE id=?", (json.dumps(pending), task["id"]))

    def _migrate_provider_sessions(self):
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS provider_sessions (
                provider TEXT NOT NULL, session_id TEXT NOT NULL, task_id TEXT NOT NULL,
                worktree TEXT NOT NULL, PRIMARY KEY(provider, session_id))""")
            self._conn.execute("""UPDATE tasks SET provider_session_id=codex_thread_id
                WHERE provider='codex' AND provider_session_id IS NULL AND codex_thread_id IS NOT NULL""")
            self._conn.execute("""INSERT OR IGNORE INTO provider_sessions SELECT provider, provider_session_id, id, worktree
                FROM tasks WHERE provider_session_id IS NOT NULL AND provider_session_id != ''""")
            self._conn.execute("UPDATE task_attempts SET provider_session_id=codex_thread_id WHERE provider='codex' AND provider_session_id IS NULL")

    def bind_session(self, task_id: str, session_id: str) -> None:
        """Reserve session ownership and persist its identity atomically. Never reassign a session."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            task = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None:
                raise ValueError("session task does not exist")
            owner = self._conn.execute("SELECT * FROM provider_sessions WHERE provider=? AND session_id=?",
                                       (task["provider"], session_id)).fetchone()
            if owner and (owner["task_id"] != task_id or owner["worktree"] != task["worktree"]):
                raise ValueError("session belongs to another task or worktree")
            self._conn.execute("INSERT OR IGNORE INTO provider_sessions VALUES(?,?,?,?)",
                               (task["provider"], session_id, task_id, task["worktree"]))
            self._conn.execute("UPDATE tasks SET provider_session_id=? WHERE id=?", (session_id, task_id))
            if task["provider"] == "codex":
                self._conn.execute("UPDATE tasks SET codex_thread_id=? WHERE id=?", (session_id, task_id))

    def backup(self, destination: Path) -> None:
        """Consistent SQLite snapshot, including WAL; never copy an open database file.

        Restoration is offline into a separate data directory. No live restore API.
        """
        destination = Path(destination)
        if destination.resolve() == self.path:
            raise ValueError("backup destination must differ from the active database")
        fd, temporary = tempfile.mkstemp(prefix=".codex-gui-backup-", dir=destination.parent)
        os.close(fd)
        try:
            target = sqlite3.connect(temporary)
            try:
                with self._lock:
                    self._conn.backup(target)
            finally:
                target.close()
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def close(self) -> None:
        self._conn.close()

    def override_completion(self, task_id: str, outcome: str, reason: str, actor: str) -> dict:
        """Audit and update the idle task in one transaction. History survives subsequent turns/checks."""
        if outcome not in ("success", "blocked"):
            raise ValueError("invalid manual outcome")
        now = now_iso()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or row["status"] != "completed" or row["completion_pending"]:
                raise ValueError("manual outcome requires a normally completed execution")
            self._conn.execute("""INSERT INTO completion_overrides
                (task_id, actor, created_at, previous_outcome, outcome, reason) VALUES (?, ?, ?, ?, ?, ?)""",
                (task_id, actor, now, row["task_outcome"], outcome, reason))
            self._conn.execute("""UPDATE tasks SET task_outcome = ?, outcome_reason = ?, outcome_source = 'manual',
                manual_override = 1, manual_override_at = ?, manual_override_by = ?, completion_checked_at = ?,
                approval_source = 'manual', approved_at = ?
                WHERE id = ?""", (outcome, reason, now, actor, now, now, task_id))
            self._insert_completion_approval(self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone(), actor)
        self._notify(task_id, "completed", "completed")
        return self.get_task(task_id)

    def completion_overrides(self, task_id: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM completion_overrides WHERE task_id = ? ORDER BY id", (task_id,))]

    def completion_approvals(self, task_id: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM completion_approvals WHERE task_id = ? ORDER BY id", (task_id,))]

    def _insert_completion_approval(self, row, actor="") -> None:
        from .completion import parse_result
        result = parse_result(row["semantic_result"])
        self._conn.execute("""INSERT INTO completion_approvals
            (task_id, semantic_status, evidence_result, approval_source, approved_at, reason,
             task_outcome, actor, completion_checks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (row["id"], result["status"] if result else "UNKNOWN", row["evidence_result"], row["approval_source"],
             row["approved_at"], row["outcome_reason"], row["task_outcome"], actor, row["completion_checks"]))

    def _audit_auto_approval(self, task_id: str, fields: dict) -> None:
        # The release of dependencies and its audit record must commit in the same transaction.
        if fields.get("approval_source") == "auto_evidence" and fields.get("approved_at"):
            from .completion import parse_result
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            result = parse_result(row["semantic_result"])
            if (row["status"] != "completed" or row["task_outcome"] != "success" or
                    row["evidence_result"] != "PASS" or row["completion_pending"] or not result or result["status"] != "SUCCESS"):
                raise ValueError("automatic approval requires a completed, verified success")
            self._insert_completion_approval(row)

    def _execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock, self._conn:
            return self._conn.execute(sql, params)

    def add_status_listener(self, listener: Callable[[str, str, str], None]) -> None:
        """listener(task_id, old_status, new_status) runs after every committed status change (never inside the lock)."""
        self._listeners.append(listener)

    def remove_status_listener(self, listener: Callable[[str, str, str], None]) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify(self, task_id: str, old: str, new: str) -> None:
        for listener in self._listeners:
            try:
                listener(task_id, old, new)
            except Exception:  # a bad listener must not undo or hide a state change that is already committed
                log.exception("status listener failed for %s (%s -> %s)", task_id, old, new)

    def create_task(self, depends_on=(), message=None, artifact_refs=(), **fields) -> dict:
        """Insert a task, and its dependency edges in the same transaction (a task is never visible half-wired)."""
        cols = [c for c in TASK_COLUMNS if c in fields]
        unknown = set(fields) - set(TASK_COLUMNS)
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        if fields.get("status") not in STATUSES:
            raise ValueError(f"invalid status: {fields.get('status')!r}")
        with self._lock, self._conn:
            self._conn.execute(
                f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [fields[c] for c in cols],
            )
            if message is not None:
                self._insert_message(fields["id"], message)
            for ref in artifact_refs:
                self._conn.execute("INSERT INTO artifact_requests (task_id, source_task_id, relative_path) VALUES (?, ?, ?)",
                                   (fields["id"], ref["source_task_id"], ref["path"]))
            if depends_on:
                self._insert_edges(fields["id"], list(depends_on))
        return self.get_task(fields["id"])

    # Images are immutable and deliberately have no delete API: previews, histories and schedules may share them.
    def add_attachment(self, row: dict, limits=None) -> None:
        if limits and row.get("kind") == "file":
            return self.add_file_attachments([row], limits)
        self._execute(f"INSERT INTO attachments ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))

    def add_file_attachments(self, rows, limits) -> None:
        from .attachments import AttachmentError
        with self._lock, self._conn:
            count, size = self.upload_usage()
            if count + len(rows) > limits.file_store_max_count or size + sum(r["size"] for r in rows) > limits.file_store_max_bytes:
                raise AttachmentError("保存ファイル件数または総容量の上限に達しました。")
            for row in rows:
                self._conn.execute(f"INSERT INTO attachments ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))

    def get_artifact(self, aid: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM artifacts WHERE id = ?", (aid,)).fetchone()
            return dict(row) if row else None

    def list_artifacts(self, source_task_id=None) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM artifacts" + (" WHERE source_task_id = ?" if source_task_id else "") + " ORDER BY created_at",
                (source_task_id,) if source_task_id else ())]

    def add_artifact(self, row: dict) -> dict:
        with self._lock, self._conn:
            self._conn.execute(f"INSERT OR IGNORE INTO artifacts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))
            return dict(self._conn.execute("SELECT * FROM artifacts WHERE source_task_id = ? AND relative_path = ? AND sha256 = ?",
                                          (row['source_task_id'], row['relative_path'], row['sha256'])).fetchone())

    def artifact_requests(self, task_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM artifact_requests WHERE task_id = ? ORDER BY id", (task_id,))]

    def get_attachment(self, image_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM attachments WHERE id = ?", (image_id,)).fetchone()
        return dict(row) if row else None

    def _insert_message(self, task_id: str, message: dict) -> None:
        self._claim_files(task_id, message.get("attachment_ids", []))
        self._conn.execute("INSERT INTO task_messages (task_id, prompt, attachment_ids, kind, created_at) VALUES (?, ?, ?, ?, ?)",
                           (task_id, message["prompt"], json.dumps(message.get("attachment_ids", [])), message["kind"], now_iso()))

    def add_message(self, task_id: str, prompt: str, attachment_ids=(), kind="steer") -> None:
        with self._lock, self._conn:
            self._insert_message(task_id, dict(prompt=prompt, attachment_ids=list(attachment_ids), kind=kind))

    def _claim_files(self, task_id: str, ids) -> None:
        from .attachments import AttachmentError
        for aid in ids:
            row = self._conn.execute("SELECT kind, task_id FROM attachments WHERE id = ?", (aid,)).fetchone()
            if row and row["kind"] == "file":
                if row["task_id"] not in (None, task_id):
                    raise AttachmentError("入力ファイルは別のタスクに関連付けられています。")
                self._conn.execute("UPDATE attachments SET task_id = ? WHERE id = ?", (task_id, aid))

    def claim_files(self, task_id: str, ids) -> None:
        with self._lock, self._conn:
            self._claim_files(task_id, ids)

    def attach_pending_files(self, task_id: str, ids, limits=None) -> bool:
        """Attach to an unstarted instruction only, atomically with ownership and history."""
        from .task_manager import _Turn
        with self._lock, self._conn:
            row = self._conn.execute("SELECT status, pending_turn, claimed_by FROM tasks WHERE id = ?", (task_id,)).fetchone()
            turn = _Turn.from_json(row["pending_turn"]) if row else None
            if not row or row["claimed_by"] or row["status"] not in ("waiting_dependencies", "queued", "retry_wait") or not turn or turn.started:
                return False
            combined = list(dict.fromkeys([*turn.attachment_ids, *ids]))
            if limits:
                from .attachments import AttachmentError, MAX_IMAGES, MAX_MESSAGE_BYTES
                records = [self.get_attachment(aid) for aid in combined]
                images = [r for r in records if r and r['kind'] == 'image']
                files = [r for r in records if r and r['kind'] == 'file']
                if (len(images) > MAX_IMAGES or sum(r['size'] for r in images) > MAX_MESSAGE_BYTES or
                        len(files) > 16 or sum(r['size'] for r in files) > limits.file_message_max_bytes):
                    raise AttachmentError('添付件数またはメッセージの合計容量上限を超えています。')
            self._claim_files(task_id, ids)
            turn.attachment_ids = combined
            self._conn.execute("UPDATE tasks SET pending_turn = ? WHERE id = ?", (turn.to_json(), task_id))
            latest = self._conn.execute("SELECT id FROM task_messages WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
            if latest:
                self._conn.execute("UPDATE task_messages SET attachment_ids = ? WHERE id = ?", (json.dumps(turn.attachment_ids), latest["id"]))
            return True

    def input_files(self, task_id: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM attachments WHERE kind = 'file' AND task_id = ? ORDER BY created_at", (task_id,))]

    def upload_usage(self) -> tuple[int, int]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM attachments WHERE kind = 'file'").fetchone()
            return tuple(row)

    def list_messages(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM task_messages WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return [dict(r) | {"attachment_ids": json.loads(r["attachment_ids"])} for r in rows]

    # ---------- dependencies ----------

    def _edges(self) -> dict[str, list[str]]:
        """task id -> the ids it depends on (caller holds the lock)."""
        edges: dict[str, list[str]] = {}
        for r in self._conn.execute("SELECT task_id, depends_on_task_id FROM task_dependencies ORDER BY id"):
            edges.setdefault(r["task_id"], []).append(r["depends_on_task_id"])
        return edges

    def _insert_edges(self, task_id: str, parents: list[str], edges: Optional[dict] = None) -> None:
        """Add task_id -> each parent after checking the whole set. Raises DependencyError and writes nothing then."""
        if len(set(parents)) != len(parents):
            dup = next(p for p in parents if parents.count(p) > 1)
            raise DependencyError(f"duplicate dependency: {dup}", "duplicate")
        if task_id in parents:
            raise DependencyError(f"task {task_id} cannot depend on itself", "self")
        known = {r["id"] for r in self._conn.execute("SELECT id FROM tasks")}
        for p in parents:
            if p not in known:
                raise DependencyError(f"dependency task not found: {p}", "missing")
        edges = self._edges() if edges is None else edges
        have = set(edges.get(task_id, ()))
        for p in parents:
            if p in have:
                raise DependencyError(f"duplicate dependency: {p}", "duplicate")
            path = self._path(edges, p, task_id)
            if path:  # p already (transitively) depends on task_id: task_id -> p would close a loop
                raise DependencyError("dependency cycle: " + " -> ".join([task_id, *path]), "cycle")
        now = now_iso()
        for p in parents:
            self._conn.execute("INSERT INTO task_dependencies (task_id, depends_on_task_id, created_at) VALUES (?, ?, ?)",
                               (task_id, p, now))

    @staticmethod
    def _path(edges: dict[str, list[str]], start: str, target: str) -> Optional[list[str]]:
        """A chain start -> ... -> target following "depends on" edges, or None. Iterative DFS (no recursion limit)."""
        stack = [(start, [start])]
        seen = {start}
        while stack:
            node, path = stack.pop()
            if node == target:
                return path
            for nxt in edges.get(node, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, path + [nxt]))
        return None

    def add_dependencies(self, task_id: str, depends_on: list[str]) -> None:
        with self._lock, self._conn:
            self._insert_edges(task_id, list(depends_on))

    def replace_dependencies(self, task_id: str, depends_on: list[str]) -> None:
        """Set the full prerequisite list of a task in one transaction (the old edges do not count for the cycle check)."""
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            self._conn.execute("DELETE FROM task_dependencies WHERE task_id = ?", (task_id,))
            self._insert_edges(task_id, list(depends_on))

    def dependency_graph_snapshot(self) -> dict:
        """Read saved relationships without changing schedule state or synthesizing dependencies."""
        with self._lock:
            tasks = [dict(r) for r in self._conn.execute(
                "SELECT id, name, repository, status, status_detail FROM tasks ORDER BY created_at, id")]
            # Older experimental data may contain provenance. Never display AI edges as manual settings.
            columns = {r['name'] for r in self._conn.execute('PRAGMA table_info(task_dependencies)')}
            manual = " WHERE source = 'manual'" if 'source' in columns else ''
            initial = [dict(r) for r in self._conn.execute(
                'SELECT task_id, depends_on_task_id FROM task_dependencies' + manual + ' ORDER BY id')]
            saved_schedules = [dict(r) for r in self._conn.execute(
                'SELECT * FROM scheduled_instructions ORDER BY created_at, id')]
            schedules = [r for r in saved_schedules if r['status'] != 'cancelled'
                         and r['created_by'] not in ('ai', 'ai_confirmed', 'dependency_analysis')]
            scheduled_deps = [dict(r) for r in self._conn.execute(
                'SELECT scheduled_instruction_id, depends_on_task_id FROM scheduled_instruction_dependencies ORDER BY rowid')]
        return dict(tasks=tasks, initial=initial, schedules=schedules, scheduled_deps=scheduled_deps,
                    schedule_ids=[r['id'] for r in saved_schedules])

    def dependencies_of(self, task_id: str) -> list[str]:
        with self._lock:
            return [r["depends_on_task_id"] for r in self._conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id = ? ORDER BY id", (task_id,))]

    def dependents_of(self, task_id: str) -> list[str]:
        with self._lock:
            return [r["task_id"] for r in self._conn.execute(
                "SELECT task_id FROM task_dependencies WHERE depends_on_task_id = ? ORDER BY id", (task_id,))]

    def dependency_map(self) -> dict[str, list[str]]:
        with self._lock:
            return self._edges()

    def queue_if_ready(self, task_id: str) -> bool:
        """waiting_dependencies -> queued, only if every prerequisite is completed. True for exactly one caller."""
        return self._guarded(task_id, "waiting_dependencies", "queued", f"AND dependency_policy = 'all_success' AND {_ALL_COMPLETED}",
                             {"claimed_by": None, "claimed_at": None, "status_detail": ""})

    def block_if_failed(self, task_id: str, detail: str) -> bool:
        """waiting_dependencies -> blocked, only if some prerequisite failed, was stopped or is blocked itself."""
        return self._guarded(task_id, "waiting_dependencies", "blocked", f"AND {_ANY_FAILED}",
                             {"status_detail": detail, "finished_at": now_iso()})

    # ---------- atomic claims ----------

    def _guarded(self, task_id: str, old: str, new: str, extra_where: str, fields: dict, message=None) -> bool:
        """UPDATE ... WHERE id = ? AND status = old [AND extra]: one atomic step. True if this call made the change."""
        assignments = ", ".join(f"{k} = ?" for k in {**fields, "status": new})
        guard_params = []
        if "provider" in fields:
            # Never retarget an existing scheduled turn into a different engine.
            extra_where += (" AND (provider = ? OR NOT EXISTS (SELECT 1 FROM scheduled_instructions "
                            f"WHERE task_id=tasks.id AND status IN ({_in(SCHEDULED_OPEN)})))")
            guard_params.append(fields["provider"])
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ? AND status = ? {extra_where}",
                [*fields.values(), new, task_id, old, *guard_params])
            changed = cur.rowcount == 1
            if changed:
                self._audit_auto_approval(task_id, fields)
                if message is not None:
                    self._insert_message(task_id, message)
        if changed:
            self._notify(task_id, old, new)
        return changed

    def transition(self, task_id: str, old: str, new: str, **fields) -> bool:
        """Compare-and-swap of the status: moves old -> new only if the task is still in `old`. False if it was not."""
        if not can_transition(old, new):
            raise InvalidTransition(f"{old} -> {new}")
        unknown = set(fields) - set(TASK_COLUMNS)
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        return self._guarded(task_id, old, new, "", fields)

    def dependencies_ready(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(f"SELECT 1 FROM tasks WHERE id = ? AND {_ALL_COMPLETED}", (task_id,)).fetchone() is not None

    def scheduled_dependencies_ready(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(f"SELECT 1 FROM tasks WHERE id = ? AND {_SCHEDULE_READY}", (task_id,)).fetchone() is not None

    def claim_queued(self, task_id: str, owner: str, check_dependencies: bool = False, check_scheduled: bool = False) -> bool:
        """Claim a queued task for one runner. Of any number of concurrent callers exactly one gets True."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE tasks SET claimed_by = ?, claimed_at = ? WHERE id = ? AND status = 'queued' AND claimed_by IS NULL"
                + (f" AND {_ALL_COMPLETED}" if check_dependencies else "")
                + (f" AND {_SCHEDULE_READY}" if check_scheduled else ""),
                (owner, now_iso(), task_id))
            return cur.rowcount == 1

    def release_claim(self, task_id: str) -> None:
        self._execute("UPDATE tasks SET claimed_by = NULL, claimed_at = NULL WHERE id = ? AND status = 'queued'", (task_id,))

    def storage_active_count(self, exclude_task_id=None) -> int:
        with self._lock:
            return self._conn.execute(
                f"SELECT COUNT(*) FROM tasks INDEXED BY idx_storage_active WHERE ({_STORAGE_ACTIVE}) AND id IS NOT ?",
                (exclude_task_id,)).fetchone()[0]

    def list_tasks_by_status(self, statuses) -> list[dict]:
        statuses = list(statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({', '.join('?' * len(statuses))}) ORDER BY created_at, rowid",
                statuses).fetchall()
        return [dict(r) for r in rows]

    def due_retries(self, now: str) -> list[str]:
        with self._lock:
            return [r["id"] for r in self._conn.execute(
                "SELECT id FROM tasks WHERE status = 'retry_wait' AND (next_retry_at IS NULL OR next_retry_at <= ?) "
                "ORDER BY next_retry_at, rowid", (now,))]

    # ---------- attempts ----------

    def start_attempt(self, **fields) -> int:
        """A new attempt row; the number is task-wide and assigned in the same statement (no gaps, no duplicates)."""
        unknown = set(fields) - set(ATTEMPT_COLUMNS)
        if unknown or "task_id" not in fields:
            raise ValueError(f"bad attempt fields: {sorted(unknown)}")
        cols = [c for c in ATTEMPT_COLUMNS if c in fields and c != "task_id"]
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"INSERT INTO task_attempts (task_id, attempt_number, {', '.join(cols)}) VALUES "
                f"(?, (SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM task_attempts WHERE task_id = ?), {', '.join('?' * len(cols))})",
                [fields["task_id"], fields["task_id"], *[fields[c] for c in cols]])
            return cur.lastrowid

    def update_attempt(self, attempt_id: int, **fields) -> None:
        unknown = set(fields) - set(ATTEMPT_COLUMNS)
        if unknown or not fields:
            raise ValueError(f"bad attempt fields: {sorted(unknown)}")
        self._execute(f"UPDATE task_attempts SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", [*fields.values(), attempt_id])

    def list_attempts(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM task_attempts WHERE task_id = ? ORDER BY attempt_number", (task_id,)).fetchall()
        return [dict(r) for r in rows]

    def open_attempt(self, task_id: str) -> Optional[dict]:
        """The attempt that was started and never finished (the process or the GUI died), if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_attempts WHERE task_id = ? AND finished_at IS NULL ORDER BY attempt_number DESC LIMIT 1",
                (task_id,)).fetchone()
        return dict(row) if row else None

    def get_task(self, task_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list_tasks(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tasks ORDER BY created_at DESC, rowid DESC").fetchall()
        return [dict(r) for r in rows]

    def task_page(self, *, page: int = 1, page_size: int = 10, repository: str = "", status: str = "",
                  q: str = "", sort: str = "created_desc") -> dict:
        """A read snapshot: filter/count in SQL, then materialize only this page and its prerequisites.

        Internal execution and legacy API callers intentionally keep using list_tasks().
        """
        if page < 1 or page_size not in (10, 30, 50) or sort not in TASK_LIST_SORTS or (status and status not in STATUSES):
            raise ValueError("invalid task pagination parameters")
        where, params = _task_list_filter(repository, status, q)
        # BEGIN also pins a snapshot against writers using a separate Database connection.
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            counts = {r["status"]: r["n"] for r in self._conn.execute(
                f"SELECT status, COUNT(*) AS n FROM tasks{where} GROUP BY status", params)}
            total = sum(counts.values())
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            tasks = [dict(r) for r in self._conn.execute(
                f"SELECT {', '.join(TASK_LIST_COLUMNS)} FROM tasks{where} ORDER BY {TASK_LIST_SORTS[sort]} LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size])]
            repos = [r[0] for r in self._conn.execute("SELECT DISTINCT repository FROM tasks ORDER BY repository")]
            ids = [t["id"] for t in tasks]
            latest, edges, by_id, scheduled = {}, {}, {}, {}
            if ids:
                placeholders = ",".join("?" for _ in ids)
                # The UNIQUE(task_id, turn) index makes each latest-turn lookup bounded to that task.
                for tid in ids:
                    row = self._conn.execute("SELECT * FROM turns WHERE task_id = ? ORDER BY turn DESC LIMIT 1", (tid,)).fetchone()
                    if row:
                        latest[tid] = dict(row)
                for row in self._conn.execute(
                    "SELECT d.task_id, p.id, p.name, p.status, p.task_outcome, p.outcome_reason "
                    "FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
                    f"WHERE d.task_id IN ({placeholders}) ORDER BY d.id", ids):
                    edges.setdefault(row["task_id"], []).append(row["id"])
                    by_id[row["id"]] = dict(row)
                scheduled = {r["task_id"]: dict(r) for r in self._conn.execute(
                    "SELECT task_id, COUNT(*) AS pending, SUM(status = 'ready') AS ready FROM scheduled_instructions "
                    f"WHERE task_id IN ({placeholders}) AND status IN ({_in(SCHEDULED_WAITING)}) GROUP BY task_id", ids)}
        return dict(tasks=tasks, counts=counts, total=total, page=page, page_size=page_size, total_pages=pages,
                    repositories=repos, latest=latest, edges=edges, by_id=by_id, scheduled=scheduled)

    def interrupted_task_ids(self, repository: str = "", q: str = "") -> list[str]:
        where, params = _task_list_filter(repository, "interrupted", q)
        with self._lock:
            return [r[0] for r in self._conn.execute(f"SELECT id FROM tasks{where}", params)]

    def update_task(self, task_id: str, **fields) -> dict:
        if "status" in fields:
            raise ValueError("use set_status() to change status")
        if "codex_thread_id" in fields and (fields.get("provider") or self.get_task(task_id)["provider"]) == "codex":
            fields["provider_session_id"] = fields["codex_thread_id"]
        return self._update(task_id, fields)

    def set_status(self, task_id: str, new_status: str, message=None, **fields) -> dict:
        """Change status, enforcing the transition table. Extra fields are written atomically."""
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        old = task["status"]
        if not can_transition(old, new_status):
            raise InvalidTransition(f"{old} -> {new_status}")
        unknown = set(fields) - set(TASK_COLUMNS)
        if unknown or "id" in fields:
            raise ValueError(f"cannot update fields: {sorted(unknown | ({'id'} & set(fields)))}")
        # Compare-and-swap on the old status: a concurrent change (another evaluator, another process) cannot be overwritten.
        if not self._guarded(task_id, old, new_status, "", fields, message):
            raise InvalidTransition(f"{old} -> {new_status}: the task changed concurrently")
        return self.get_task(task_id)

    def _update(self, task_id: str, fields: dict) -> dict:
        unknown = set(fields) - set(TASK_COLUMNS)
        if unknown or "id" in fields:
            raise ValueError(f"cannot update fields: {sorted(unknown | ({'id'} & set(fields)))}")
        if fields:
            assignments = ", ".join(f"{k} = ?" for k in fields)
            with self._lock, self._conn:
                cur = self._conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", [*fields.values(), task_id])
                if cur.rowcount:
                    self._audit_auto_approval(task_id, fields)
        return self.get_task(task_id)

    def touch_repo(self, path: str, when: str) -> None:
        self._execute(
            "INSERT INTO recent_repos (path, last_used) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET last_used = excluded.last_used",
            (path, when),
        )

    def recent_repos(self, limit: int = 10) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT path FROM recent_repos ORDER BY last_used DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [r["path"] for r in rows]

    # ---------- scheduled instructions ----------

    def create_scheduled(self, task_id: str, prompt: str, service_tier: str, depends_on=(), created_by: str = "user", attachment_ids=()) -> dict:
        """Insert an instruction and its dependency rows in one transaction. It starts as waiting_dependencies."""
        prompt = prompt.strip()
        if not prompt and not attachment_ids:
            raise ScheduledError("instruction is required", "empty")
        parents = [str(p) for p in depends_on]
        if len(set(parents)) != len(parents):
            raise ScheduledError(f"duplicate dependency: {next(p for p in parents if parents.count(p) > 1)}", "duplicate")
        if task_id in parents:  # it would wait for the very task it is meant to be sent to
            raise ScheduledError("an instruction cannot depend on its own target task (it waits for the thread to be idle anyway)", "self")
        with self._lock, self._conn:
            known = {r["id"] for r in self._conn.execute("SELECT id FROM tasks")}
            if task_id not in known:
                raise ScheduledError(f"task not found: {task_id}", "no_task")
            for p in parents:
                if p not in known:
                    raise ScheduledError(f"dependency task not found: {p}", "missing")
            self._claim_files(task_id, attachment_ids)
            cur = self._conn.execute(
                "INSERT INTO scheduled_instructions (task_id, prompt, status, service_tier, created_at, created_by, attachment_ids) "
                "VALUES (?, ?, 'waiting_dependencies', ?, ?, ?, ?)", (task_id, prompt, service_tier, now_iso(), created_by, json.dumps(list(attachment_ids))))
            sid = cur.lastrowid
            for p in parents:
                self._conn.execute("INSERT INTO scheduled_instruction_dependencies (scheduled_instruction_id, depends_on_task_id) "
                                   "VALUES (?, ?)", (sid, p))
        return self.get_scheduled(sid)

    def get_scheduled(self, sid: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scheduled_instructions WHERE id = ?", (sid,)).fetchone()
        return dict(row) if row else None

    def list_scheduled(self, task_id: Optional[str] = None, statuses=None) -> list[dict]:
        """Oldest first (the order in which they are sent)."""
        where, params = [], []
        if task_id is not None:
            where.append("task_id = ?")
            params.append(task_id)
        if statuses is not None:
            statuses = list(statuses)
            where.append(f"status IN ({', '.join('?' * len(statuses))})")
            params += statuses
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM scheduled_instructions {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY created_at, id",
                params).fetchall()
        return [dict(r) for r in rows]

    def scheduled_dependencies(self, sid: int) -> list[str]:
        with self._lock:
            return [r["depends_on_task_id"] for r in self._conn.execute(
                "SELECT depends_on_task_id FROM scheduled_instruction_dependencies WHERE scheduled_instruction_id = ? "
                "ORDER BY rowid", (sid,))]

    def scheduled_dependency_failures(self, sid: int) -> list[dict]:
        """The dependencies of an instruction that will never complete by themselves (failed / stopped / blocked)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT p.id, p.name, p.status FROM scheduled_instruction_dependencies d JOIN tasks p ON p.id = d.depends_on_task_id "
                f"WHERE d.scheduled_instruction_id = ? AND p.status IN ({_FAILED_LIST}) ORDER BY d.rowid", (sid,)).fetchall()
        return [dict(r) for r in rows]

    def scheduled_counts(self) -> dict[str, dict]:
        """task id -> {"pending": instructions not sent yet, "ready": those that are ready}, for the dashboard."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, COUNT(*) AS pending, SUM(status = 'ready') AS ready FROM scheduled_instructions "
                f"WHERE status IN ({_in(SCHEDULED_WAITING)}) GROUP BY task_id").fetchall()
        return {r["task_id"]: {"pending": r["pending"], "ready": r["ready"] or 0} for r in rows}

    def advance_scheduled(self, sid: int, blocked_reason: str = "") -> str:
        """Move a not-yet-sent instruction to the state the database says it belongs in; returns its status.

        Each move is one conditional UPDATE (the status it leaves, and what justifies the move, are in the WHERE), so any
        number of callers can run this at once and an instruction only ever takes a step that is true when it is taken:
          dependency failed for good           -> blocked
          all completed, target thread idle    -> ready
          all completed, target thread busy    -> waiting_thread
          some dependency not completed (yet)  -> waiting_dependencies   (also back from ready: a completed task was run again)
        A dependency in retry_wait (or interrupted / waiting-for-quota) is not a failure: the instruction keeps waiting.
        """
        a = "scheduled_instructions"
        now = now_iso()
        waiting = _in(SCHEDULED_WAITING)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE {a} SET status = 'blocked', finished_at = ?, blocked_reason = ? WHERE id = ? AND status IN ({waiting}) "
                f"AND {_si_deps_failed(a)}", (now, blocked_reason, sid))
            self._conn.execute(
                f"UPDATE {a} SET status = 'ready', ready_at = ? WHERE id = ? AND status IN ('waiting_dependencies', 'waiting_thread') "
                f"AND {_si_deps_done(a)} AND {_si_target_idle(a)}", (now, sid))
            self._conn.execute(
                f"UPDATE {a} SET status = 'waiting_thread', ready_at = NULL WHERE id = ? AND status IN ('waiting_dependencies', 'ready') "
                f"AND {_si_deps_done(a)} AND NOT {_si_target_idle(a)}", (sid,))
            self._conn.execute(
                f"UPDATE {a} SET status = 'waiting_dependencies', ready_at = NULL WHERE id = ? AND status IN ('waiting_thread', 'ready') "
                f"AND NOT {_si_deps_done(a)}", (sid,))
        row = self.get_scheduled(sid)
        return row["status"] if row else ""

    def block_scheduled(self, sid: int, reason: str) -> bool:
        """Not-yet-sent -> blocked for a reason that will not heal by itself (e.g. the worktree was deleted)."""
        cur = self._execute(f"UPDATE scheduled_instructions SET status = 'blocked', finished_at = ?, blocked_reason = ? "
                            f"WHERE id = ? AND status IN ({_in(SCHEDULED_WAITING)})", (now_iso(), reason, sid))
        return cur.rowcount == 1

    def ready_scheduled(self) -> list[dict]:
        """The instruction each thread may send next: the oldest ready one of every task that has nothing running."""
        a = "s"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT s.* FROM scheduled_instructions s WHERE s.status = 'ready' AND {_si_head_of_queue(a)} ORDER BY s.created_at, s.id"
            ).fetchall()
        return [dict(r) for r in rows]

    def claim_scheduled(self, sid: int, task_fields: dict, thread_id: str, on_claim=None) -> bool:
        """ready -> running AND the target task completed -> queued, as ONE transaction. True for exactly one caller.

        The instruction row is only taken if it is still ready, nothing of the same task is running or ahead of it, every
        dependency is still completed and the thread is idle; the task row only if it is still `completed` on `thread_id`.
        If either UPDATE does not match, both are undone: the instruction stays as it was and nothing was sent. Because the
        same transaction makes the task `queued` (with the turn in pending_turn), no state exists in which the instruction
        is running while its thread still looks idle, so a second evaluator can never claim a second instruction for it.
        """
        a = "scheduled_instructions"
        unknown = set(task_fields) - set(TASK_COLUMNS)
        if unknown or "status" in task_fields:
            raise ValueError(f"cannot update fields: {sorted(unknown | ({'status'} & set(task_fields)))}")
        row = self.get_scheduled(sid)
        if row is None:
            return False
        assignments = ", ".join(f"{k} = ?" for k in {**task_fields, "status": "queued"})
        try:
            with self._lock, self._conn:
                cur = self._conn.execute(
                    f"UPDATE {a} SET status = 'running', started_at = ? WHERE id = ? AND status = 'ready' "
                    f"AND {_si_head_of_queue(a)} AND {_si_deps_done(a)} AND {_si_target_idle(a)}", (now_iso(), sid))
                if cur.rowcount != 1:
                    raise _Rollback()
                cur = self._conn.execute(
                    f"UPDATE tasks SET {assignments} WHERE id = ? AND status = '{SCHEDULED_IDLE_TASK_STATUS}' AND COALESCE(provider_session_id, CASE WHEN provider='codex' THEN codex_thread_id END) = ?",
                    [*task_fields.values(), "queued", row["task_id"], thread_id])
                if cur.rowcount != 1:
                    raise _Rollback()
                if on_claim is not None:
                    on_claim(self._conn)
                self._insert_message(row["task_id"], dict(prompt=row["prompt"], kind="scheduled_instruction",
                                                         attachment_ids=json.loads(row["attachment_ids"])))
        except _Rollback:
            return False
        self._notify(row["task_id"], SCHEDULED_IDLE_TASK_STATUS, "queued")
        return True

    def legacy_scheduled_retry(self, task, prompt, thread):
        """Prefer a live reservation. Neither creation order nor second-resolution times identify a claim."""
        from .providers import session_id
        if not thread or thread != session_id(task):
            return None
        with self._lock:
            active = self._conn.execute("""SELECT id, status, prompt FROM scheduled_instructions
                WHERE task_id=? AND status='running' LIMIT 2""", (task["id"],)).fetchall()
            if len(active) == 1 and active[0]["prompt"] == prompt:
                return dict(active[0])
            message = self._conn.execute("""SELECT kind, prompt FROM task_messages
                WHERE task_id=? ORDER BY id DESC LIMIT 1""", (task["id"],)).fetchone()
            if not message or message["kind"] != "scheduled_instruction" or message["prompt"] != prompt:
                return None
            matches = self._conn.execute("""SELECT id, status FROM scheduled_instructions
                WHERE task_id=? AND started_at IS NOT NULL AND prompt=? LIMIT 2""",
                (task["id"], prompt)).fetchall()
            if not active and len(matches) == 1 and matches[0]["status"] == "failed":
                return dict(matches[0])
            # Never fall back to an ordinary turn without prerequisite checks.
            return {"id": None, "status": "ambiguous"}

    def retry_scheduled(self, task, sid, prompt, fields):
        """A manual retry before turn start reuses the exact instruction and thread."""
        from .providers import session_id
        if set(fields) - set(TASK_COLUMNS) or task["status"] not in ("failed", "stopped"):
            raise InvalidTransition("invalid scheduled retry")
        task_id = task["id"]
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if sid is None:  # A pending turn saved before instruction IDs were recorded.
                last = self.legacy_scheduled_retry(task, prompt, session_id(task))
                if not last or last["id"] is None:
                    raise InvalidTransition("cannot identify scheduled instruction")
                sid = last["id"]
                fields = {**fields, "pending_turn": json.dumps(dict(json.loads(fields["pending_turn"]), scheduled_id=sid))}
            reservation = self._conn.execute("""UPDATE scheduled_instructions
                SET status = 'running', finished_at = NULL, blocked_reason = ''
                WHERE id = ? AND task_id = ? AND prompt = ? AND status IN ('failed','running')
                AND NOT EXISTS (SELECT 1 FROM scheduled_instructions
                    WHERE task_id = ? AND status = 'running' AND id != ?)""",
                (sid, task_id, prompt, task_id, sid))
            if reservation.rowcount != 1:
                raise InvalidTransition("scheduled reservation changed")
            assignments = ", ".join(f"{key} = ?" for key in fields)
            changed = self._conn.execute(f"""UPDATE tasks SET status = 'queued', {assignments}
                WHERE id = ? AND status = ? AND provider = ?
                  AND COALESCE(provider_session_id, CASE WHEN provider='codex' THEN codex_thread_id END) = ?
                  AND pending_turn = ?""",
                [*fields.values(), task_id, task["status"], task["provider"],
                 session_id(task), task["pending_turn"]])
            if changed.rowcount != 1:
                raise InvalidTransition("task changed during scheduled retry")
        self._notify(task_id, task["status"], "queued")

    def block_unstarted_scheduled(self, sid, task, on_block):
        """A final dependency failure releases the thread without reporting success."""
        reason = "Scheduled instruction blocked before launch by a failed prerequisite."
        try:
            with self._lock, self._conn:
                blocked = self._conn.execute(f"""UPDATE scheduled_instructions SET status = 'blocked',
                    finished_at = ?, blocked_reason = ? WHERE id = ? AND task_id = ? AND status = 'running'
                    AND {_si_deps_failed('scheduled_instructions')}""", (now_iso(), reason, sid, task["id"]))
                if not blocked.rowcount:
                    return
                idle = self._conn.execute("""UPDATE tasks SET status = 'completed', finished_at = ?,
                    task_outcome = 'blocked', outcome_reason = ?, status_detail = ?, pending_turn = NULL
                    WHERE id = ? AND status = 'queued' AND claimed_by IS NULL AND pending_turn = ?""",
                    (now_iso(), reason, reason, task["id"], task["pending_turn"]))
                if not idle.rowcount:
                    raise _Rollback()
                # Keep the record for history, but an unsent instruction must
                # not appear in a future implementation's acceptance criteria.
                self._conn.execute("""UPDATE task_messages SET kind = 'blocked_scheduled_instruction'
                    WHERE id = (SELECT max(id) FROM task_messages WHERE task_id = ?
                        AND kind = 'scheduled_instruction'
                        AND prompt = (SELECT prompt FROM scheduled_instructions WHERE id = ?))""",
                    (task["id"], sid))
                on_block(self._conn, task["id"], reason)
        except _Rollback:
            return
        self._notify(task["id"], "queued", "completed")

    def finish_scheduled(self, sid: int, status: str, reason: str = "") -> bool:
        """running -> completed | failed (the outcome of the turn the instruction started). True if this call did it."""
        if status not in ("completed", "failed"):
            raise ValueError(f"bad final status: {status}")
        cur = self._execute("""UPDATE scheduled_instructions SET status = ?, finished_at = ?, blocked_reason = ?
            WHERE id = ? AND status = 'running' AND NOT EXISTS (SELECT 1 FROM tasks t
                WHERE t.id = scheduled_instructions.task_id AND t.status NOT IN ('completed','failed','stopped'))""",
            (status, now_iso(), reason, sid))
        return cur.rowcount == 1

    def cancel_scheduled(self, sid: int) -> bool:
        """Cancel an instruction that has not been sent. The status condition is in the UPDATE: it cannot beat a claim."""
        cur = self._execute(
            f"UPDATE scheduled_instructions SET status = 'cancelled', finished_at = ?, blocked_reason = 'cancelled by the user' "
            f"WHERE id = ? AND status IN ({_in(SCHEDULED_CANCELLABLE)})", (now_iso(), sid))
        return cur.rowcount == 1

    # ---------- turns (token usage) ----------

    def recommendation_samples(self, since: str, until: str, retry_triggers: tuple) -> list[dict]:
        """One gate outcome per task. Aggregate attempts and usage separately to avoid a cross product."""
        with self._lock:
            rows = self._conn.execute(f"""
                WITH recent AS (
                    SELECT id, model, reasoning_effort, task_outcome, evidence_result,
                           prompt, repository, base_sha, completion_contract, service_tier, status,
                           cwd_subdir, tool_profile, tool_profile_config, sandbox, web_search_mode,
                           network_access, model_verbosity, context_guard, writable_dirs, feature_flags,
                           allow_subagents, tool_output_preset, tool_output_limit, skills_preset, skills_budget,
                           auto_approval, adaptive_reasoning
                    FROM tasks
                    WHERE provider = 'codex' AND status IN ('completed','failed','stopped','interrupted')
                      AND NOT EXISTS (SELECT 1 FROM turns prior WHERE prior.task_id = tasks.id AND prior.provider != 'codex')
                      AND completion_pending = 0 AND manual_override = 0 AND outcome_source != 'legacy'
                      AND coalesce(nullif(completion_checked_at,''), finished_at, created_at) BETWEEN ? AND ?
                ), usage AS (
                    SELECT t.task_id, count(*) AS turns,
                           count(DISTINCT coalesce(t.service_tier, r.service_tier)) AS tiers,
                           min(coalesce(t.service_tier, r.service_tier)) AS tier,
                           min(t.tool_profile) AS actual_tools, min(t.verbosity) AS actual_verbosity,
                           count(DISTINCT coalesce(t.tool_profile, '')) AS profiles,
                           count(DISTINCT coalesce(t.verbosity, '')) AS verbosities,
                           count(DISTINCT t.session) AS sessions,
                           min(t.model) AS model, min(t.reasoning_effort) AS effort,
                           count(DISTINCT coalesce(t.model, '')) AS models,
                           count(DISTINCT coalesce(t.reasoning_effort, '')) AS efforts,
                           sum(input_tokens) AS input_tokens, sum(cached_input_tokens) AS cached_input_tokens,
                           sum(output_tokens) AS output_tokens,
                           CASE WHEN count(reasoning_output_tokens) = count(*)
                                THEN sum(reasoning_output_tokens) END AS reasoning_output_tokens,
                           min(input_tokens >= cached_input_tokens AND cached_input_tokens >= 0
                               AND output_tokens >= 0) AS valid
                    FROM recent r JOIN turns t ON t.task_id = r.id GROUP BY t.task_id
                ), runs AS (
                    SELECT a.task_id, count(*) AS attempts,
                           sum(trigger_kind IN ({", ".join("?" for _ in retry_triggers)})) AS retries,
                           sum(trigger_kind = 'initial') = 1 AND
                               sum(trigger_kind = 'initial' OR trigger_kind IN ({", ".join("?" for _ in retry_triggers)}))
                               = count(*) AS single_request,
                           min(nullif(a.reasoning_effort, 'default')) AS min_effort,
                           max(nullif(a.reasoning_effort, 'default')) AS max_effort,
                           CASE WHEN min(coalesce(julianday(finished_at) - julianday(started_at), -1)) >= 0
                                THEN round(sum(julianday(finished_at) - julianday(started_at)) * 86400) END AS seconds
                    FROM recent r JOIN task_attempts a ON a.task_id = r.id GROUP BY a.task_id
                )
                SELECT r.prompt, r.repository, r.base_sha, r.completion_contract, r.service_tier, r.status,
                       r.cwd_subdir, r.tool_profile, r.tool_profile_config, r.sandbox, r.web_search_mode,
                       r.network_access, r.model_verbosity, r.context_guard, r.writable_dirs, r.feature_flags,
                       r.allow_subagents, r.tool_output_preset, r.tool_output_limit, r.skills_preset, r.skills_budget,
                       r.auto_approval, r.adaptive_reasoning, u.actual_tools, u.actual_verbosity,
                       a.single_request AND u.sessions = 1 AND u.profiles = 1 AND u.verbosities = 1
                           AND (SELECT count(*) FROM task_messages WHERE task_id = r.id) = 1
                           AND EXISTS (SELECT 1 FROM task_messages WHERE task_id = r.id AND kind = 'initial'
                                       AND prompt = r.prompt AND attachment_ids = '[]')
                           AND NOT EXISTS (SELECT 1 FROM artifact_requests WHERE task_id = r.id)
                           AND NOT EXISTS (SELECT 1 FROM task_dependencies WHERE task_id = r.id) AS comparable,
                       coalesce(u.model, r.model) AS model,
                       coalesce(u.effort, r.reasoning_effort) AS effort,
                       r.task_outcome = 'success' AND evidence_result = 'PASS' AS passed,
                       a.retries, a.seconds, u.turns = a.attempts AND u.valid AND u.tiers = 1
                           AND u.tier = r.service_tier AS measured,
                       u.input_tokens, u.cached_input_tokens, u.output_tokens, u.reasoning_output_tokens,
                (u.turns IS NULL OR (u.models = 1 AND u.efforts = 1))
                  AND (a.min_effort IS NULL OR (a.min_effort = a.max_effort
                       AND a.min_effort = coalesce(u.effort, r.reasoning_effort))) AS consistent
                FROM recent r LEFT JOIN usage u ON u.task_id = r.id LEFT JOIN runs a ON a.task_id = r.id
                """, (since, until, *retry_triggers, *retry_triggers)).fetchall()
        return [dict(row) for row in rows]

    def add_turn(self, **fields) -> dict:
        unknown = set(fields) - set(TURN_COLUMNS)
        if unknown or "task_id" not in fields:
            raise ValueError(f"bad turn fields: {sorted(unknown)}")
        cols = [c for c in TURN_COLUMNS if c in fields]
        self._execute(
            f"INSERT INTO turns ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [fields[c] for c in cols],
        )
        return self.list_turns(fields["task_id"])[-1]

    def list_turns(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM turns WHERE task_id = ? ORDER BY turn", (task_id,)).fetchall()
        return [dict(r) for r in rows]

    def list_all_turns(self, since: Optional[str] = None) -> list[dict]:
        """Every turn of every task with the task's model, service tier and approval mode (for Efficiency).
        `since` (UTC ISO, like created_at) keeps only turns recorded at or after it."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT u.*, k.model AS task_model, k.service_tier AS task_tier, k.auto_approval AS task_auto "
                "FROM turns u JOIN tasks k ON k.id = u.task_id WHERE (? IS NULL OR u.created_at >= ?) "
                "ORDER BY u.task_id, u.turn", (since, since)).fetchall()
        return [dict(r) for r in rows]

    def latest_turns(self) -> dict[str, dict]:
        """The newest turn of every task that has one, keyed by task id."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.* FROM turns t JOIN (SELECT task_id, MAX(turn) AS turn FROM turns GROUP BY task_id) m "
                "ON t.task_id = m.task_id AND t.turn = m.turn"
            ).fetchall()
        return {r["task_id"]: dict(r) for r in rows}

    # ---------- context events and settings ----------

    def add_context_event(self, task_id: str, kind: str, severity: str, message: str, ts: str,
                          turn: Optional[int] = None, data: Optional[dict] = None) -> None:
        self._execute("INSERT INTO context_events (task_id, turn, ts, kind, severity, message, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (task_id, turn, ts, kind, severity, message, json.dumps(data, ensure_ascii=False) if data else ""))

    def list_context_events(self, task_id: str, kinds: Optional[list] = None, limit: int = 300) -> list[dict]:
        """Oldest first; the newest `limit` events."""
        where, params = "WHERE task_id = ?", [task_id]
        if kinds:
            where += f" AND kind IN ({', '.join('?' * len(kinds))})"
            params += list(kinds)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM (SELECT * FROM context_events {where} ORDER BY id DESC LIMIT ?) ORDER BY id", [*params, limit]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["data"] = json.loads(d["data"]) if d["data"] else {}
            except ValueError:
                d["data"] = {}
            out.append(d)
        return out

    def count_context_events(self, task_id: str, kind: str) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM context_events WHERE task_id = ? AND kind = ?", (task_id, kind)).fetchone()[0]

    def get_settings(self, prefix: str = "") -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM app_settings WHERE key LIKE ?", (prefix + "%",)).fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        self._execute("INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def set_gc_policy(self, days: int, enabled: bool) -> None:
        self._execute("""INSERT INTO app_settings (key, value) VALUES
            ('artifact_gc.retention_days', ?), ('artifact_gc.auto_delete', ?),
            ('artifact_gc.policy_version', '1')
            ON CONFLICT(key) DO UPDATE SET value = excluded.value""", (str(days), json.dumps(enabled)))

    def delete_setting(self, key: str) -> None:
        self._execute("DELETE FROM app_settings WHERE key = ?", (key,))

    def gc_start(self, dry_run: bool, trigger: str) -> int:
        with self._lock, self._conn:
            # The caller owns the interprocess GC gate; a prior unfinished run was interrupted.
            self._conn.execute("UPDATE artifact_gc_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (now_iso(),))
            return self._conn.execute(
                "INSERT INTO artifact_gc_runs (started_at, dry_run, trigger) VALUES (?, ?, ?)",
                (now_iso(), int(dry_run), trigger)).lastrowid

    @contextmanager
    def gc_delete_guard(self):
        """Serialize the last GC decision and removal with all SQLite writers.

        Use short reservations for the reversible rename and the decision to
        purge the detached tree. Run process and filesystem walks outside.
        """
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def gc_tasks(self) -> list[dict]:
        from .artifact_gc import TASK_SNAPSHOT_SQL
        with self._lock:
            return [dict(row) for row in self._conn.execute(TASK_SNAPSHOT_SQL)]

    def gc_finish(self, run_id: int, report: dict) -> None:
        self._execute("UPDATE artifact_gc_runs SET finished_at = ?, status = ?, released_bytes = ?, report_json = ? WHERE id = ?",
                      (now_iso(), report.get("status", "failed"), report.get("released_bytes", 0), json.dumps(report), run_id))

    def gc_history(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM artifact_gc_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def gc_history_metadata(self, limit: int = 20) -> list[dict]:
        """History without loading megabytes of item-level audit data."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, started_at, finished_at, dry_run, trigger, status, released_bytes "
                "FROM artifact_gc_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def gc_report(self, run_id: int) -> dict | None:
        """Load exactly one audited GC report, on explicit request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, report_json FROM artifact_gc_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def gc_latest_report(self) -> dict | None:
        """Ignore the empty placeholder of an in-progress scan."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, report_json FROM artifact_gc_runs "
                "WHERE report_json != '{}' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    # ---------- rate-limit history ----------

    def add_rate_limits(self, **fields) -> None:
        unknown = set(fields) - set(LIMIT_COLUMNS)
        if unknown or "ts" not in fields or "reason" not in fields:
            raise ValueError(f"bad rate-limit fields: {sorted(unknown)}")
        cols = [c for c in LIMIT_COLUMNS if c in fields]
        self._execute(
            f"INSERT INTO rate_limit_history ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [fields[c] for c in cols],
        )

    def list_rate_limits(self, limit: int = 200, task_id: Optional[str] = None) -> list[dict]:
        """Newest first."""
        where, params = ("WHERE task_id = ?", [task_id]) if task_id else ("", [])
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM rate_limit_history {where} ORDER BY id DESC LIMIT ?", [*params, limit]).fetchall()
        return [dict(r) for r in rows]
