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
def proc_tree(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    (proc / "1" / "comm").write_text("systemd\n")
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "mnt").symlink_to("mnt:[100]")
    (proc / "self" / "ns" / "pid").symlink_to("pid:[4026531836]")
    (proc / "self" / "ns" / "user").symlink_to("user:[4026531837]")
    device = tmp_path.stat().st_dev
    simulated_device = f"{os.major(device)}:{os.minor(device)}"
    (proc / "self" / "mountinfo").write_text(
        f"1 0 {simulated_device} / {tmp_path} rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    uid = os.getuid() + 12345
    root = tmp_path / "worktree"
    root.mkdir()

    def fixture_mount_id(link):
        # Synthetic cwd/exe links have no kernel magic-link backing. Use
        # the fixture mount unless the test supplies a detached mount ID.
        table = {}
        mounts = processes._mounts(link.parent, by_id=table)
        entry = processes._covering_mount(os.readlink(link), mounts, "unmapped_process_reference")
        return next(key for key, value in table.items() if value == entry)

    monkeypatch.setattr(processes, "_magic_mount_id", fixture_mount_id)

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
        (directory / "root").symlink_to("/")
        (directory / "cwd").symlink_to(cwd or tmp_path)
        (directory / "exe").symlink_to("/usr/bin/compiler")
        (directory / "fd").mkdir()
        (directory / "maps").write_text("")
        (directory / "environ").write_bytes(b"")
        (directory / "ns").mkdir()
        (directory / "ns" / "mnt").symlink_to("mnt:[100]")
        (directory / "ns" / "pid").symlink_to("pid:[200]")
        (directory / "mountinfo").write_text(
            f"2 1 {simulated_device} / {tmp_path} rw - ext4 /dev/test rw\n"
            "90 0 100:999 / / rw - overlay overlay rw\n"
        )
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
    add(pid=43)  # Visible caller control, independent of the other user.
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
        _open_fd(process, "3", str(path) + " (deleted)", 2)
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
    add(pid=43)  # A live caller remains visible.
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



@pytest.mark.parametrize("input_path,expected", [
    ("//mnt/wsl//Ubuntu/", "/mnt/wsl/Ubuntu"),
    ("/mnt/wsl/./Ubuntu/", "/mnt/wsl/Ubuntu"),
    ("/", "/"),
    ("/mnt/space\\040dir/", "/mnt/space dir"),
])
def test_mountinfo_kernel_paths_are_normalized(input_path, expected):
    assert processes._mount_path(input_path.encode()) == expected


@pytest.mark.parametrize("input_path", [
    "relative/path", "/mnt/../tmp", "/mnt/../../etc", "/path\\not-octal",
])
def test_mountinfo_invalid_paths_still_fail_closed(input_path):
    with pytest.raises(ValueError):
        processes._mount_path(input_path.encode())


def test_host_mountinfo_unrelated_noncanonical_path_does_not_block_scan(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    with (proc / "self" / "mountinfo").open("a") as source:
        source.write("6 1 0:77 / /mnt/wsl//special/ rw - tmpfs none rw\n")
    (process / "mountinfo").write_text(
        f"3 1 {device} /unrelated// /data rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    report = processes.observe([root], uid, proc_root=proc)
    assert report["unknown"] is False and report["busy"] == []


def test_noncanonical_foreign_bind_mount_still_protects_managed_root(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} //worktree/// /data/ rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    _open_fd(process, "3", "/data/active.o", 3)
    report = processes.observe([root], uid, proc_root=proc)
    assert report["unknown"] is False and report["busy"] == [0]



def test_mountinfo_relative_wsl_root_is_preserved_as_opaque():
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        mountinfo = Path(directory) / "mountinfo"
        mountinfo.write_bytes(
            b"1 0 8:1 / / rw - ext4 /dev/sda rw\n"
            b"2 1 0:52 C: /mnt/c rw - 9p C: rw\n"
        )
        assert processes._mounts(Path(directory)) == [
            ((8, 1), "/", "/"),
            ((0, 52), None, "/mnt/c"),
        ]


def test_mountinfo_relative_mountpoint_is_not_accepted():
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        mountinfo = Path(directory) / "mountinfo"
        mountinfo.write_bytes(b"2 1 0:52 C: mnt/c rw - 9p C: rw\n")
        with pytest.raises(ValueError, match="invalid_mountinfo_path"):
            processes._mounts(Path(directory))


def test_opaque_host_mount_unrelated_to_gc_root_does_not_block(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    with (proc / "self" / "mountinfo").open("a") as output:
        output.write("5 1 0:52 C: /mnt/c rw - 9p C: rw\n")
    # A genuinely disjoint mount: the fixture's default mount exposes the
    # worktree, so replace it rather than assuming the observer should ignore it.
    (process / "mountinfo").write_text("3 1 100:999 / / rw - overlay overlay rw\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is False and result["busy"] == []


def test_opaque_host_mount_covering_gc_root_fails_closed(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    # This nested mountpoint covers a caller-supplied target root.
    with (proc / "self" / "mountinfo").open("a") as output:
        output.write(f"5 1 0:52 C: {root} rw - 9p C: rw\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is True
    assert result["errors"] == [
        {"pid": 42, "reason": "host_mountinfo_unmapped_gc_root"}
    ]


def test_opaque_foreign_mount_with_active_reference_fails_closed(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} C: /somewhere rw - 9p C: rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    _open_fd(process, "3", "/somewhere/source.rs", 3)
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is True
    assert result["errors"] == [{"pid": 42, "reason": "foreign_mountinfo_opaque_process_reference"}]


def test_opaque_foreign_mount_different_device_is_not_global_unknown(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    (process / "mountinfo").write_text(
        "3 1 0:52 C: /somewhere rw - 9p C: rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is False and result["busy"] == []


@pytest.mark.parametrize("bad_root", [b"relative/../dir", b"relative\\nonnumeric", b"relative\\000nul"])
def test_opaque_mount_root_invalid_escape_traversal_or_nul_still_fails(bad_root):
    with pytest.raises(ValueError):
        processes._mount_path(bad_root, allow_opaque_root=True)


def test_foreign_mount_exposing_gc_root_not_busy_without_refs(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    # The mount provides an alias for the host root; cwd/exe do not point there.
    entry = (proc / "self" / "mountinfo").read_text().split()
    device = entry[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /container/build rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [] and snapshot["unknown"] is False
    # A matching FD through that bind mount is actual usage.
    _open_fd(process, "3", "/container/build/active.rlib", 3)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [0] and snapshot["unknown"] is False


def test_foreign_namespace_with_disjoint_mounts_is_not_global_unknown(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    entry = (proc / "self" / "mountinfo").read_text().split()
    (process / "mountinfo").write_text(
        f"3 1 {entry[2]} /some-other-project /data rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is False and snapshot["busy"] == []


def test_foreign_namespace_with_other_filesystem_is_disjoint(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    (process / "mountinfo").write_text("3 1 100:999 / / rw - overlay overlay rw\n")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is False and snapshot["busy"] == []


@pytest.mark.parametrize("source", ["/", "/worktree/target", "/worktree"])
def test_foreign_mount_ancestor_and_descendant_protect_gc_root(proc_tree, source):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} {source} /mount rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    # Visibility alone is not usage, independent of the mount's root.
    assert processes.observe([root], uid, proc_root=proc)["busy"] == []
    referenced = "/mount/worktree/active.o" if source == "/" else "/mount/active.o"
    _open_fd(process, "3", referenced, 3)
    assert processes.observe([root], uid, proc_root=proc)["busy"] == [0]


def test_foreign_namespace_invalid_mountinfo_is_unknown(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    (process / "mountinfo").write_text("incomplete\n")
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["unknown"] is True
    assert snapshot["permission_only"] is False


@pytest.mark.parametrize("leader_ns", [100, 101])
def test_multiple_threads_all_checked_even_with_local_leader(proc_tree, leader_ns):
    proc, uid, root, add = proc_tree
    process = add(threads=2)
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to(f"mnt:[{leader_ns}]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    for tid, source in [(42, "/unrelated"), (43, "/worktree/target")]:
        thread = process / "task" / str(tid)
        (thread / "ns").mkdir(parents=True)
        (thread / "ns" / "mnt").symlink_to(f"mnt:[{101 + tid}]")
        (thread / "mountinfo").write_text(
            f"4 1 {device} {source} /data rw - ext4 /dev/test rw\n"
            "90 0 100:999 / / rw - overlay overlay rw\n"
        )
        (thread / "cwd").symlink_to(os.readlink(process / "cwd"))
        (thread / "root").symlink_to("/")
        (thread / "exe").symlink_to("/usr/bin/compiler")
        (thread / "fd").mkdir()
        (thread / "maps").write_text("")
        (thread / "environ").write_bytes(b"")
        if tid == 43:
            _open_fd(thread, "3", "/data/active.o", 4)
    snapshot = processes.observe([root], uid, proc_root=proc)
    assert snapshot["busy"] == [0] and snapshot["unknown"] is False


def test_foreign_namespace_missing_sibling_thread_fails_closed(proc_tree):
    proc, uid, root, add = proc_tree
    process = add(threads=2)
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    assert processes.observe([root], uid, proc_root=proc)["unknown"] is True


def test_cross_namespace_scan_never_leaks_mount_paths(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    (process / "mountinfo").write_text(
        f"9 1 100:999 /super-secret /private rw - ext4 /dev/test rw\n"
    )
    assert "super-secret" not in json.dumps(processes.observe([root], uid, proc_root=proc))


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
    add(pid=43)  # A live caller remains visible.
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



def test_foreign_mountinfo_exposes_sanitized_failure_category(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    (process / "mountinfo").write_text("malformed mount table\\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is True
    assert result["errors"] == [{"pid": 42, "reason": "foreign_mountinfo_invalid_mountinfo"}]


def test_missing_host_mountinfo_has_distinct_failure_category(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    (proc / "self" / "mountinfo").write_text("malformed host mount table\\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is True
    assert result["errors"] == [{"pid": 42, "reason": "host_mountinfo_invalid_mountinfo"}]


def test_failure_reason_does_not_emit_exception_paths_or_contents():
    class UnsafeError(ValueError):
        pass

    result = processes._observation_failure(
        "foreign_mountinfo", UnsafeError("/private/credentials/secret"))
    assert result == "foreign_mountinfo_invalid"
    assert "private" not in result


def test_truncated_diagnostics_cannot_hide_nonpermission_uncertainty(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    add(pid=42)
    add(pid=43)
    (proc / "43" / "mountinfo").write_text("malformed mount table\\n")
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
    local_report = processes.observe([root], uid, proc_root=proc)
    assert local_report["unknown"] is True and local_report["errors"] == [{"pid": 42, "reason": "permission_denied"}]
    assert local_report["permission_only"] is False
    monkeypatch.setattr(processes, "observe", lambda roots, uid: local_report)
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    calls = []
    monkeypatch.setattr(processes, "_helper_snapshot",
                        lambda roots: (calls.append(roots) or snapshot()))
    result = processes.inspect_usage([root])
    assert result["unknown"] is True and result["source"] == "helper"
    assert calls  # the helper can run even though nonpermission uncertainty remains


def snapshot(*, uid=1000, busy=(), reason=None):
    return {"uid": uid, "busy": list(busy), "unknown": reason is not None,
            "permission_only": reason == "permission_denied",
            "permission_denied": reason == "permission_denied",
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


def test_mixed_permission_and_unrelated_uncertainty_never_becomes_safe(monkeypatch):
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    local = snapshot(reason="permission_denied")
    local.update(permission_only=False,
                 errors=[{"pid": 11, "reason": "permission_denied"},
                         {"pid": 12, "reason": "mount_namespace_unavailable"}])
    monkeypatch.setattr(processes, "observe", lambda roots, uid: local)
    calls = []
    monkeypatch.setattr(processes, "_helper_snapshot",
                        lambda roots: (calls.append(roots) or snapshot(busy=[0])))
    result = processes.inspect_usage([Path("/worktree")])
    assert calls and result["source"] == "helper"
    assert result["busy"] == [0] and result["unknown"] is True
    assert not result["permission_only"]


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
            reply = {"version": 3, "nonce": request["nonce"], "namespaces": request["namespaces"],
                     "uid": 1000, "busy": [], "unknown": False,
                     "permission_only": True, "permission_denied": False, "errors": []}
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
    {"uid": 0}, {"uid": True}, {"version": 1}, {"version": 2}, {"version": True},
    {"nonce": "0" * 32}, {"namespaces": {"mnt": "different"}},
    {"busy": [1]}, {"busy": [True]}, {"busy": [-1]}, {"busy": [0, 0]},
    {"unknown": "false"}, {"busy": None}, {"errors": "none"},
    {"permission_denied": "false"}, {"permission_only": None},
    {"permission_denied": True},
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
    request = {"version": 3, "nonce": "a" * 32, "namespaces": namespaces, "roots": ["/worktree"]}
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


def test_registered_pending_worktree_in_foreign_mount_scan_does_not_block_existing_worktrees(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /unrelated /data rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    pending = root.parent / "future" / "not-created"
    assert not pending.exists()
    snapshot = processes.observe([root, pending], uid, proc_root=proc)
    assert snapshot["unknown"] is False and snapshot["busy"] == []


def test_foreign_mount_with_host_pid_namespace_does_not_mark_idle_root_busy(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    (process / "ns" / "pid").unlink()
    (process / "ns" / "pid").symlink_to("pid:[4026531836]")
    (process / "mountinfo").write_text("3 1 100:999 / / rw - overlay overlay rw\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [] and result["unknown"] is False


def test_helper_observer_never_stats_caller_roots(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[101]")
    original = Path.stat

    def deny_root_stat(path, *args, **kwargs):
        if path == root:
            raise AssertionError("privileged observer must not stat a supplied root")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_root_stat)
    result = processes.observe([root], uid, proc_root=proc)
    # The fixture's foreign mount is accessible but has no active reference.
    assert result["busy"] == [] and result["unknown"] is False




def test_foreign_process_environment_reference_protects_aliased_target(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /builder rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    (process / "environ").write_bytes(b"CARGO_TARGET_DIR=/builder/target\0")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [0] and not result["unknown"]


def test_foreign_process_mapped_library_protects_aliased_target(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /builder rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    (process / "maps").write_text(
        "1000-2000 r--p 00000000 00:00 1 /builder/target/libfoo.so\n"
    )
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [0] and not result["unknown"]


def test_foreign_process_cwd_under_bind_mount_marks_busy(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /builder rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    (process / "cwd").unlink()
    (process / "cwd").symlink_to("/builder/src")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [0] and not result["unknown"]


def test_same_pid_namespace_different_mount_namespace_still_detects_fd(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    (process / "ns" / "pid").unlink()
    (process / "ns" / "pid").symlink_to("pid:[100]")
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /builder rw - ext4 /dev/test rw\n"
        "90 0 100:999 / / rw - overlay overlay rw\n"
    )
    _open_fd(process, "3", "/builder/target/referenced.o", 3)
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [0] and not result["unknown"]


def test_foreign_unmapped_reference_blocks_gc(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    # The mount table omits the root filesystem and cannot explain exe.
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    (process / "mountinfo").write_text(
        f"3 1 {device} /worktree /builder rw - ext4 /dev/test rw\n"
    )
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"] is True and result["busy"] == []


def test_foreign_mount_alone_never_marks_idle_temp_directory_busy(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns" / "mnt").unlink()
    (process / "ns" / "mnt").symlink_to("mnt:[foreign]")
    (process / "mountinfo").write_text(
        f"3 1 {(proc / 'self' / 'mountinfo').read_text().split()[2]} / / rw - ext4 /dev/test rw\n"
    )
    # The filesystem is visible under the entire process root, but the
    # worktree has no live cwd/fd/mapping or environment reference.
    result = processes.observe([root], uid, proc_root=proc)
    assert result["busy"] == [] and not result["unknown"]


def _open_fd(process, name, path, mount):
    (process / "fd" / name).symlink_to(path)
    (process / "fdinfo").mkdir(exist_ok=True)
    (process / "fdinfo" / name).write_text(f"pos:\t0\nmnt_id:\t{mount}\nino:\t251\n")


@pytest.mark.parametrize("reference", ["fd", "detached", "missing", "cwd", "exe", "maps"])
def test_reference_obscured_by_overmount(proc_tree, reference):
    proc, uid, root, add = proc_tree
    process = add()
    (process / "ns/mnt").unlink()
    (process / "ns/mnt").symlink_to("mnt:[foreign]")
    with (process / "mountinfo").open("a") as table:
        table.write(f"4 2 8:99 / {root} rw - ext4 /dev/other rw\n")
    path = root / "target/active"
    if reference in ("cwd", "exe"):
        (process / reference).unlink()
        (process / reference).symlink_to(path)
    elif reference == "maps":
        (process / "maps").write_text(f"1000-2000 r--p 00000000 00:00 1 {path}\n")
    else:
        _open_fd(process, "3", path, 555 if reference == "detached" else 2)
        if reference == "missing":
            (process / "fdinfo/3").unlink()
    result = processes.observe([root], uid, proc)
    if reference in ("missing", "detached"):
        assert result["unknown"]
    else:
        assert result["busy"] == [0]


@pytest.mark.parametrize("error", [None, PermissionError, FileNotFoundError])
def test_padded_mapping_addresses_and_open_descriptor(proc_tree, monkeypatch, error):
    proc, uid, root, add = proc_tree
    process = add()
    _open_fd(process, "3", str(root / "busy"), 2)
    device = root.stat().st_dev
    (process / "maps").write_text(
        f"00600000-00801000 r--p 00000000 {os.major(device):x}:{os.minor(device):x} 444 /lib.so\n")
    original = processes._magic_mount_id
    regions = []

    def kernel(link):
        if link.parent.name != "map_files":
            return original(link)
        regions.append(link.name)
        if error:
            raise error()
        if link.name != "600000-801000":
            raise FileNotFoundError()
        return b"90"

    monkeypatch.setattr(processes, "_magic_mount_id", kernel)
    monkeypatch.setattr(processes.os, "geteuid", lambda: 0)
    result = processes.observe([root], uid, proc)
    assert result["busy"] == [0]
    assert regions and set(regions) == {"600000-801000"}
    assert result["unknown"] is (error is not None)


@pytest.mark.parametrize("source", ["cwd", "exe", "maps"])
def test_detached_backing_mount_cannot_clear_usage(proc_tree, monkeypatch, source):
    proc, uid, root, add = proc_tree
    process = add()
    if source == "maps":
        dev = root.stat().st_dev
        (process / "maps").write_text(
            f"1000-2000 r--p 00000000 {os.major(dev):x}:{os.minor(dev):x} 12345 /detached.so\n")
    else:
        (process / source).unlink()
        (process / source).symlink_to("/")
        # Kernel mount ID of a lazy-unmounted bind is absent from mountinfo.
        monkeypatch.setattr(processes, "_magic_mount_id", lambda link: b"570" if link.name == source else b"90")
    result = processes.observe([root], uid, proc)
    assert result["unknown"] and not result["permission_only"]


@pytest.mark.parametrize("when", ["initial", "during"])
def test_process_root_mismatch_is_unknown(proc_tree, monkeypatch, when):
    proc, uid, root, add = proc_tree
    process = add()
    _open_fd(process, "3", "/jail/worktree/file", 90)
    original = processes._process_paths

    def chroot():
        (process / "root").unlink()
        (process / "root").symlink_to(root.parent)

    def change(*args):
        refs = original(*args)
        chroot()
        return refs

    if when == "initial":
        chroot()
    else:
        monkeypatch.setattr(processes, "_process_paths", change)
    assert processes.observe([root], uid, proc)["unknown"]


def test_same_namespace_bind_alias_requires_an_actual_reference(proc_tree):
    proc, uid, root, add = proc_tree
    process = add()
    device = (proc / "self" / "mountinfo").read_text().split()[2]
    for directory in (process, proc / "self"):
        with (directory / "mountinfo").open("a") as stream:
            stream.write(f"8 1 {device} /worktree /alias rw - ext4 /dev/test rw\n")
    idle = processes.observe([root], uid, proc_root=proc)
    assert idle["busy"] == [] and not idle["unknown"]
    _open_fd(process, "8", "/alias/active.o", 8)
    active = processes.observe([root], uid, proc_root=proc)
    assert active["busy"] == [0] and not active["unknown"]


@pytest.mark.parametrize("race", ["unmapped", "closed"])
def test_inherited_unmapped_fd_does_not_hide_known_busy_file(proc_tree, race):
    proc, uid, root, add = proc_tree
    process = add()
    _open_fd(process, "0", "/dev/terminal", 777)
    if race == "closed":
        (process / "fdinfo/0").unlink()
    _open_fd(process, "3", root / "active", 2)
    result = processes.observe([root], uid, proc)
    assert result["unknown"] and result["busy"] == [0]


def test_ambiguous_host_mount_is_unknown(proc_tree):
    proc, uid, root, add = proc_tree
    add()
    with (proc / "self" / "mountinfo").open("a") as stream:
        stream.write(f"7 1 1:2 /other {root.parent} rw - ext4 /dev/test rw\n")
    result = processes.observe([root], uid, proc_root=proc)
    assert result["unknown"]
    assert result["errors"][0]["reason"] == "host_mountinfo_ambiguous_process_mount"


@pytest.mark.parametrize("missing", ["caller", "private_pid", "private_user", "hidepid"])
def test_init_name_never_suffices_for_process_visibility(proc_tree, missing):
    proc, uid, root, add = proc_tree
    (proc / "1/comm").write_text("tini\n")
    if missing != "caller":
        add()
    if missing in ("private_pid", "private_user"):
        ns = proc / "self/ns" / missing.split("_")[1]
        ns.unlink()
        ns.symlink_to("isolated:[123]")
    if missing == "hidepid":
        with (proc / "self/mountinfo").open("a") as out:
            out.write("3 1 0:22 / /proc rw - proc proc rw,hidepid=2\n")
    result = processes.observe([root], uid, proc)
    assert result["unknown"] and not result["permission_only"]


@pytest.mark.parametrize("key", ["TMPDIR", "CARGO_TARGET_DIR", "KBUILD_OUTPUT"])
def test_local_environment_symlink_alias_is_busy(proc_tree, key, monkeypatch):
    proc, uid, root, add = proc_tree
    worker = add()
    link = root.parent / "alias"
    link.symlink_to(root)
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    (worker / "environ").write_bytes(os.fsencode(f"{key}={link}") + b"\0")
    result = processes.observe([root], uid, proc)
    assert result["busy"] == [0] and not result["unknown"]
    link.unlink()
    assert processes.observe([root], uid, proc)["unknown"]


def test_privileged_scan_never_resolves_environment_paths(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    worker = add()
    (worker / "environ").write_bytes(b"TMPDIR=/unverified/alias\0")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "resolve", lambda *a, **kw: pytest.fail("no privileged resolution"))
    assert processes.observe([root], uid, proc)["unknown"]


def test_permission_denial_cannot_clear_unknown_aliases_with_v3(proc_tree, monkeypatch):
    proc, uid, root, add = proc_tree
    worker = add()
    add(pid=43)
    original = processes._read
    def deny(path, *args):
        if path == worker / "environ":
            raise PermissionError
        return original(path, *args)
    monkeypatch.setattr(processes, "_read", deny)
    local = processes.observe([root], uid, proc)
    assert local["permission_denied"] and not local["permission_only"]
    monkeypatch.setattr(processes, "observe", lambda roots, caller: local)
    monkeypatch.setattr(processes, "_helper_snapshot", lambda roots: snapshot(uid=uid))
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    assert processes.process_usage([root]) == (set(), True)


@pytest.mark.parametrize("race", ["new_pid", "pid_reuse", "namespace", "mounts", "observer_namespace"])
def test_review_process_inventory_stays_consistent(proc_tree, monkeypatch, race):
    proc, uid, root, add = proc_tree
    first, second = add(), add(pid=44)
    original = processes._process_paths
    patched = []
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda path: iter(sorted(original_iterdir(path)))
                        if path == proc else original_iterdir(path))

    def mutate(thread, environment):
        if thread == second and not patched:
            patched.append(True)
            if race == "new_pid":
                add(pid=43, cwd=root)
            elif race == "pid_reuse":
                (first / "stat").write_text("42 (reused) S " + "0 " * 18 + "101 0\n")
            elif race == "mounts":
                with (first / "mountinfo").open("a") as mountinfo:
                    mountinfo.write("4 1 8:1 / /different rw - ext4 /dev/test rw\n")
            else:
                link = (first if race == "namespace" else proc / "self") / "ns/mnt"
                link.unlink()
                link.symlink_to("mnt:[200]")
        return original(thread, environment)

    monkeypatch.setattr(processes, "_process_paths", mutate)
    result = processes.observe([root], uid, proc)
    assert patched and result["unknown"] and not result["permission_only"]


def test_local_observation_is_not_limited_by_helper_transport(monkeypatch):
    roots = {Path(f"/tmp/project-{i}") for i in range(processes.MAX_ROOTS + 1)}
    monkeypatch.setattr(processes, "observe", lambda values, uid: snapshot(busy=[len(values) - 1]))
    busy, unknown = processes.process_usage(roots)
    assert not unknown and busy == {sorted(roots)[-1]}
