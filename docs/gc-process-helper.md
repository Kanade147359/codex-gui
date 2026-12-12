# Optional process observer for GC

Some processes deny inspection of `/proc/<pid>/cwd`, open files, memory mappings
or environment even to the same user. GC keeps its candidates when it cannot
establish whether they are in use. A process name such as `ssh-agent` is not an
exception to that protection.

The optional helper lets the normal user GUI obtain a fresh, read-only process
observation with elevated permissions. It does not run the GUI, access the task
database, inspect repository contents, change task state, or delete anything.
It does not change ptrace policy or process protections.

## Permission boundary

- The reviewed `app/gc_processes.py` is copied unchanged to the fixed path
  `/usr/local/libexec/codex-gui/proc_observer.py`, owned by root with mode `0644`.
  The file and every parent must be free of symlinks and group/other write access.
- The only authorized command is
  `/usr/bin/python3 -I -S /usr/local/libexec/codex-gui/proc_observer.py`.
  Its sudoers rule specifies the entire argument list with `NOPASSWD: NOSETENV:`.
  There is no permission to run generic Python, a checkout module, a shell, or
  additional arguments as root. The isolated system interpreter loads no GUI
  package, virtual environment or user site customization.
- The caller UID comes from `SUDO_UID`, not from the request. The observer checks
  process identity and namespaces, reads bounded `/proc` data, and returns
  matching root indexes and bounded diagnostics. Environment values, file
  contents and process paths are not returned.
- The local scan runs first. Only the unprivileged observer resolves local
  build environment symlinks, with matching root and mount namespace.
  Unresolved references cannot clear other roots. Permission denial can also
  hide such aliases. The v3 helper can provide additional busy evidence but
  cannot clear this uncertainty. Its privileged path never resolves aliases.
- All threads are checked against host and thread mount inventories,
  including threads whose leader shares the host mount namespace. The
  observer translates actual cwd, executable, FD, mapped-file and build-output
  environment references to filesystem-relative roots. A reference through
  a bind-mount alias marks the matching managed root busy; simply mounting
  the same filesystem does not. Every sibling thread is included. Missing,
  changing, ambiguous or opaque references stay unknown, not idle.
- GC makes another observation immediately before removal, under its existing
  launch gate. It does not reuse an earlier privileged snapshot as deletion
  authorization. Ownership, Git, task, retention and explicit-artifact checks
  still apply. The actual removal runs as the ordinary GUI user.

## Install from a reviewed checkout

Use the same reviewed PR/revision that you will run. Read `app/gc_processes.py`
and `tools/install-gc-process-helper.sh` first. The installer is an explicit
administrator setup step; GUI startup never installs privileges automatically.

Run the following **as your normal GUI user**, without putting `sudo` before
the script. It needs the system `/usr/bin/python3`, `sudo`, `install` and
`/usr/sbin/visudo`.

```bash
bash tools/install-gc-process-helper.sh --check
bash tools/install-gc-process-helper.sh
```

Preflight checks source syntax and ownership, trusted destination paths and the
exact sudoers rule. Staging uses a private directory in `/var/tmp`, so a full
`/tmp` does not prevent installation. The installer prints the source SHA-256,
uses `sudo install` to make the root-owned copies and validates sudoers before
and after installation. It refuses root invocation and unsafe existing paths.
It does not enable GC or edit the database, task worktrees, shell configuration
or service configuration.

The permission file is `/etc/sudoers.d/codex-gui-proc-observer-<your-uid>`. A
numeric `#UID` entry binds the permission to the installing user. The system's
sudo configuration must include `/etc/sudoers.d`, as standard Ubuntu installs do.
Re-run the installer after reviewing a helper update; a Git update alone does
not replace the root-owned installed copy. The revised observer uses protocol
version 3. Older copies cannot authorize collection. Leave the helper disabled
until an owner has reviewed and authorized installation.
If installation preflight reports an inaccessible parent directory, inspect
it with `namei -l /usr/local/libexec/codex-gui/proc_observer.py` before
changing permissions. Do not recursively loosen unrelated directories.

## Check, then opt in

This check reads process metadata and mount information for the managed
worktree root only. It does not open the production DB or recursively scan
production worktrees:

```bash
CODEX_GUI_GC_PROCESS_HELPER=1 /usr/bin/python3 -I -S app/gc_processes.py --check
```

Storage shows the launch preference and the last saved observation separately.
Loading the page never tests sudo. A helper response confirms transport only.
The local observer must independently establish visibility. Unknown results
exit with status 1 and protect candidates even when automatic GC was enabled
before upgrade.

No service restart is required for acceptance. From a normal WSL shell, after
the owner approves and installs the reviewed helper, use the disposable
[storage acceptance check](storage-validation.md#owner-runbook).

```bash
CODEX_GUI_GC_PROCESS_HELPER=1 python -m tools.check_storage_gc
```

The flag applies only to this invocation. It leaves the running GUI and its
saved deletion preference unchanged. Keep deletion disabled. Do not launch
a second GUI on the same database. Deployment requires a separate decision.

Different mount namespaces are checked using their actual path references.
An overlapping bind mount does not block an unrelated cache unless the
process has an observed reference to that cache. Inaccessible or changing
namespace information still prevents collection.
Mountinfo path fields are decoded and normalized before comparison, including
repeated/trailing slashes on WSL. WSL can also report *nonabsolute mount roots*
(e.g. drive-style roots): these remain in the mount inventory as opaque roots,
rather than failing every process check. An opaque host root covering a managed
path fails closed; an actual reference through an opaque root on the same
device leaves usage unknown. Mount visibility alone never implies usage. Invalid escapes, mountpoints, traversal and NUL still
fail closed. No mount record is silently discarded.
The `--check` result lists bounded failure stages, such as
`foreign_mountinfo_invalid_mountinfo` or
`host_mountinfo_oserror_13`, without exposing paths or process contents.
`busy: [0]` refers to the single broad worktree root used for the check; it
does not mean that every individual GC candidate is busy. The Storage Dry Run
performs candidate-specific checks. A successful helper response cannot establish complete
local visibility. All GC exclusions remain in effect.

## Disable or remove

To disable use, stop the GUI normally and relaunch it without the flag (or with
`CODEX_GUI_GC_PROCESS_HELPER=0`). Remove a persistent export from the GUI's launch
configuration if you added one. The normal conservative process scan remains.

To revoke this user's narrowly scoped permission:

```bash
sudo rm -- "/etc/sudoers.d/codex-gui-proc-observer-$(id -u)"
sudo visudo -c
```

If no other user has installed a rule for this observer, remove the installed
file and its now-empty dedicated directory:

```bash
sudo rm -- /usr/local/libexec/codex-gui/proc_observer.py
sudo rmdir -- /usr/local/libexec/codex-gui
```

Do not remove `/etc/sudoers.d` or `/usr/local/libexec`. Revocation changes no task
data and needs no database restore. With the flag still set but the helper
unavailable, GC falls back to keeping candidates that cannot be inspected.

See [build artifact GC](build-artifact-gc.md) for all collection conditions and
[build storage](build-storage.md) for the capacity policy.
