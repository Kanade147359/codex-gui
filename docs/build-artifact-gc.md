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

Each deletion uses an in-memory list of verified files and directories.
After a fresh process probe, GC repeats the eligibility and reference checks
and requires the same list and metadata. A SQLite write reservation protects
the final task, pending input and policy comparison through removal. This can
delay other writes during large collections. Existing automatic deletion
preferences cannot skip these checks.

GC opens directories relative to parent descriptors without following links.
Each file is moved to a private staging directory beneath the managed root
and checked against the list before unlinking. Directories are removed only
when empty. An unexpected entry or changed identity stops that removal.
GC attempts to restore a mismatched file without overwriting its old name.
If restoration is impossible, inspect the reported `.gc-*/entry` path manually.
An interrupted operation may leave staged files. Previously removed files
cannot be rolled back. The launch lock coordinates GUI jobs, but cannot freeze
unrelated external writers. Keep deletion off when other writers may race GC.
No Git worktree or branch operation is performed. Managed scratch uses the
same gate and audit run. See [build storage](build-storage.md).

Settings reuse `app_settings` (`artifact_gc.retention_days`,
`artifact_gc.auto_delete`). The idempotently created `artifact_gc_runs` table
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
