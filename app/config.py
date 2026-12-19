"""Runtime settings. Everything can be overridden by environment variables."""
import os
import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def local_hiro_url(value: str) -> str:
    """Navigation only: no public host, credential, or protocol-relative redirect."""
    if not value:
        return ""
    if value != value.strip() or any(ord(c) < 33 for c in value) or "\\" in value:
        raise ValueError("CODEX_GUI_HIRO_URL must be a local HTTP(S) URL or absolute local path")
    parsed = urlsplit(value)
    if value.startswith("/") and not value.startswith("//") and not parsed.netloc:
        return value
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("CODEX_GUI_HIRO_URL must be a credential-free loopback HTTP(S) URL")
    parsed.port  # Reject malformed ports at configuration time.
    return value


@dataclass
class Settings:
    home: Path
    codex_bin: str = "codex"
    # 0 = unlimited. Tasks beyond the limit wait in the "queued" status.
    max_concurrent: int = 0
    # Seconds between SIGTERM and SIGKILL when stopping a task.
    stop_grace_seconds: float = 10.0
    # Seconds between background git-summary refreshes while a task runs.
    git_refresh_seconds: float = 5.0
    # "app-server": one shared `codex app-server`, a Codex thread per task, turn/start per instruction.
    # "exec": the older `codex exec --json` / `codex exec resume` processes (no rate limits, no steering, no compaction).
    backend: str = "app-server"
    # Refuse to run when Codex is not signed in with ChatGPT (subscription) auth, and never hand API keys to Codex.
    subscription_only: bool = True
    # Context Guard: warn when a thread's context reaches this share of the model's window.
    context_warn_percent: int = 80
    # The rate-limit snapshot shown on the dashboard is re-read from Codex at most this often (seconds).
    rate_limit_cache_seconds: float = 30.0
    # Rate-limit history rows from push notifications are written at most this often (seconds).
    rate_limit_history_seconds: float = 300.0
    # Automatic recovery of a task that stopped unexpectedly. New tasks start with these (the form can change them).
    default_auto_retry: bool = True
    default_max_retries: int = 3
    # Seconds to wait before retry 1, 2, 3, ... (the last value is used for any later retry). Never retried back to back.
    retry_backoff_seconds: tuple = (10.0, 30.0, 60.0)
    # How often the scheduler looks at waiting / queued / retry_wait tasks (it also wakes up on every status change).
    scheduler_interval_seconds: float = 2.0
    # Migration freeze: existing workflows keep their scheduler and recovery behavior.
    autopilot_new_starts: bool = False
    hiro_url: str = ""
    notification_owner: str = "owner"
    notification_password_file: str = ""
    notification_external_url: str = ""
    notification_external_disabled: bool = False
    notification_ntfy_targets: str = ""
    notification_github_repos: str = ""
    notification_vapid_subject: str = "mailto:codex-gui@localhost"

    # Autopilot caps are shared across opt-in workflows; existing ordinary tasks retain their settings.
    autopilot_implementation_slots: int = 3
    autopilot_review_slots: int = 1
    autopilot_validator_slots: int = 1
    autopilot_integration_slots: int = 1
    file_max_bytes: int = 100 * 1024 * 1024
    file_store_max_bytes: int = 2 * 1024 * 1024 * 1024
    file_store_max_count: int = 1000
    file_message_max_bytes: int = 400 * 1024 * 1024
    # Compiler caches are shared; ordinary target/build outputs stay isolated in each worktree.
    build_cache_enabled: bool = True
    build_cache_max_gib: int = 20
    # Admission budgets, not filesystem quotas. Keep the GUI available while tasks wait for space.
    storage_min_free_gib: float = 10.0
    storage_task_reserve_gib: float = 2.0

    def __post_init__(self):
        self.hiro_url = local_hiro_url(self.hiro_url)
        if not 1 <= self.build_cache_max_gib <= 1024:
            raise ValueError("CODEX_GUI_BUILD_CACHE_MAX_GIB must be between 1 and 1024")
        for name in ("storage_min_free_gib", "storage_task_reserve_gib"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 <= value <= 1024:
                raise ValueError(f"{name} must be finite and between 0 and 1024 GiB")

    @classmethod
    def from_env(cls) -> "Settings":
        home = Path(os.environ.get("CODEX_GUI_HOME", "~/.local/share/codex-gui")).expanduser()
        return cls(
            home=home,
            file_max_bytes=int(os.environ.get("CODEX_GUI_FILE_MAX_BYTES", str(100 * 1024 * 1024))),
            file_store_max_bytes=int(os.environ.get("CODEX_GUI_FILE_STORE_MAX_BYTES", str(2 * 1024 * 1024 * 1024))),
            file_store_max_count=int(os.environ.get("CODEX_GUI_FILE_STORE_MAX_COUNT", "1000")),
            file_message_max_bytes=int(os.environ.get("CODEX_GUI_FILE_MESSAGE_MAX_BYTES", str(400 * 1024 * 1024))),
            build_cache_enabled=os.environ.get("CODEX_GUI_BUILD_CACHE", "1") != "0",
            build_cache_max_gib=int(os.environ.get("CODEX_GUI_BUILD_CACHE_MAX_GIB", "20")),
            storage_min_free_gib=float(os.environ.get("CODEX_GUI_MIN_FREE_GIB", "10")),
            storage_task_reserve_gib=float(os.environ.get("CODEX_GUI_TASK_RESERVE_GIB", "2")),
            codex_bin=os.environ.get("CODEX_BIN", "codex"),
            max_concurrent=int(os.environ.get("CODEX_GUI_MAX_CONCURRENT", "0")),
            backend=os.environ.get("CODEX_GUI_BACKEND", "app-server"),
            subscription_only=os.environ.get("CODEX_GUI_SUBSCRIPTION_ONLY", "1") != "0",
            context_warn_percent=int(os.environ.get("CODEX_GUI_CONTEXT_WARN_PERCENT", "80")),
            default_auto_retry=os.environ.get("CODEX_GUI_AUTO_RETRY", "1") != "0",
            default_max_retries=int(os.environ.get("CODEX_GUI_MAX_RETRIES", "3")),
            retry_backoff_seconds=tuple(float(x) for x in os.environ.get("CODEX_GUI_RETRY_BACKOFF", "10,30,60").split(",") if x.strip()),
            scheduler_interval_seconds=float(os.environ.get("CODEX_GUI_SCHEDULER_INTERVAL", "2")),
            autopilot_new_starts=os.environ.get("CODEX_GUI_AUTOPILOT_NEW_STARTS", "0") == "1",
            hiro_url=os.environ.get("CODEX_GUI_HIRO_URL", ""),
            notification_owner=os.environ.get("CODEX_GUI_NOTIFICATION_OWNER", "owner"),
            notification_password_file=os.environ.get("CODEX_GUI_NOTIFICATION_PASSWORD_FILE", ""),
            notification_external_url=os.environ.get("CODEX_GUI_NOTIFICATION_EXTERNAL_URL", ""),
            notification_external_disabled=os.environ.get("CODEX_GUI_DISABLE_EXTERNAL_NOTIFICATIONS", "0") == "1",
            notification_ntfy_targets=os.environ.get("CODEX_GUI_NTFY_TARGETS", ""),
            notification_github_repos=os.environ.get("CODEX_GUI_NOTIFICATION_GITHUB_REPOS", ""),
            notification_vapid_subject=os.environ.get("CODEX_GUI_VAPID_SUBJECT", "mailto:codex-gui@localhost"),
            autopilot_implementation_slots=int(os.environ.get("CODEX_GUI_AUTOPILOT_IMPLEMENTATION_SLOTS","3")),
            autopilot_review_slots=int(os.environ.get("CODEX_GUI_AUTOPILOT_REVIEW_SLOTS","1")),
            autopilot_validator_slots=int(os.environ.get("CODEX_GUI_AUTOPILOT_VALIDATOR_SLOTS","1")),
            autopilot_integration_slots=int(os.environ.get("CODEX_GUI_AUTOPILOT_INTEGRATION_SLOTS","1")),
        )

    @property
    def db_path(self) -> Path:
        return self.home / "codex-gui.db"

    @property
    def instructions_path(self) -> Path:
        return self.home / "instructions.md"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def worktrees_dir(self) -> Path:
        return self.home / "worktrees"

    def ensure_dirs(self) -> None:
        for d in (self.home, self.logs_dir, self.worktrees_dir, self.home / "tmp" / "probes"):
            d.mkdir(parents=True, exist_ok=True)
