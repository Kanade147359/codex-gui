"""Claude Code task adapter. Metadata probes never create a model turn.

Uses the owner's subscription login via the CLI, without reading credential files.
Safe mode ignores custom auth helpers/hooks/plugins; inline settings are process-local.
"""
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

from .codex_runner import STREAM_LIMIT
from .ctx_manager import task_cwd


class ClaudeUnavailable(RuntimeError):
    pass


def subscription_environment():
    forbidden = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
    if any(os.environ.get(k) for k in forbidden):
        raise ClaudeUnavailable("Claude API key or alternate billing route detected; subscription login required (values withheld)")
    env = dict(os.environ)
    env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    return env


class ClaudeRunner:
    def __init__(self, binary="claude"):
        self.binary = binary
        self._metadata = None
        self._at = 0
        self._lock = asyncio.Lock()
        self.instructions = ""

    async def _capture(self, *args):
        with tempfile.TemporaryDirectory(prefix="codex-gui-claude-probe-") as cwd:
            proc = await asyncio.create_subprocess_exec(self.binary, *args, cwd=cwd, env=subscription_environment(),
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                       start_new_session=True)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode and "status" not in args:
                raise ClaudeUnavailable("Claude CLI metadata probe failed; check installation and `claude auth login`")
            return out.decode()

    async def metadata(self, force=False):
        async with self._lock:
            if not force and self._metadata and time.monotonic() - self._at < 300:
                return self._metadata
            try:
                version_words = (await self._capture("--version")).split()
                if not version_words:
                    raise ClaudeUnavailable("Claude CLI did not report a version")
                version = version_words[0]
                help_text = await self._capture("--help")
                for flag in ("--safe-mode", "--strict-mcp-config", "--json-schema", "--resume", "--setting-sources"):
                    if flag not in help_text:
                        raise ClaudeUnavailable("Claude CLI lacks required capability: " + flag)
                auth = json.loads(await self._capture("--safe-mode", "auth", "status", "--json"))
                if not isinstance(auth, dict):
                    raise ClaudeUnavailable("Claude returned invalid authentication metadata")
                if not auth.get("loggedIn"):
                    raise ClaudeUnavailable("Claude is not authenticated; run `claude auth login`")
                if auth.get("authMethod") != "claude.ai" or auth.get("apiProvider") != "firstParty":
                    raise ClaudeUnavailable("Claude subscription login required; API billing is disabled")
                self._metadata = dict(state="ready", version=version, error="", efforts=["low", "medium", "high"] if "--effort" in help_text else [])
            except (OSError, ValueError, ClaudeUnavailable, asyncio.TimeoutError) as e:
                self._metadata = dict(state="unavailable", error=str(e) if isinstance(e, ClaudeUnavailable) else "Claude CLI unavailable or metadata probe failed", efforts=[])
            self._at = time.monotonic()
            return self._metadata

    async def require_ready(self, task):
        subscription_environment()  # always recheck the route, including cached metadata
        if not task.get("extra_usage_disabled_confirmed"):
            raise ClaudeUnavailable("Confirm Claude subscription extra usage is disabled before starting; the CLI cannot verify this setting")
        meta = await self.metadata()
        if meta["state"] != "ready":
            raise ClaudeUnavailable(meta["error"])
        if task.get("reasoning_effort", "default") != "default":
            raise ClaudeUnavailable("This Claude adapter uses CLI default reasoning effort")

    def build_command(self, task, resume_thread=None):
        from .completion import SCHEMA_PATH
        # Fail closed if the OS sandbox is unavailable; never bypass permission checks.
        settings = dict(disableAllHooks=True, fastMode=False,
                        sandbox=dict(enabled=True, failIfUnavailable=True, allowUnsandboxedCommands=False,
                                     autoAllowBashIfSandboxed=bool(task["auto_approval"]),
                                     network=dict(allowedDomains=["*"] if task["network_access"] else [])))
        readonly = task["sandbox"] == "read-only"
        cmd = [self.binary, "--print", "--verbose", "--safe-mode", "--output-format", "stream-json",
               "--input-format", "stream-json", "--permission-mode", "dontAsk" if readonly or not task["auto_approval"] else "acceptEdits",
               "--setting-sources", "", "--settings", json.dumps(settings), "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}', "--json-schema", Path(SCHEMA_PATH).read_text()]
        if readonly:
            cmd += ["--tools", "Read,Glob,Grep"]
        if not task.get("allow_subagents"):
            cmd += ["--disallowedTools", "Agent,Task"]
        if task["model"]:
            cmd += ["--model", task["model"]]
        if resume_thread:
            cmd += ["--resume", resume_thread]
        if self.instructions:
            cmd += ["--append-system-prompt", self.instructions]
        return cmd

    async def spawn(self, task, resume_thread=None):
        await self.require_ready(task)
        return await asyncio.create_subprocess_exec(*self.build_command(task, resume_thread), cwd=task_cwd(task),
                                                   env=subscription_environment(), stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                   limit=STREAM_LIMIT, start_new_session=True)

    def input(self, prompt, attachments, store):
        import base64
        content = [{"type": "text", "text": prompt}]
        for image_id in attachments:
            image = store.get(image_id)
            if image.get("kind", "image") != "image":
                continue  # ordinary files are supplied by the shared file_prompt manifest
            content.append({"type": "image", "source": {"type": "base64", "media_type": image["media_type"],
                           "data": base64.b64encode(store.path(image).read_bytes()).decode()}})
        return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def token_usage(raw):
    if not isinstance(raw, dict):
        return None
    keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    if not all(isinstance(raw.get(k, 0), int) and not isinstance(raw.get(k, 0), bool) and raw.get(k, 0) >= 0 for k in keys):
        return None
    if "input_tokens" not in raw or "output_tokens" not in raw:
        return None
    return dict(input_tokens=raw["input_tokens"] + raw.get("cache_read_input_tokens", 0) + raw.get("cache_creation_input_tokens", 0),
                cached_input_tokens=raw.get("cache_read_input_tokens", 0), output_tokens=raw["output_tokens"],
                cache_write_input_tokens=raw.get("cache_creation_input_tokens", 0))
