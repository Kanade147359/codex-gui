# Build artifact GC (P0)

Open **Storage** (`/storage`) to inspect build caches, change retention, run a Dry Run,
or review previous runs. The summary and excluded-reason counts load by default.
Directory rows remain collapsed and are fetched on demand in pages of 30, 50 or
100, optionally filtered to candidates or excluded entries. UI startup and
refresh never fetch all item rows or all historical report JSON blobs. Retention defaults to **5 days** and deletion defaults to
**disabled**. The existing scheduler runs a scan at startup if due, then at most
once per 24 hours (a manual run also resets that interval). When deletion is off,
these scheduled runs are Dry Runs. Enabling deletion explicitly allows scheduled
and manual deletion; the manual GC button stays disabled otherwise.

## Read-only production analysis

Run from this checkout, without starting a development GUI or using its HTTP API:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m app.artifact_gc \
  --home "$HOME/.local/share/codex-gui" \
  --retention-days 5 \
  --progress \
  --output /tmp/codex-gui-build-artifacts.json
```

Use the actual `CODEX_GUI_HOME` if different. The command opens the existing DB
with `mode=ro`, never constructs `Database`/`TaskManager`, never creates a lock or
migrates the DB, and has **no deletion option**. The JSON report includes every
found cache's path, allocated bytes, last use, owning tasks, nested Git worktrees,
candidate flag and exclusion codes. The console prints the counts/capacities and
exclusion totals when `--output` is supplied. Output must be outside the data
home and cannot overwrite a symlink. The UI's Dry Run additionally saves its
audit record in the normal DB; neither form modifies cache contents.

The UI reads `GET /api/artifact-gc/summary`, then requests
`/api/artifact-gc/runs/{id}/summary` when selecting a historical run and
`/api/artifact-gc/runs/{id}/items?kind=candidate&offset=0&limit=30` only
when the detail panel opens. The POST `/api/artifact-gc/run?compact=1` returns
summary metadata and a run ID without transmitting every discovered path.
The legacy `GET /api/artifact-gc` and full POST response remain available
for existing clients. Saved audit reports and GC decisions are unchanged.
The Storage page identifies the GUI process's helper opt-in and distinguishes
`更新` (reload the latest saved result) from `Dry Run` (start a new scan).
A successful shell `--check` does not change the already-running GUI process.

Run analysis in the host PID and user namespaces. The collector checks the
initial Linux namespace identifiers, procfs visibility and a live process of
the caller. A recognizable PID 1 alone cannot clear a private namespace.
Missing evidence or an unresolved build environment alias excludes collection.
The [optional process observer](gc-process-helper.md) can add busy roots.
Protocol v3 cannot certify environment aliases denied to the local observer,
so those observations remain incomplete even after a successful response.

## What can be collected

- Only tasks registered in the DB, below `CODEX_GUI_HOME/worktrees`, are searched.
  Discovery walks nested directories and registered Git worktrees, including
  worktrees inside otherwise unknown `build/` directories.
- `target/` requires a local `Cargo.toml`, `.rustc_info.json`, and a Rust profile's
  `deps/` directory (including cross-compilation profiles).
- `build/` requires a local `CMakeCache.txt` proving both the source directory and
  build directory, plus `CMakeFiles/`. Unknown build systems are reported and
  excluded. Nested source project manifests disqualify the enclosing build.
- Kbuild output requires its generated Makefile to identify that output and Linux
  source in the same managed Git worktree, plus `.config`, `include/config/auto.conf`
  and `include/generated/autoconf.h`. Only lower directories containing `.o`,
  `built-in.a` or `lib.a` and matching command records qualify. Configuration,
  headers, images, modules, keys, unknown files and root-level `vmlinux.o` stay.
  Evidence is read with `O_NOATIME`; failure to do so excludes the candidate.
- Git must recognize each enclosing worktree. Caches must be ignored by Git,
  contain no tracked or nonignored untracked files, and contain no Git metadata,
  logs or databases. Dirty source files elsewhere in a worktree are preserved;
  Git state is inspected without refreshing/writing its index or running fsmonitor.
- `required_paths` / `required_changed_paths` in completion contracts are protected
  along with their enclosing caches. An unbound Artifact request protects its
  source path until the consumer has a durable attachment. Reverse references
  are inventoried inside other caches too, even under a pruned target. Place `.codex-gui-keep` in a cache or any
  ancestor within its task worktree to explicitly preserve it.

Only `completed`, `failed`, `stopped` or `blocked` owners can qualify. Running,
starting, queued, retrying, dependency-waiting, interrupted and quota-waiting owners,
Needs Review, completion checks, and pending scheduled instructions protect their
caches. All overlapping registered owners are checked. Historical PID/claim fields
on finished tasks are not mistaken for live processes.

Last use is the latest regular-file access, modification or change time, or the
owner task's start, last turn or finish time. Directory creation/mtime is never
used as age evidence. Empty caches, missing/invalid finish times, inspection errors
and unknown process visibility are excluded. File metadata updates can extend
retention conservatively. A cache must have no use within the retention period.

Symlink paths/components/contents, mounts, special files, custom Cargo target
configuration, references from other managed paths and shared caches are excluded.
Linux mountinfo is checked during inspection and again before removal to
catch same-device bind mounts that a device-number check misses. Common
loose source extensions, project manifests and database sidecars also exclude
ignored output and scratch directories. Put a `.codex-gui-keep` marker in any
directory containing irreplaceable data, especially files without recognizable
extensions. GC cannot infer the purpose of arbitrary ignored files.
Hardlinks are allowed only when every link to each inode is confined to that same
cache. Disk usage counts an inode once, including across overlapping scan entries;
individual entries can overlap, so their sizes must not be summed independently.
Symlink destinations and skipped mounts are not traversed. `size_complete=false`
means the displayed bytes are a lower bound.

## Coordination and persistence

Deletion holds an exclusive `flock` gate shared with the existing `_dispatch`
claim/launch path. Dispatch also takes a short nonblocking exclusive lock so
capacity admission and task claims are serialized across processes; tasks queued during
collection stay queued until the scheduler can dispatch them. Already claimed
jobs have protected active/queued DB states before the lock is released. A separate
collection gate prevents duplicate manual/daily runs without blocking dispatch
for Dry Runs. These gates apply to GUI processes running this version; the
standalone CLI is intentionally only an uncoordinated, read-only snapshot.

### Deletion boundary

All three triggers use the same eligibility policy and launch gate. Pressure
does not shorten retention. The worker rechecks the hourly pressure or daily
interval after acquiring the run lock. A busy gate leaves history unchanged
and waits for the normal scheduler tick.

Dry Run lists the full inventory. Each deletion run attempts at most eight
build directories and eight scratch directories, largest first. Failed
attempts also consume this budget. This bounds repeated full inventories
while launches wait, without bypassing the two fresh checks per candidate.
It does not bound the duration of an individual walk. Additional candidates
are marked `deferred_to_next_run` and the run is reported as partial. The
next manual or scheduled pass starts with fresh evidence.

GC checks managed worktrees, their nested output
trees and the whole managed scratch root for reverse links and Cargo output
paths. Only registered worktrees can supply build candidates. Both Cargo
configuration names, ancestor directories and the GUI's Cargo home are covered.
If checkout creation is pending, an existing directory can still protect
other outputs by reference. It cannot authorize deletion of build artifacts
or managed scratch. Git index and ignore inputs must be verifiable during
preview, before a build candidate can use a slot in the deletion pass.
For both collectors the established checkout must be registered in the
recorded repository. Its Git common directory must match that repository
and HEAD must name the task branch. A detached HEAD, renamed branch or
different repository leaves build outputs and scratch in place. New
commits on the original branch are allowed.
TOML tables, dotted keys and inline tables resolve relative to the parent of
the configuration directory. Invalid TOML, includes, unresolved aliases,
unsupported output templates, mounts and incomplete discovery stop collection.
Cargo metadata reads require no-atime support so a preview cannot extend
retention. On Linux, reverse links and configured paths are compared by
device and filesystem-relative path as well as by resolved name. This covers
external bind aliases in the observer's mount namespace, including mounts
below referenced directories. A newer parent mount can hide an older child
mount without removing it from mountinfo. The observer considers all covering
mounts, so an ambiguous alias can retain extra data. A change to the mapping
during verification invalidates the plan.

The collector binds the file list, device and inode, ownership, times, keep
locations, Git index and reference sources to an in-memory plan. Git inputs
include worktree and shared configuration, `.gitignore`, the common
`info/exclude` and the effective `core.excludesFile` or default ignore
file. Creating a previously absent exclusion file invalidates the plan.
Every enclosing Git index must be clear of tracked paths under the candidate,
including outer indexes above a nested linked checkout.
The collector requires two matching plans. Two short SQLite write reservations protect the rename
and the decision to purge. Recursive walks, process observation and physical
deletion run outside the database lock. The launch gate stays held.
The ordered database snapshot covers worktree ownership and paths, task and
completion state, retention times, contracts, pending inputs and scheduled work.
An unrelated task's token usage does not invalidate a claim.
Both collectors check the 16-byte SQLite signature even on files with no
extension. Linux reads use `O_NOATIME`. Encrypted or nonstandard databases
without a recognized filename or signature need an explicit keep marker.

1. Refuse a non-owned or group/world-writable removal path. Create a private
   mode-0700 directory under the same managed root. Flush the original path
   and identity to `origin.json` before moving anything.
2. Rename the **entire** directory into `tree` in one filesystem operation.
   A user moving the original away first leaves GC without that name.
   A replacement with another identity cannot pass the claim. No file is
   unlinked via an open descriptor on the original task directory.
3. Probe both names and the owner worktrees after detachment. Existing open
   files and working directories can now appear under the staged path. The
   observer compares PID membership, start times, UIDs, thread membership,
   mount namespaces and mount tables across the observation. A clean exit can
   trigger one fresh scan. Churn, missing evidence and busy roots stop removal.
   File descriptors, working directories and executables use the kernel's
   `fdinfo` mount ID. An inherited descriptor or working directory on an
   unlisted mount blocks deletion. The local observer verifies device and
   inode for mappings on relevant filesystems. A privileged observer uses
   kernel `map_files` links and never resolves caller-provided map paths.
   The probe also considers underlying mounts covered by newer mounts.
   A different process root, including a chroot, prevents a complete observation.
   The 4,096-root transport limit applies only to the optional helper. Larger
   local scans still require complete visibility.
4. Check the staged inventory, original parent, remaining siblings, keep
   markers, Kbuild marker access times, owner record and reverse-reference
   evidence. A task, pending input
   or settings change committed during verification vetoes the purge. Once
   the second reservation ends, the original name is absent and later requests
   cannot recover the retired data. Only the detached tree can be purged.
   Each file moves to `entry` for identity checking before
   unlink. Only empty directories are removed. No recursive fallback exists.

The exclusive GUI gate covers cooperating launches. The rename cuts off new
lookups of the old path, which may be briefly absent even on an aborted claim.
Neither procfs nor SQLite freezes unrelated users. Another same-UID writer can
still act via an open descriptor, manipulate private staging, change a link or
create a keep marker after the decision. Other users, external configuration,
arbitrary path strings and processes outside the visible host are outside the
guarantee. Use Dry Run only if external writers can race GC. A process snapshot
cannot certify future inactivity. No Git worktree or branch is removed.

### Interrupted collections

GC tries an exclusive rename back into the unchanged parent. An occupied
name, a changed parent or a platform without exclusive restore leaves the
data in place for manual recovery. A crash can leave a partial tree. Previously
unlinked bytes cannot be recovered by GC. The next run reports
`gc_recovery_required` for leftover `.gc-*` directories in `worktrees` or
`tmp/tasks` and blocks further deletion. It never replays a disk journal.
Keep deletion disabled, stop competing writers, check the audit record and
compare `origin.json` with the path and device/inode of `tree`. Preserve
`entry` separately if present. Archive the entire recovery directory outside
the managed roots before reconciling surviving files manually. Never overwrite
a recreated destination or trust a journal alone as proof of ownership.

### Settings and audit

Retention and deletion permission share one SQLite statement with
`artifact_gc.policy_version`. On upgrade an unversioned ON may reflect a
torn save. The migration switches it to OFF and retains the duration. New
atomic settings survive restarts. The idempotently created `artifact_gc_runs` table
records mode, trigger, start/end, status, full report and released bytes. An
unfinished previous run is marked interrupted by the next run. Partial removal
errors are recorded, with `released_bytes_incomplete=true` rather than claiming
an exact freed total. Shutdown drains the GC worker before closing the DB.
Sources, task history, branch, Git registration and Codex thread metadata are
never changed by GC; resumed tasks can regenerate caches in the same worktree.

## Validation

```sh
python -m pytest -q tests/test_artifact_gc.py
CODEX_GUI_BROWSER=1 python -m pytest -q tests/test_ui_storage_browser.py
```

Both use isolated temporary repositories, worktrees and DBs, fake Codex, and
an ephemeral localhost browser-test port. The tests cover four/six-day retention,
file access and task use, nested worktrees, protected states, symlinks and ancestor
replacement, internal/external hardlinks, explicit artifacts, CMake proof, real
process detection, a real worker/dispatch race, daily idempotence, audit persistence,
read-only CLI behavior, and continuation in the same thread after actual GC of
temporary test caches. No production deletion is part of validation.
