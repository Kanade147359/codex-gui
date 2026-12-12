# Build storage and capacity admission

Open **Storage** (`/storage`) for current free space, task admission budgets,
compiler-cache availability and the existing build-artifact GC controls.
`GET /api/storage` returns the same read-only snapshot. Capacity checks do not
walk worktrees recursively or add work to the task-list polling endpoint.

## Task execution

Both ordinary Codex execution backends (`exec` and `app-server`) receive the same
task-local shell configuration on a new thread and on resume. SSH inheritance,
subscription-only authentication and the existing sandbox remain in force.
Read-only tasks do not receive additional writable directories or compiler
wrappers. The separate Autopilot reviewer/provider sandboxes are unchanged.

- `target` and Kbuild output directories stay in their worktrees. Nested
  worktrees therefore retain separate compiler outputs. The GUI does **not**
  assign every task one shared `CARGO_TARGET_DIR`.
- Workspace-write tasks get `TMPDIR`, `TMP` and `TEMP` under
  `CODEX_GUI_HOME/tmp/tasks/<task-id>`. The GUI stores an owner/inode record outside
  that writable directory. Unknown existing directories are never adopted.
  Compiler-cache OFF still uses the managed temporary directory.
- Schema/image capability probes use `CODEX_GUI_HOME/tmp/probes`.
- A missing compiler-cache executable causes ordinary compilation, with the
  reason shown in Storage. The GUI does not install tools or rewrite a project.

### Rust

When installed, **sccache 0.20.0 or newer** can use a shared local cache under
`build-cache/sccache`. Managed operation uses client-side compilation and an
isolated Unix socket, so compilation remains in the calling task's sandbox.
Older/unknown/prerelease versions, an overlong socket path, or explicit wrapper,
sccache or incremental-build settings cause managed sccache to be skipped.
Cargo configuration and profile settings in the working directory and its
ancestors are checked before setting a wrapper or overriding incremental mode.
Explicit incremental settings are preserved even without sccache.

When no explicit incremental setting exists and compiler-cache management is ON,
the GUI sets `CARGO_INCREMENTAL=0` to avoid accumulating per-worktree incremental
state. This trades local incremental rebuild speed for reduced retained output.

The shared cache has a configured size limit. An already running managed sccache
daemon retains its startup limit until it exits; the GUI does not stop another
task's cache server to apply a new limit.

### C/C++ and Kbuild

When installed, ccache shares `build-cache/ccache` with a configured size limit.
The GUI prepends compiler-name shims to the task's PATH, including discovered
versioned and cross-compiler names. The ccache executable path and the set of
compiler names determine the shim directory. A change leaves running tasks'
shims intact. This also works with Kbuild's normal compiler commands.
Compiler arguments and the selected compiler are preserved.

Absolute compiler paths, explicit compound compiler commands, and custom ccache
settings are respected. Those commands may bypass the managed cache. Cache hits
also depend on compiler options and embedded paths; the GUI does not weaken
cache correctness or silently rewrite debug information to increase hits.

## Capacity policy

Before creating an immediate worktree or claiming a queued task, the GUI checks
the data, worktree, managed temporary and compiler-cache filesystems.
Both `tmp/tasks` and `tmp/owners` need space even with caching disabled. With
cache management enabled, probes include both tool subdirectories and `ccache-bin` so a separate
mount cannot be hidden by a healthy parent. Unreadable
capacity information and inode exhaustion prevent dispatch. The admission
budget on each filesystem is:

```
minimum free space + reserve per task × (active/claimed tasks + the new task)
```

The GUI measures capacity after acquiring the repository lock for both immediate
and deferred checkouts. An exclusive interprocess lock serializes checkout with GC and
dispatch. If the lock is busy, checkout waits for dispatch. Dispatch checks the
current budget and atomically claims the task under the same lock. A queued task reports `Waiting for storage`, keeps its instruction and retry
count, and starts after space returns. A new task waiting for storage does not
create its worktree yet. An ordinary task keeps its validated commit even
when creating the worktree used enough space to delay initial dispatch.
Recovery verifies ordinary first launches on older queues as well. Autopilot
can advance a prepared integration branch before dispatch.
Tasks with dependencies re-resolve the ref and revalidate the selected working
directory before checkout. The resolved commit is saved before Git starts.
After a deferred checkout, registration, branch and commit must still match
even if Git returned success. The GUI saves the verified checkout and checks
space again. If Git used the remaining reserve, dispatch waits without a
retry or a second checkout.
After an interruption, an existing checkout is reused only if the registration,
repository, path, branch and commit agree. A mismatch stops execution without
resetting any files. Continuations preserve their thread and source changes.
Scheduled instructions wait for storage before claiming the thread. If admission
changes after the claim, the instruction retains its thread reservation and its
own prerequisites are checked again before execution.
A terminal prerequisite failure blocks an unstarted instruction and releases
the reservation. Manual retry after a pre-launch failure reclaims the same
instruction on the original thread. Interrupted Git registrations that still
carry a lock, lack an index or have missing tracked files require manual review.
Upgrades match unsubmitted legacy retries to a running reservation by thread
and prompt. Reopening a released reservation also requires a matching last
message and a unique failed instruction. Ambiguous retries stop for review.
The GUI and Storage page remain available while tasks wait. A separate 32 MiB
startup check provides a useful diagnostic before SQLite initializes WAL/SHM.

These are admission estimates, **not filesystem quotas**. A running compiler or
an explicit path such as `/tmp/custom-target` can still consume additional space.
Storage shows `/tmp` and `/run/shm` independently; a full unrelated tmpfs does not
block a task whose managed temporary directory is on a healthy filesystem.
The shared app-server's own internal temporary handling still follows its parent
environment, while task shell processes receive the task-local TMPDIR.

