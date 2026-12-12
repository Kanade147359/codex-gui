"""Managed arbitrary-code validation with an allowlisted filesystem and writable build outputs."""

import asyncio
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import time

from .policy import digest


class InfrastructureUnavailable(RuntimeError):
    pass


def redact(text):
    text = re.sub(
        r"(?i)(bearer\s+|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password)\s*[=:]\s*)[^\s,\"}]+",
        r"\1[REDACTED]",
        text,
    )
    return re.sub(r"(?:sk-[A-Za-z0-9_-]{12,}|gh[opusr]_[A-Za-z0-9_]{12,})", "[REDACTED]", text)


def sandbox(root, scratch, outputs=(), network=False, cwd="/source"):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise InfrastructureUnavailable("bubblewrap is required; no unsandboxed fallback")
    args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
    if not network:
        args.append("--unshare-net")
    # No bind of /, /home, the GUI database, SSH sockets, or other worktrees.
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ssl", "/etc/alternatives", "/etc/ld.so.cache"):
        if Path(path).exists():
            args += ["--ro-bind", path, path]
    if network:
        for path in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
    args += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(root),
        "/source",
        "--bind",
        str(scratch),
        "/scratch",
        "--chdir",
        cwd,
    ]
    for output in outputs:
        # An output mount may overlay existing code: reject that before executing the candidate.
        target = Path(root) / output
        if not target.resolve().is_relative_to(Path(root).resolve()) or any(
            parent.is_symlink() for parent in [target, *target.parents] if parent != Path(root).parent
        ):
            raise InfrastructureUnavailable("build output traverses a symlink")
        if target.exists() and (target.is_symlink() or target.is_file() or any(target.iterdir())):
            raise InfrastructureUnavailable("build output must be an absent or empty directory: " + output)
        target.mkdir(parents=True, exist_ok=True)  # Empty mountpoints do not change the Git source tree.
        private = Path(scratch) / "outputs" / output
        if not private.resolve().is_relative_to(Path(scratch).resolve()) or any(
            p.is_symlink() for p in [private, *private.parents] if p.is_relative_to(Path(scratch))
        ):
            raise InfrastructureUnavailable("build scratch output traverses a symlink")
        private.mkdir(parents=True, exist_ok=True)
        # Preserve outputs between required commands, without writing the source tree.
        args += ["--dir", "/source/" + output, "--bind", str(private), "/source/" + output]
    return args


def minimal_env():
    return dict(
        PATH="/usr/local/bin:/usr/bin:/bin",
        HOME="/scratch",
        TMPDIR="/scratch",
        LANG="C.UTF-8",
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_ADDOPTS="-p no:cacheprovider",
        npm_config_cache="/scratch/npm",
        CARGO_HOME="/scratch/cargo",
        CARGO_TARGET_DIR="/scratch/target",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
    )


async def run_bounded(argv, *, cwd=None, env=None, timeout=300, stdin=None, on_start=None, log_path=None,
                      json_stdout=False):
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if json_stdout else asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    if on_start:
        on_start(proc)
    collected = bytearray()

    diagnostics = bytearray()

    async def drain(stream, dest):
        while chunk := await stream.read(65536):
            if len(collected) + len(diagnostics) + len(chunk) > 2 * 1024 * 1024:
                raise InfrastructureUnavailable("output limit exceeded")
            dest.extend(chunk)

    async def feed():
        if stdin is not None:
            proc.stdin.write(stdin.encode())
            await proc.stdin.drain()
            proc.stdin.close()

    # A verbose child can fill either pipe before it has read its entire prompt.
    jobs = [asyncio.create_task(feed()), asyncio.create_task(drain(proc.stdout, collected))]
    if json_stdout:
        jobs.append(asyncio.create_task(drain(proc.stderr, diagnostics)))
    timed_out = False
    group = asyncio.gather(*jobs, proc.wait())
    try:
        await asyncio.wait_for(group, timeout)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for job in jobs:
            job.cancel()
        await asyncio.gather(group, *jobs, return_exceptions=True)
        # A detached helper can keep a writer open indefinitely. Dispose only
        # our own pipes, including paused readers after an output-limit error.
        transport = getattr(proc, "_transport", None)
        if transport:
            for fd in (0, 1, 2):
                pipe = transport.get_pipe_transport(fd)
                if pipe is not None:
                    if fd == 0 and pipe.get_write_buffer_size():
                        pipe.abort()  # Do not flush to a helper that stopped reading.
                    else:
                        pipe.close()
        await asyncio.wait_for(proc.wait(), timeout=2)
        output = redact(collected.decode(errors="replace"))
        stderr = redact(diagnostics.decode(errors="replace"))
        if log_path:
            Path(log_path).write_text(output)
            if stderr:
                Path(log_path).with_suffix(".stderr.log").write_text(stderr)
    if proc.returncode and not timed_out and "bwrap:" in stderr:
        raise InfrastructureUnavailable("Claude isolation unavailable")
    return proc.returncode, output, timed_out


class Validator:
    async def validate(self, candidate, root, profile, log_dir, on_start=None):
        from .environment import mounts

        with mounts(profile.get("environment", {})) as runtime:
            return await self._validate(candidate, root, profile, log_dir, runtime, on_start)

    async def _validate(self, candidate, root, profile, log_dir, runtime, on_start):
        from .environment import preflight, env

        preflight_evidence = await preflight(root, profile, runtime_mounts=runtime)
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        began = time.time()
        checks = []
        for p in profile["artifacts"]:
            target = Path(root) / p
            valid = (
                target.exists() and not target.is_symlink() and target.resolve().is_relative_to(Path(root).resolve())
            )
            checks.append(dict(artifact=p, exit_status=0 if valid else 1))
        with tempfile.TemporaryDirectory(prefix="ap-validator-") as scratch:
            for i, command in enumerate(profile["commands"]):
                command_started = time.time()
                argv = (
                    sandbox(root, scratch, profile["outputs"])
                    + runtime
                    + ["--", *command]
                )
                rc, output, timeout = await run_bounded(
                    argv,
                    env=env(profile.get("environment", {})),
                    timeout=profile["timeout"],
                    on_start=on_start,
                    log_path=log_dir / f"{i}.log",
                )
                if "bwrap:" in output and rc != 0:
                    raise InfrastructureUnavailable(output[-1000:])
                checks.append(
                    dict(
                        command=command,
                        command_digest=digest(command),
                        exit_status=rc,
                        timed_out=timeout,
                        started_at=command_started,
                        finished_at=time.time(),
                        log=str(log_dir / f"{i}.log"),
                        excerpt=output[-4000:] if rc or timeout else "",
                    )
                )
        passed = bool(checks) and all(c["exit_status"] == 0 and not c.get("timed_out") for c in checks)
        return dict(
            scope=candidate["payload"]["scope"],
            profile_digest=digest(profile),
            environment="bwrap:allowlisted-runtime;network=off;source=read-only",
            environment_preflight=preflight_evidence,
            started_at=began,
            finished_at=time.time(),
            checks=checks,
            state="PASS" if passed else "FAIL",
        )
