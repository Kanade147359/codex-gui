"""Read-only process observation and opt-in privilege boundaries, using fake /proc trees."""
import copy
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import gc_processes as processes


@pytest.fixture
def proc_tree(tmp_path):
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    (proc / "1" / "comm").write_text("systemd\n")
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "mnt").symlink_to("mnt:[100]")
    uid = os.getuid() + 12345
    root = tmp_path / "worktree"
    root.mkdir()

    def add(pid=42, *, uids=None, cwd=None, state="S", start=100, threads=1):
        directory = proc / str(pid)
        directory.mkdir()
        identity = uids if uids is not None else [uid] * 4
        (directory / "status").write_text(
            f"Name:\tworker\nState:\t{state} (state)\nUid:\t"
            + "\t".join(map(str, identity)) + f"\nThreads:\t{threads}\n"
        )
        # Field 3 is state; field 22 is starttime. Parentheses in comm are legal.
        (directory / "stat").write_text(
            f"{pid} (worker (with spaces)) {state} " + "0 " * 18 + str(start) + " 0\n"
        )
        (directory / "cwd").symlink_to(cwd or tmp_path)
        (directory / "exe").symlink_to("/usr/bin/compiler")
        (directory / "fd").mkdir()
        (directory / "maps").write_text("")
        (directory / "environ").write_bytes(b"")
        (directory / "ns").mkdir()
        (directory / "ns" / "mnt").symlink_to("mnt:[100]")
        return directory

    # The init process is not owned by the target user.
    (proc / "1" / "status").write_text("Name:\tsystemd\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\nThreads:\t1\n")
    (proc / "1" / "stat").write_text("1 (systemd) S " + "0 " * 18 + "1 0\n")
    return proc, uid, root, add


def test_status_uid_finds_process_even_when_proc_inode_has_another_owner(proc_tree):
    proc, uid, root, add = proc_tree
    process = add(cwd=root)
    assert process.stat().st_uid != uid
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [0] and snapshot["unknown"] is False


@pytest.mark.parametrize("field", range(4))
def test_real_effective_saved_and_filesystem_uid_are_protected(proc_tree, field):
    proc, uid, root, add = proc_tree
    uids = [0] * 4
    uids[field] = uid
    add(cwd=root, uids=uids)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [0] and snapshot["unknown"] is False


def test_other_users_processes_do_not_create_false_busy_roots(proc_tree):
    proc, uid, root, add = proc_tree
    add(cwd=root, uids=[uid + 1] * 4)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [] and snapshot["unknown"] is False


@pytest.mark.parametrize("reference", ["cwd", "exe", "fd", "maps", "environment", "relative_environment"])
def test_all_build_reference_sources_protect_the_worktree(proc_tree, reference):
    proc, uid, root, add = proc_tree
    process = add()
    path = root / "target" / "dependency.rlib"
    if reference in {"cwd", "exe"}:
        (process / reference).unlink()
        (process / reference).symlink_to(path)
    elif reference == "fd":
        (process / "fd" / "3").symlink_to(str(path) + " (deleted)")
    elif reference == "maps":
        (process / "maps").write_text(f"1000-2000 r--p 00000000 00:00 1 {path}\n")
    else:
        value = str(path) if reference == "environment" else os.path.relpath(path, root.parent)
        (process / "environ").write_bytes(b"KBUILD_OUTPUT=" + os.fsencode(value) + b"\0SECRET=hidden\0")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [0] and snapshot["unknown"] is False
    assert "hidden" not in json.dumps(snapshot)


def test_unrelated_environment_values_are_not_reported_or_treated_as_build_refs(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "environ").write_bytes(b"PRIVATE_TOKEN=" + os.fsencode(root) + b"\0")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [] and snapshot["unknown"] is False
    assert "PRIVATE_TOKEN" not in json.dumps(snapshot)