## Retention and collection

Use the existing **Dry Run** before enabling automatic deletion in Storage.
Deletion defaults to off with five days of retention. Upgrades from the
two-write settings format retain the duration and turn a saved ON back to
OFF. A previous interrupted save may have paired ON with the wrong duration.
Subsequent settings saves commit both values together. Once deletion is enabled, low
space may trigger collection before the next daily scan, at most once an hour.
Pressure never relaxes retention or protection rules.

The same audited GC run collects owned task temporary directories after their
owner finishes and retention expires. Running/pending/review work, unknown
process state, ownership mismatch, symlinks, external hardlinks, mounts, special
files, source checkouts/manifests, databases, explicit artifacts and keep markers
prevent collection. Ownership includes the worktree's Git registration,
repository and branch. Moving the checkout and replacing it with an empty
directory cannot authorize scratch collection. Ownership and process state
are checked again before a whole-directory claim. Links and Cargo output paths in managed worktrees and
scratch protect either kind of output. Directory owners must have read, write
and search permission throughout the removal tree. GC also checks that it
can retire the scratch record before considering the directory eligible.
An unreadable or unexpectedly missing
source tree prevents collection. Invalid start, finish or last-turn timestamps block deletion.
If the owner worktree was explicitly removed, `removed_owner_manual_review`
retains its scratch. Open the excluded items in Storage, match the task ID,
path, device and inode to the record under `tmp/owners`, and verify there are
no remaining consumers before deciding separately how to archive the files.
Do not recreate a missing worktree or change owner records to force collection.
New scratch directories contain an empty private `.codex-gui-owner-<nonce>`
file matching the version 2 sidecar. Both launch and GC require that proof
alongside device, inode, path, worktree and task identity. This prevents
accidental reuse after external deletion and inode recycling. A same-UID
writer that deliberately copies the proof or edits both sides is outside
this guarantee. Preserve the proof when clearing temporary contents.
An existing version 1 directory or missing proof requires manual review.
After stopping all consumers, inspect and archive the entire directory
outside the managed roots. A subsequent launch can create a new generation
at the vacant path without adopting old contents.
Creation stages the new directory as `tmp/tasks/.new-*`. It flushes
the ownership record before publishing the directory with an exclusive
rename. An interrupted creation can leave an unpublished directory.
Preserve it for inspection. A new launch can retry at the vacant task path.
Before purging scratch, GC marks the verified owner record as retired and
flushes it to disk. Reusing the directory inode cannot reactivate a retired
record. A later launch can create a fresh record only if the path is absent.
If retirement or deletion was interrupted, preserve any remaining files and
review them manually before making that name available again.
Bare Git metadata is retained as well. Existing `/tmp` and `/run/shm` directories
are never adopted or deleted by this feature.

For Kbuild, only positively identified object-only subdirectories are collected.
Kernel configuration, generated headers, finished images, modules, signing keys,
unknown files and root-level `vmlinux.o` are retained. See
[the GC safety rules](build-artifact-gc.md) for full eligibility criteria.

Compiler caches and completed build outputs are different storage budgets. A
compiler-cache limit does not bound all `target` directories. Enabling cache reuse
does not reclaim outputs created before this change.

## Configuration

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `CODEX_GUI_BUILD_CACHE` | `1` | Enable automatic compiler-cache configuration; `0` preserves managed TMPDIR but disables wrappers/incremental overrides. |
| `CODEX_GUI_BUILD_CACHE_MAX_GIB` | `20` | Configured limit for **each** of sccache and ccache; integer 1–1024. |
| `CODEX_GUI_MIN_FREE_GIB` | `10` | Free-space floor before admitting tasks; finite 0–1024. |
| `CODEX_GUI_TASK_RESERVE_GIB` | `2` | Estimated extra free space reserved for each active/new task; finite 0–1024. |
| `CODEX_GUI_GC_PROCESS_HELPER` | `0` | Opt in to the separately installed, read-only process observer when same-user `/proc` inspection is denied. See [setup and removal](gc-process-helper.md). |

To disable the byte admission budget, set both free-space values to zero. Disk
inspection and inode checks still apply. Change configuration in the GUI's launch
environment and restart the GUI through the normal update procedure.

## Platform boundaries

Linux and WSL use statvfs and the Linux process observer. macOS supports
capacity checks and workspace scratch on plain paths. Use a canonical home
path and keep the sccache socket path under the documented length limit.
Without Linux procfs, GC reports unknown usage and retains the data. When
process visibility is incomplete, both collectors skip SQLite header probes
so a preview cannot refresh file access times on macOS. The
optional helper is Linux-only. The macOS CI job covers the storage and cache
configuration suites with fake compilers. See [acceptance evidence and limits](storage-validation.md).

## Validation

```
python -m pytest -q tests/test_storage.py tests/test_build_environment.py tests/test_artifact_gc.py tests/test_gc_processes.py tests/test_codex_runner.py
CODEX_GUI_BROWSER=1 python -m pytest -q tests/test_ui_storage_browser.py
```

Tests use disposable repositories, databases and fake provider executables.
Real compiler-cache hit rates and real provider shell execution require local
acceptance testing with the installed tool versions; no paid model call is part
of these tests.

References: [Cargo output](https://doc.rust-lang.org/cargo/reference/build-cache.html),
[sccache configuration](https://github.com/mozilla/sccache/blob/main/docs/Configuration.md),
[ccache](https://ccache.dev/manual/latest.html),
[Kbuild output](https://www.kernel.org/doc/html/latest/kbuild/kbuild.html).
