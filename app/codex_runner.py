"""Launching `codex exec --json` and turning its JSONL output into log entries.

Tests replace CodexRunner.build_command to run a fake program instead of codex.
"""
import asyncio
import json
import os
import signal
import tempfile
from pathlib import Path
from typing import Optional

from .attachments import AttachmentError

from .appserver import subscription_env
from .build_environment import MANAGED_VARIABLES
from .ctx_config import efficiency_config, task_cwd
from .completion import SCHEMA_PATH

# One JSONL line from codex can contain a lot of command output.
STREAM_LIMIT = 32 * 1024 * 1024
MESSAGE_MAX_CHARS = 2000


WEB_SEARCH_MODES = ("cached", "live", "disabled")


def task_build_env(task: dict) -> dict:
    if task.get("sandbox") != "workspace-write":
        return {}
    # Runtime build configuration must not become a second route for credentials
    # that subscription_env deliberately removes from the process environment.
    return {name: value for name, value in task.get("build_env", {}).items()
            if name in MANAGED_VARIABLES and isinstance(value, str)}


def web_search_mode(task: dict) -> str:
    """cached / live / disabled. A task from before the mode existed has only the on/off flag (on meant live)."""
    mode = task.get("web_search_mode")
    if mode in WEB_SEARCH_MODES:
        return mode
    return "live" if task.get("web_search_enabled") else "disabled"


def task_config(task: dict) -> dict:
    """The Codex config keys (dotted paths) a task pins, shared by both backends so they behave alike.

    Everything here is fixed per task on purpose: changing model, effort, tier, sandbox, web search or tools inside a
    task would change the prompt prefix and lower cache reuse. Auto-approval and the sandbox are not here: the
    app-server takes them as parameters and `codex exec` as flags.
    """
    cfg = {
        "model_verbosity": task["model_verbosity"],
        "web_search": web_search_mode(task),
    }
    if task["reasoning_effort"] not in ("", "default"):
        cfg["model_reasoning_effort"] = task["reasoning_effort"]
    # Context Efficiency (tool output cap, nested agents, skills budget, tool profile): frozen per task, see ctx_config.
    cfg.update(efficiency_config(task))
    dirs = [d.strip() for d in (task.get("writable_dirs") or "").splitlines() if d.strip()]
    if task.get("sandbox") == "workspace-write":
        # Per-thread shell settings also work with the shared app-server. Keep
        # values scalar: JSON objects are not valid TOML inline tables for -c.
        for name, value in task_build_env(task).items():
            cfg[f"shell_environment_policy.set.{name}"] = value
        dirs.extend(task.get("build_writable_roots", []))
    if task.get("cwd_subdir"):
        dirs.append(task["worktree"])  # a sub-directory as cwd must not shrink what Codex may write: the whole worktree stays writable
    if dirs:
        cfg["sandbox_workspace_write.writable_roots"] = list(dict.fromkeys(dirs))
    if task.get("network_access") and task.get("sandbox") == "workspace-write":
        # Without it the workspace-write sandbox has no network at all (git fetch / push, gh, package installs fail).
        cfg["sandbox_workspace_write.network_access"] = True
    for flag in (task.get("feature_flags") or "").replace(",", " ").split():
        cfg[f"features.{flag}"] = True
    return cfg


def nested(flat: dict) -> dict:
    """{"a.b": 1} -> {"a": {"b": 1}} (the app-server takes config as an object, `codex -c` as dotted keys)."""
    out: dict = {}
    for key, value in flat.items():
        node = out
        *parents, leaf = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return out


def approval_params(task: dict) -> dict:
    """approvalPolicy / approvalsReviewer / sandbox of thread/start|resume for a task.

    Auto approval = `codex exec --approve-for-me`: requests go to the automatic reviewer inside the sandbox
    ("on-request" + "auto_review"). Without it nothing may ask a human (this GUI has no prompt), so the policy is
    "never": the sandbox still applies and commands that need an escalation simply fail.
    The sandbox is always one of the two safe modes; danger-full-access is never requested.
    """
    if task["auto_approval"]:
        return {"approvalPolicy": "on-request", "approvalsReviewer": "auto_review", "sandbox": task["sandbox"]}
    return {"approvalPolicy": "never", "approvalsReviewer": "user", "sandbox": task["sandbox"]}