def test_permission_error_does_not_turn_a_live_process_into_idle(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    add()
    original = os.readlink

    def denied(path, *args, **kwargs):
        if str(path) == str(proc / "42" / "cwd") or str(path) == "cwd":
            raise PermissionError("blocked")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", denied)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


def test_missing_live_process_link_is_not_mistaken_for_a_process_exit(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "cwd").unlink()
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


def test_zombie_with_closed_links_does_not_block_collection(proc_tree):
    proc, uid, root, add = proc_tree
    process = add(cwd=root, state="Z")
    (process / "cwd").unlink()
    (process / "exe").unlink()
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [] and snapshot["unknown"] is False


def test_dead_thread_group_leader_does_not_hide_remaining_threads(proc_tree):
    proc, uid, root, add = proc_tree
    process = add(cwd=root, state="Z", threads=2)
    (process / "cwd").unlink()
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


def test_thread_group_leader_dying_during_snapshot_keeps_live_siblings_protected(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    process = add()
    original = os.readlink

    def leader_exits(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if str(path) == str(process / "cwd"):
            (process / "stat").write_text("42 (worker) Z " + "0 " * 18 + "100 0\n")
            (process / "status").write_text("Name:\tworker\nUid:\t" + "\t".join([str(uid)] * 4) + "\nThreads:\t2\n")
        return result

    monkeypatch.setattr(os, "readlink", leader_exits)
    assert processes.observe([root], uid, proc_root=proc)["unknown"] is True


def test_dead_leader_with_readable_links_still_has_unknown_sibling_activity(proc_tree):
    proc, uid, root, add = proc_tree
    add(state="Z", threads=2)
    assert processes.observe([root], uid, proc_root=proc)["unknown"] is True


def test_different_mount_namespace_is_not_assumed_to_have_the_same_paths(proc_tree):
    proc, uid, root, add = proc_tree
    process = add(cwd=root)
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


@pytest.mark.parametrize("race", ["starttime", "uid"])
def test_process_identity_changes_during_snapshot_remain_unknown(proc_tree, monkeypatch, race):
    proc, uid, root, add = proc_tree
    process = add()
    original = os.readlink
    raced = []

    def change(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if not raced and (str(path) == str(process / "cwd") or str(path) == "cwd"):
            raced.append(True)
            if race == "starttime":
                (process / "stat").write_text("42 (reused) S " + "0 " * 18 + "101 0\n")
            else:
                (process / "status").write_text("Name:\tworker\nUid:\t" + "\t".join([str(uid + 1)] * 4) + "\nThreads:\t1\n")
        return value

    monkeypatch.setattr(os, "readlink", change)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert raced and snapshot["unknown"] is True


def test_process_that_exits_during_snapshot_does_not_block_forever(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    process = add()
    original = os.readlink

    def exit_process(path, *args, **kwargs):
        if str(path) == str(process / "cwd") or str(path) == "cwd":
            shutil.rmtree(process)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", exit_process)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is False


def test_malformed_process_ownership_stays_unknown(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "status").write_text("Name:\tworker\nUid:\tnot-an-uid\n")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


def test_unknown_init_cannot_be_fixed_by_empty_process_inventory(proc_tree):
    proc, uid, root, _ = proc_tree
    (proc / "1" / "comm").write_text("sandbox-command\n")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True


def test_observation_deadline_is_not_swallowed_by_per_process_error_handling(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    process = add()
    original = processes._read

    def expired(path, *args, **kwargs):
        if path == process / "maps":
            raise processes.ObservationTimeout("deadline")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(processes, "_read", expired)
    with pytest.raises(processes.ObservationTimeout):
        processes.observe([root], uid, proc_root=proc)


def test_truncated_diagnostics_cannot_hide_nonpermission_uncertainty(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    add(pid=42)
    add(pid=43)
    original = os.readlink

    def denied(path, *args, **kwargs):
        if str(path) == str(proc / "42" / "cwd"):
            raise PermissionError("blocked")
        if str(path) == str(proc / "43" / "ns" / "mnt"):
            return "mnt:[different]"
        return original(path, *args, **kwargs)

    # A single visible reason makes it easy to exercise the truncation boundary.
    monkeypatch.setattr(processes, "MAX_ERRORS", 1)
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda path: iter([proc / "1", proc / "42", proc / "43"])
                        if path == proc else original_iterdir(path))
    monkeypatch.setattr(os, "readlink", denied)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True and snapshot["errors"] == [{"pid": 42, "reason": "permission_denied"}]
    assert snapshot["permission_only"] is False
    monkeypatch.setattr(processes, "observe", lambda roots, uid: snapshot)
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    monkeypatch.setattr(processes, "_helper_snapshot", lambda roots: pytest.fail("nonpermission errors cannot be cleared"))
    assert processes.inspect_usage([root])["unknown"] is True


def snapshot(*, uid=1000, busy=(), reason=None):
    return {"uid": uid, "busy": list(busy), "unknown": reason is not None,
            "permission_only": reason == "permission_denied",
            "errors": [] if reason is None else [{"pid": 42, "reason": reason}]}


@pytest.mark.parametrize("enabled", [None, "0", "true"])
def test_helper_requires_explicit_opt_in(monkeypatch, enabled):
    if enabled is None:
        monkeypatch.delenv("CODEX_GUI_GC_PROCESS_HELPER", raising=False)
    else:
        monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", enabled)
    monkeypatch.setattr(processes, "observe", lambda roots, uid: snapshot(reason="permission_denied"))
    monkeypatch.setattr(processes, "_helper_snapshot", lambda roots: pytest.fail("must not invoke sudo"))
    assert processes.process_usage({Path("/worktree")}) == (set(), True)


@pytest.mark.parametrize("reason", [None, "process_changed", "mount_namespace_mismatch", "inspection_failed", "visibility_unknown"])
def test_success_or_nonpermission_uncertainty_never_invokes_helper(monkeypatch, reason):
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    monkeypatch.setattr(processes, "observe", lambda roots, uid: snapshot(reason=reason))
    monkeypatch.setattr(processes, "_helper_snapshot", lambda roots: pytest.fail("helper is only for permissions"))
    assert processes.process_usage({Path("/worktree")}) == (set(), reason is not None)


def test_permission_fallback_keeps_every_locally_observed_busy_root(monkeypatch):
    roots = {Path("/worktree/a"), Path("/worktree/b")}
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    monkeypatch.setattr(processes, "observe", lambda roots, uid: snapshot(busy=[0], reason="permission_denied"))
    monkeypatch.setattr(processes, "_helper_snapshot", lambda roots: snapshot(busy=[1]))
    assert processes.process_usage(roots) == (roots, False)


def test_permission_fallback_is_fresh_and_fails_closed_when_helper_disappears(monkeypatch):
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    monkeypatch.setattr(processes, "observe", lambda roots, uid: snapshot(reason="permission_denied"))
    calls = []

    def helper(roots):
        calls.append(roots)
        if len(calls) > 1:
            raise ValueError("helper_unavailable")
        return snapshot()

    monkeypatch.setattr(processes, "_helper_snapshot", helper)
    assert processes.process_usage({Path("/worktree")}) == (set(), False)
    assert processes.process_usage({Path("/worktree")}) == (set(), True)
    assert len(calls) == 2


@pytest.fixture
def helper_transport(monkeypatch):
    namespace = {"pid": "pid:[1]", "mnt": "mnt:[2]", "user": "user:[3]"}
    monkeypatch.setattr(processes, "_trusted_helper", lambda: True)
    monkeypatch.setattr(processes, "_namespaces", lambda: dict(namespace))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    calls = []

    def install(*, mutation=None, returncode=0, stdout=None, timeout=False):
        def run(command, **kwargs):
            calls.append((command, kwargs))
            if timeout:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            request = json.loads(kwargs["input"])
            reply = {"version": 1, "nonce": request["nonce"], "namespaces": request["namespaces"],
                     "uid": 1000, "busy": [], "unknown": False, "errors": []}
            if mutation:
                mutation(reply)
            return subprocess.CompletedProcess(command, returncode,
                                               stdout=stdout if stdout is not None else json.dumps(reply).encode(),
                                               stderr=b"not returned to the caller")
        monkeypatch.setattr(subprocess, "run", run)
        return calls

    return install, calls


def test_helper_transport_uses_only_fixed_command_and_minimal_environment(helper_transport):
    install, calls = helper_transport
    install()
    result = processes._helper_snapshot([Path("/worktree")])
    assert result["unknown"] is False
    command, options = calls[0]
    assert command == ["/usr/bin/sudo", "-n", "--", "/usr/bin/python3", "-I", "-S", str(processes.HELPER_PATH)]
    assert options["cwd"] == "/" and options["timeout"] <= 30
    assert set(options["env"]) == {"PATH", "LC_ALL"}
    assert json.loads(options["input"])["roots"] == ["/worktree"]


@pytest.mark.parametrize("change", [
    {"uid": 0}, {"uid": True}, {"version": 2}, {"version": True},
    {"nonce": "0" * 32}, {"namespaces": {"mnt": "different"}},
    {"busy": [1]}, {"busy": [True]}, {"busy": [-1]}, {"busy": [0, 0]},
    {"unknown": "false"}, {"busy": None}, {"errors": "none"},
    {"errors": [{"pid": 42, "reason": "permission_denied"}]},
    {"unknown": True, "errors": [{"pid": "42", "reason": "permission_denied"}]},
])
def test_helper_rejects_unbound_or_malformed_responses(helper_transport, change):
    install, _ = helper_transport
    install(mutation=lambda reply: reply.update(change))
    with pytest.raises(ValueError, match="invalid_helper_response"):
        processes._helper_snapshot([Path("/worktree")])


@pytest.mark.parametrize("failure", ["timeout", "exit", "json", "type", "oversized"])
def test_helper_transport_errors_never_produce_a_complete_snapshot(helper_transport, failure):
    install, _ = helper_transport
    options = {"timeout": {"timeout": True}, "exit": {"returncode": 1},
               "json": {"stdout": b"broken"}, "type": {"stdout": b"[]"},
               "oversized": {"stdout": b"x" * (processes.MAX_REQUEST + 1)}}
    install(**options[failure])
    with pytest.raises(ValueError):
        processes._helper_snapshot([Path("/worktree")])


def test_untrusted_helper_is_never_executed(monkeypatch):
    monkeypatch.setattr(processes, "_trusted_helper", lambda: False)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("untrusted helper execution"))
    with pytest.raises(ValueError, match="helper_not_trusted"):
        processes._helper_snapshot([])


@pytest.mark.parametrize("compromise", [None, "file_owner", "file_write", "file_symlink", "parent_owner", "parent_write", "parent_symlink"])
def test_helper_trust_requires_root_owned_unwritable_code_and_ancestors(monkeypatch, compromise):
    path = processes.HELPER_PATH

    def info(candidate):
        regular = candidate == path
        uid, mode = 0, (stat.S_IFREG | 0o644) if regular else (stat.S_IFDIR | 0o755)
        selected = False if compromise is None else regular if compromise.startswith("file_") else candidate == path.parent
        if selected:
            if compromise.endswith("owner"):
                uid = 1000
            elif compromise.endswith("write"):
                mode |= 0o020
            else:
                mode = stat.S_IFLNK | 0o777
        return SimpleNamespace(st_uid=uid, st_mode=mode)

    monkeypatch.setattr(Path, "lstat", info)
    assert processes._trusted_helper() is (compromise is None)


@pytest.fixture
def helper_input(monkeypatch):
    namespaces = {"pid": "pid:[1]", "mnt": "mnt:[2]", "user": "user:[3]"}
    monkeypatch.setattr(processes, "_namespaces", lambda: namespaces)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setattr(sys, "argv", [str(processes.HELPER_PATH)])
    monkeypatch.setattr(processes.signal, "alarm", lambda seconds: None)
    monkeypatch.setattr(processes.signal, "signal", lambda *args: None)
    request = {"version": 1, "nonce": "a" * 32, "namespaces": namespaces, "roots": ["/worktree"]}
    calls = []

    def observe(roots, uid):
        calls.append((roots, uid))
        return snapshot(uid=uid)

    monkeypatch.setattr(processes, "observe", observe)

    def feed(value=None, *, raw=None):
        value = request if value is None else value
        data = raw if raw is not None else json.dumps(value).encode() + b"\n"
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
        return processes.helper_main()

    return request, calls, feed


def test_helper_derives_uid_from_sudo_and_returns_only_observation(helper_input, capsys):
    request, calls, feed = helper_input
    assert feed() == 0
    assert calls == [([Path("/worktree")], 1000)]
    reply = json.loads(capsys.readouterr().out)
    assert reply["uid"] == 1000 and reply["nonce"] == request["nonce"]
    assert reply["unknown"] is False and reply["busy"] == []


def test_helper_deadline_reports_unknown_instead_of_partial_success(helper_input, monkeypatch, capsys):
    _, _, feed = helper_input

    def expired(roots, uid):
        raise processes.ObservationTimeout("deadline")

    monkeypatch.setattr(processes, "observe", expired)
    assert feed() == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["unknown"] is True and reply["error"] == "observation_unavailable"
    assert "busy" not in reply


@pytest.mark.parametrize("uid", [None, "0", "-1", "invalid"])
def test_helper_requires_an_authenticated_nonroot_caller(helper_input, monkeypatch, uid):
    _, calls, feed = helper_input
    if uid is None:
        monkeypatch.delenv("SUDO_UID")
    else:
        monkeypatch.setenv("SUDO_UID", uid)
    assert feed() == 1 and calls == []


@pytest.mark.parametrize("kind", ["uid_override", "namespace", "version", "nonce", "extra_argument", "nonroot"])
def test_helper_rejects_changed_authority_or_invocation(helper_input, monkeypatch, kind):
    request, calls, feed = helper_input
    value = copy.deepcopy(request)
    if kind == "uid_override":
        value["uid"] = 0
    elif kind == "namespace":
        value["namespaces"]["mnt"] = "mnt:[elsewhere]"
    elif kind == "version":
        value["version"] = True
    elif kind == "nonce":
        value["nonce"] = "z" * 32
    elif kind == "extra_argument":
        monkeypatch.setattr(sys, "argv", [str(processes.HELPER_PATH), "--check"])
    else:
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert feed(value) == 1 and calls == []


@pytest.mark.parametrize("roots", [["relative"], ["/worktree/../etc"], ["/worktree\0bad"],
                                   ["//worktree"], ["/" + "x" * 4096], [False], "/worktree"])
def test_helper_rejects_unsafe_root_requests_before_observing(helper_input, roots):
    request, calls, feed = helper_input
    assert feed({**request, "roots": roots}) == 1 and calls == []


def test_helper_bounds_root_count_and_input_bytes(helper_input, monkeypatch):
    request, calls, feed = helper_input
    monkeypatch.setattr(processes, "MAX_ROOTS", 1)
    assert feed({**request, "roots": ["/one", "/two"]}) == 1 and calls == []
    monkeypatch.setattr(processes, "MAX_REQUEST", 64)
    assert feed(raw=b"x" * 65 + b"\n") == 1 and calls == []