class CodexRunner:
    def __init__(self, codex_bin: str = "codex", subscription_only: bool = True):
        self.codex_bin = codex_bin
        self.subscription_only = subscription_only
        # Common working instructions, given to a NEW session only (a resumed one already has them).
        self.instructions = ""
        self.temporary_dir: Optional[Path] = None
        self._image_support = set()

    def build_command(self, task: dict, resume_thread: Optional[str] = None) -> list[str]:
        """argv for one turn of a task. The prompt is NOT in argv: it is written to stdin ("-").

        A first turn is `codex exec ...`; a later turn is `codex exec ... resume <thread> -`, which continues
        the same Codex thread so its prompt cache stays warm. Verified with codex-cli 0.159.2: `resume` has no
        -C / --approve-for-me of its own, but accepts them in front of the subcommand, so both turn kinds get
        the identical options (model, effort, approval and cwd must not drift inside one task).
        No daemon flag is passed: Codex decides how it reaches its shared app-server.
        """
        cmd = [self.codex_bin, "exec", "--json", "-C", task_cwd(task)]
        if task["auto_approval"] and task["sandbox"] == "workspace-write":
            # Automatic review inside the workspace-write sandbox. Never the dangerous bypass flag.
            cmd.append("--approve-for-me")
        else:
            cmd += ["-s", task["sandbox"]]
        if task["model"]:
            cmd += ["--model", task["model"]]
        config = {"service_tier": task["service_tier"], **task_config(task)}
        if self.instructions and not resume_thread:
            config["developer_instructions"] = self.instructions
        for key, value in config.items():
            cmd += ["-c", f"{key}={json.dumps(value)}"]  # a JSON scalar/list is valid TOML
        if not resume_thread:
            cmd += ["--output-schema", str(SCHEMA_PATH)]
        if resume_thread:
            cmd += ["resume", resume_thread]
        for path in task.get("image_paths", []):
            cmd += ["--image", path]
        # exec --image accepts multiple values; terminate options so stdin's '-' stays the prompt.
        if task.get("image_paths"):
            cmd.append("--")
        cmd.append("-")
        return cmd

    async def check_image_support(self, backend: str, resume: bool = False) -> None:
        """Probe the configured executable, once per input mode. Never silently downgrade to text."""
        if Path(self.codex_bin).suffix.lower() == ".exe" and os.name != "nt":
            raise AttachmentError("WSL内の画像はWindows版codex.exeに直接渡せません。WSL内のCodex CLIをCODEX_BINに指定してください。")
        key = (self.codex_bin, backend, resume)
        if key in self._image_support:
            return
        try:
            with tempfile.TemporaryDirectory(prefix="codex-gui-images-", dir=self.temporary_dir) as directory:
                if backend == "exec":
                    args = [self.codex_bin, "exec", *(["resume"] if resume else []), "--help"]
                else:
                    args = [self.codex_bin, "app-server", "generate-json-schema", "--out", directory]
                proc = await asyncio.create_subprocess_exec(*args, env=subscription_env(self.subscription_only),
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    stdout, _ = await asyncio.wait_for(proc.communicate(), 20)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    proc.kill()
                    await proc.wait()
                    raise
                if backend == "exec":
                    supported = b"--image" in stdout
                else:
                    # Both turn/start and turn/steer must support actual local image inputs.
                    supported = all('"localImage"' in (Path(directory) / "v2" / filename).read_text()
                                    for filename in ("TurnStartParams.json", "TurnSteerParams.json"))
                if proc.returncode != 0 or not supported:
                    raise AttachmentError("設定されたCodex CLIは画像入力に対応していません。CLIを更新してください。")
        except (OSError, asyncio.TimeoutError) as e:
            raise AttachmentError("Codex CLIの画像入力対応を確認できません。実行ファイル・バージョンを確認してください。") from e
        self._image_support.add(key)

    async def spawn(self, task: dict, resume_thread: Optional[str] = None) -> asyncio.subprocess.Process:
        """Start the process in its own session so the whole group can be signalled."""
        return await asyncio.create_subprocess_exec(
            *self.build_command(task, resume_thread),
            cwd=task_cwd(task),
            env=subscription_env(self.subscription_only, task_build_env(task)),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=STREAM_LIMIT,
        )


async def terminate_process(proc: asyncio.subprocess.Process, grace: float) -> None:
    """SIGTERM the process group, then SIGKILL it if it is still alive after `grace` seconds."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    finally:
        # The leader may have exited while a child still owns the pipes/process group.
        # Only groups created by our start_new_session=True subprocess are passed here.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


def _clip(text: str, limit: int = MESSAGE_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"… (+{len(text) - limit} chars)"


def summarize_event(event: dict) -> tuple[str, str]:
    """Return (type label, one-line-ish human message) for a parsed codex JSON event."""
    etype = str(event.get("type", "event"))
    item = event.get("item")
    if isinstance(item, dict):
        itype = str(item.get("type", "item"))
        label = f"{etype}/{itype}"
        if itype == "command_execution":
            msg = f"$ {item.get('command', '')}"
            if item.get("exit_code") is not None:
                msg += f"\n(exit {item['exit_code']})"
            if item.get("status") == "completed" and item.get("aggregated_output"):
                msg += "\n" + item["aggregated_output"].rstrip()
            return label, _clip(msg)
        text = item.get("text") or item.get("message")
        if text:
            return label, _clip(str(text))
        if itype == "file_change":
            changes = item.get("changes") or []
            return label, _clip("\n".join(f"{c.get('kind', '?')} {c.get('path', '?')}" for c in changes if isinstance(c, dict)))
        return label, _clip(json.dumps(item, ensure_ascii=False))
    if etype == "thread.started":
        return etype, f"thread {event.get('thread_id', '')}"
    if etype == "turn.completed":
        usage = event.get("usage") or {}
        return etype, ", ".join(f"{k}={v}" for k, v in usage.items())
    msg = event.get("message")
    if not msg and isinstance(event.get("error"), dict):
        msg = event["error"].get("message")
    if msg:
        return etype, _clip(str(msg))
    rest = {k: v for k, v in event.items() if k != "type"}
    return etype, _clip(json.dumps(rest, ensure_ascii=False)) if rest else ""


def parse_line(line: str) -> dict:
    """Parse one stdout line. Never raises and never drops data.

    Returns {"type", "message", "event"}; "event" is the parsed JSON object, or None
    when the line is not a JSON object (then type is "raw" and message is the line).
    """
    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            event = json.loads(stripped)
            if isinstance(event, dict):
                etype, message = summarize_event(event)
                return {"type": etype, "message": message, "event": event}
        except (ValueError, AttributeError, TypeError, RecursionError):
            pass  # Unexpected event shape: keep the original line and continue draining stdout.
    return {"type": "raw", "message": line.rstrip("\n"), "event": None}


def pid_is_codex(pid: Optional[int]) -> bool:
    """Best-effort check (Linux /proc) that a pid is alive and still looks like a codex process."""
    if not pid:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"codex" in f.read()
    except OSError:
        return False
