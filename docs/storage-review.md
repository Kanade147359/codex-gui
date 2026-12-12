# Storage review follow-up for PR #27

[Independent review of a0164d0](https://github.com/Kanade147359/codex-gui/pull/27#issuecomment-7645048091)
against main `8807c0f`. The table records implementation and regression evidence.
Independent approval of the revised head is a separate decision.

| Finding | Change | Focused regression |
| --- | --- | --- |
| P1.1 Pending inputs | Include unbound Artifact requests in the source snapshot. Compare under SQLite write reservations at detachment and the purge decision. A committed attachment releases the hold. | `test_pending_input_survives_gc` covers storage, dependency and final-probe registration. `test_gc_final_decision_excludes_other_sqlite_writers` uses a second connection. |
| P1.2 Late content | Freeze an in-memory list of names and identities before the last probe. Recheck contents, references and ownership, claim only listed files in private staging and remove only empty directories. | Both `test_late_protected_*` cases, `test_removal_only_unlinks_validated_entries` and `test_scratch_owner_replaced_during_probe_is_not_authority`. |
| P1.3 Hidden reverse links | Continue reference discovery in pruned output subtrees. Missing, unreadable, mounted or unresolved sources prevent deletion. | `test_hidden_reverse_reference_from_other_target_preserves_kbuild` |
| P2.1 PID scope | Require initial Linux PID and user namespaces, visible procfs and a successfully observed caller process. A saved delete preference cannot bypass this. | `test_init_name_never_suffices_for_process_visibility` |
| P2.2 Environment aliases | Match resolved aliases under ordinary permissions in a shared filesystem view. Unresolved aliases and denied local visibility protect remaining roots, including with v3. | `test_local_environment_symlink_alias_is_busy`, `test_privileged_scan_never_resolves_environment_paths`, `test_permission_denial_cannot_clear_unknown_aliases_with_v3` |
| P2.3 Checkout | Preserve the validated commit for ordinary delayed tasks. Revalidate cwd on the actual commit before creating a dependent worktree. | `test_deferred_checkout_uses_validated_base_and_cwd` |
| P2.4 Cache volumes | Check both compiler-cache children for space and free inodes even when the parent has room. | `test_nested_cache_filesystem_has_its_own_admission_check` |
| P2.5 Cargo settings | Read Cargo configuration and profile policy before setting incremental mode, including when sccache is absent. | `test_cargo_incremental_config_preserved` |
| P2.6 Times | Use the same timestamp validity checks for managed scratch and compiler outputs. | `test_invalid_scratch_time_blocks_collection` |
| P3.1 Removed worktree | Keep scratch for manual review and explain that decision in Storage and the [operator guide](build-storage.md). | `test_removed_owner_keeps_scratch_for_manual_review` |
| P3.2 Observer display | Separate configured preference, installation checks and the last recorded observation. Store only source and status flags. | `test_gc_recorded_observation_is_limited_and_per_run`, `test_storage_distinguishes_opt_in_from_audited_result` |

## Review of 139e6f7

The [second review](https://github.com/Kanade147359/codex-gui/pull/27#issuecomment-7645853450)
has six reproductions. Test-only commit `ebfdb44` produced 25 failures and
eight passing controls on the reviewed implementation.

| Finding | Failing cases before the fix | Test selection |
| --- | ---: | --- |
| P1.1 Late protection changes | 3 | `protection_changes_inside_last_inventory` |
| P1.2 Archived tree drained by FD | 1 | `never_follow_tree_moved_to_archive` |
| P1.3 Scratch references | 2 | `managed_scratch_reverse_reference` |
| P1.4 Process and mount changes | 8 | `process_inventory_stays_consistent`, `reopened_policy_and_process_churn` |
| P2.5 Cargo spelling and unknown configuration | 9 | `cargo_reverse_reference` |
| P2.6 Torn policy | 2 | `settings_atomic_across_connections`, `interrupted_policy_save_rolls_back` |

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_gc_processes.py -k test_review_
```

The reopened-policy matrix covers daily, storage pressure and manual GC
with a new PID, a busy control and two reclaimable idle outputs. Additional
tests cover unversioned ON, conflicting restores, interruption and abrupt
process exit after a real directory claim in each managed root. The previous
file-swap test injects changes via the same parent FD as GC after detachment
and also verifies the archived original. See the [safety boundary and recovery
procedure](build-artifact-gc.md#deletion-boundary).

## Independent review of d811d02

The full PR review found five more P2 issues. All eleven new cases in
`d42746c` failed before the fixes. The pressure scheduler now uses the
shared UTC parser. SQLite counts only active or claimed rows using a partial
index. Both backends prepare the compiler environment off the event loop
and honor Stop before launch. Scratch previews share one reverse inventory.
Build and scratch previews apply the same permission rules as removal.

```sh
python -m pytest -q tests/test_storage.py tests/test_artifact_gc.py \
  -k 'pressure_gc_accepts or shares_a_single or build_preparation_does or permissions_excluded or admission_counts_claimed'
```

## Independent review of 77dbc50

Seven cases in `dd0aa9a` reproduced one P1 and three P2 issues. Both
collectors allow reads during the post-claim probe and physical purge. A
policy change during the probe restores the tree. A local observation can
exceed the helper request limit. Busy workers avoid an immediate reschedule
and staggered workers recheck pressure eligibility under the collection lock.
The parallel-execution regression now waits for three distinct positive PIDs
because compiler discovery can still be in progress when task creation returns.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_gc_processes.py \
  -k 'staggered_pressure or busy_pressure or database_available_during or local_observation_is_not'
```

## Independent review of 3f6889e

Six cases in `76a8730` reproduced one P1 and three P2 issues. A relative
`CARGO_HOME` is evaluated from the task cwd. Discovery also inventories
matching nested homes. Unbound Artifact requests use a partial index on
the source task. A retry waiting for its first checkout retains the same
timer and validated commit after restart. Competing sccache writers publish
only complete configuration bytes without overwriting the winning file.
The HTTP scheduling and attachment E2E tests wait for actual turn state and
assert successful steering, attachment counts and thread continuity.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_storage.py tests/test_build_environment.py \
  -k 'relative_cargo_home or competing_creators or pending_inputs_snapshot or deferred_checkout_retry'
```

## Independent review of 0d3133e

Eight cases in `1e0fdef` reproduced two P1 and two P2 issues. Worktree
links and Cargo paths through external bind mounts protect both kinds of
output. An unrelated mount on the same device still allows collection.
Reading Cargo configuration leaves scratch file access times unchanged.
Autopilot retries admission before creating a task or materializing inputs.
The checkout policy now survives removing the last dependency. A migrated
pending checkout follows the base ref as it did on main.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_storage.py tests/test_autopilot.py \
  -k 'retries_checkout_before or external_bind_reverse or scratch_config_read or deferred_checkout_uses'
```

## Independent review of 0b65149

Ten cases in `d91f494` reproduced two P1 and one P2 issues. An open
descriptor can refer to an older mount even after another filesystem
covers its name. The observer correlates mount IDs and retains known busy
roots when an inherited descriptor has no visible mount. The reverse
inventory includes descendant mounts exposed by a directory reference.
Autopilot checks admission before claiming work once per workflow tick and
checks again under the checkout lock. A late denial still leaves no task.

```sh
python -m pytest -q tests/test_gc_processes.py tests/test_artifact_gc.py tests/test_autopilot.py \
  -k 'obscured_by_overmount or inherited_unmapped or external_bind_reverse or retries_checkout_before'
```

## Independent review of b828a5d

Nine cases in `4e40c4e` reproduced one P1 and two P2 issues. Detached
mounts backing a cwd, executable or memory mapping can outlive their visible
mountpoint. The observer requires evidence of the backing object. Kbuild
marker reads that change access time during the claim veto the purge.
Persistent directory layout and permission errors fail a turn without
consuming retries on either backend. Other I/O failures retain the existing
recovery policy.

```sh
python -m pytest -q tests/test_gc_processes.py tests/test_artifact_gc.py tests/test_storage.py \
  -k 'marker_read_after or detached_backing_mount or invalid_build_directory'
```

## Independent review of 8c70c42

Eight cases in `d8e1b11` reproduced one P1 and three P2 issues. Retried
first launches still require successful prerequisites after restart unless
the user chose Run Anyway. The reverse inventory prunes same-device mounts
before descending, including during Kbuild discovery. Transient sccache
I/O errors preserve their error code. Concurrent database upgrades acquire
a SQLite write reservation before inspecting and altering each table.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_storage.py tests/test_build_environment.py \
  -k 'same_device_mount_never or concurrent_checkout_policy or sccache_config_preserves_transient or deferred_checkout_retry'
```

## Independent review of 34bd60f

Seven cases in `72601ca` reproduced one P1 and three P2 issues. Five failed
on Python 3.12 and two Cargo policy cases failed on Python 3.10. Process
roots must agree throughout observation. Completing a legacy pending checkout
persists first-launch state in the same update. Both collectors protect
extensionless SQLite databases, and Python 3.10 uses tomli for build policy
as well as discovery.

```sh
python -m pytest -q tests/test_gc_processes.py tests/test_artifact_gc.py tests/test_storage.py \
  -k 'process_root_mismatch or legacy_retry_crash or extensionless_database'
python3.10 -m pytest -q tests/test_build_environment.py -k cargo_incremental_config_preserved
```

## Independent review of 1d6e413

Five cases in `4be4899` reproduced one P1 and two P2 issues. Storage
admission now precedes scheduled claims, with another prerequisite check
at task dispatch. Deferred checkouts recheck the budget after the repository
lock. Recovery verifies registration and the pinned checkout identity before
reusing work, preserving uncommitted changes even on a mismatch.

```sh
python -m pytest -q tests/test_storage.py tests/test_scheduled_instructions.py \
  -k 'scheduled_dependency_revoked or claimed_scheduled_instruction or waiting_for_checkout_lock or completed_deferred_checkout'
```

## Independent review of 4b30608

Six cases in `9ecd341` reproduced two P1 and two P2 issues. Recovery rejects
an initializing Git registration or missing index. A retired owner record
cannot authorize collection or launch against a replacement directory.
A terminal prerequisite failure releases an unstarted scheduled reservation.
Manual retry of a failed launch reclaims the instruction before execution.
The retry test sets up the prerequisite before recording launches so the
recorder sees only the scheduled target.

```sh
python -m pytest -q tests/test_storage.py tests/test_scheduled_instructions.py \
  -k 'retired_scratch or claimed_scheduled_terminal or scheduled_manual_retry or completed_deferred_checkout'
```

## Independent review of 4c55d4b

Test-only commit `49eedd9` reproduced two P1 issues and a P2 shutdown
issue. Both GC and launch now require proof of the scratch generation
inside the directory. The app-server checks first-launch dependencies
after thread preparation and saves the thread for resumption if it must
wait. Shutdown releases an unstarted checkout for the next GUI instance.
An explicit Stop remains terminal.

The same commit reproduced a descriptor closing during observation.
The snapshot stays incomplete while other evidence of use remains visible.
With a child starting in the observed directory, 9 of 160 probes missed
that evidence before the change and zero of 160 missed it afterwards.

```sh
python -m pytest -q tests/test_storage.py tests/test_dependencies.py tests/test_gc_processes.py \
  -k 'inherited_unmapped or external_replacement_cannot or generationless_scratch or shutdown_preserves_unstarted or dependency_revoked_after_thread or stop_waiting_for_checkout'
```

## Independent review of 3987409

Test-only commits `e1bc9ff` and `f0b3c79` reproduced eight cases covering
two P1 and one P2 finding. Build GC watches shared Git exclusion rules,
including initially absent files and changes to the configured global path.
A stable rule still permits collection. Checkout recovery and launch check
the actual working directory even after a queued restart. Shutdown during
Git creation preserves the completed checkout and queues its first turn.
An explicit Stop wins over a subsequent shutdown.

```sh
python -m pytest -q tests/test_storage.py tests/test_artifact_gc.py \
  -k 'git_exclusion_inputs or stop_during_git_add or completed_deferred_checkout'
```

## Independent review of 3af0922

Six cases in `8ebd5c6` reproduced three P1 findings. A requeued first
launch must still match its pinned Git registration, branch and commit.
Ordinary untracked changes survive. Mount translation includes ancestors
that may obscure a descendant mount in both collectors. If a prerequisite
fails before a scheduled instruction launches, the transaction also cancels
its Autopilot operation and blocks the node for owner action. Its unsent
prompt remains in history outside the acceptance criteria.

```sh
python -m pytest -q tests/test_storage.py tests/test_artifact_gc.py tests/test_autopilot.py \
  -k 'external_bind_reverse or stop_during_git_add or revoked_scheduled_owner or T11_scheduled'
```

## Independent review of 833ff06

The isolated mount check and independent review identified two P2
observation problems. Three failures in `7c897b4` cover zero-padded
addresses in Linux maps and loss of positive FD evidence when a mapping
cannot be verified. The observer now uses unpadded map_files names and
reports both known use and incomplete visibility.

Four failures in `bd321ab` reproduced a P1 shutdown issue on both
backends. Shutdown queues an unsubmitted turn with its prompt, speed,
thread and instruction reservation intact. The restarted manager waits
for prerequisite success and dispatches once. Explicit Stop remains final.
The test simulates a prerequisite running elsewhere while holding the
launch gate so the recorder only observes the scheduled target.

```sh
python -m pytest -q tests/test_gc_processes.py tests/test_scheduled_instructions.py \
  -k 'padded_mapping or shutdown_before_scheduled'
```

## Independent review of 9d8570b

Test-only commits `7a8f34f` and `10282a4` cover three P1 and two P2
findings with nine failing cases and two started-turn controls. An outer
Git index now protects Kbuild and Cargo outputs in a nested worktree.
The second commit isolates the index check from incidental access-time
changes during Git status. Both kinds are collectible after untracking.
Stop wins over dependency wait and shutdown marks pending submissions
before awaiting GC. Legacy retries identify an unsent scheduled prompt
by its running reservation. Scratch publication stages a new generation
so a temporary owner write failure allows retry at the original path.

```sh
python -m pytest -q tests/test_scheduled_instructions.py tests/test_build_environment.py \
  tests/test_dependencies.py tests/test_artifact_gc.py \
  -k 'legacy_scheduled_retry or enclosing_index or stop_wins_over_dependency or shutdown_draining_gc or scratch_publication_failure'
```

## Independent review of 529ae4c

Seven cases in `893a6ef` reproduced one P1 and two P2 findings.
Legacy manual retry checks the latest claimed instruction and message,
including a reservation released by disabling retries or stopping a wait.
Shutdown drains unsubmitted work before SQLite closes. A preparation
exception preserves a shutdown request or honors explicit Stop just as
a successful return does. Once submission begins this path cannot replay
the turn.

The session test also waits for the fake CLI's thread notification before
reading its invocation log. A 250 ms delay before exec reproduced the
missing log. The test asserts exactly one invocation both before and after
the task stops.

```sh
python -m pytest -q tests/test_storage.py tests/test_scheduled_instructions.py tests/test_sessions.py \
  -k 'legacy_scheduled_retry or shutdown_before_scheduled or shutdown_drains_slow or send_is_refused_while'
```

## Independent review of 7c36ba7

Ten failures and four controls in `0cec039` cover a P1 and two P2
findings. The database upgrade reconciles old queued and retry-wait
instructions with failed reservations in one transaction. Reopening the
database twice still results in one dispatch after prerequisite success.
Both collectors retain non-writable directories and scratch with an
unwritable ownership record. Restoring permissions allows collection.
Capacity checks cover the ownership and compiler shim filesystems.

```sh
python -m pytest -q tests/test_storage.py tests/test_artifact_gc.py tests/test_scheduled_instructions.py \
  -k 'nonwritable or owners_volume or nested_cache_filesystem or upgrade_restores_previously'
```

## Independent review of 8d00603

Six failures in `b97f0ec` cover one P1 and two P2 findings. Legacy retries
now match a running reservation even if another instruction with a larger
ID finished in the same second. A released reservation needs unambiguous
evidence. Tests also exercise reopening an already queued ambiguous retry
twice. Compiler shims follow the discovered compiler set. Incomplete process
visibility prevents both collectors from opening payloads to identify SQLite
files, including on hosts without a no-atime read option.

```sh
python -m pytest -q tests/test_storage.py tests/test_artifact_gc.py tests/test_scheduled_instructions.py \
  tests/test_build_environment.py -k 'no_payload_read or shims_track_compiler or legacy_claim_order or ambiguous_legacy_claim'
```

## Independent review of c15fdc2

Four tests in `ff18d98` failed on two P2 findings. A token notification
from an unrelated task prevented both collectors from reclaiming space.
Ten candidates caused 21 full inventories for build outputs and 22 for
scratch. The ordered GC snapshot now excludes telemetry. A pass attempts
up to eight candidates per collector, keeping the final checks intact.
The backlog cases verify that later passes honor new references and
eventually reclaim every eligible directory after the reference is gone.
The WSL preservation check compares both full task rows and GC protections.

```sh
python -m pytest -q tests/test_artifact_gc.py -k 'unrelated_telemetry or deletion_backlog'
```

## Independent review of 8dcddf4

Five failures and one control in `1aac4d4` cover one P1 and two P2 findings.
An unconfirmed checkout can protect another task by reference, but cannot
authorize collection of its own artifacts or scratch. A symlinked Git ignore
configuration now excludes the affected targets before the batch is chosen.
Eight such targets no longer prevent a smaller eligible target from being
removed. Ambiguous scheduled retries in starting or running state fail
without automatic retry once recovery confirms the original process is gone.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_scheduled_instructions.py \
  -k 'unconfirmed_checkout or unverified_git_inputs or ambiguous_legacy_claim'
```

The local session suite stalled during event-loop teardown after both mock
CLI processes had exited. The diagnostic log showed the second turn still
cancelling in `TaskManager._run`. The group passed on rerun. The session
test now asserts that the second turn reaches completed status before teardown
and passed ten consecutive isolated runs.

## Checkout identity after registration

Three cases in `8ac37eb` failed on the established-checkout counterpart
of the pending ownership finding. Build GC removed outputs under the
wrong repository or branch. Renaming the branch during the claim stopped
that attempt but the next preview accepted the directory again. Both the
preview and claim now compare Git's common directory and symbolic HEAD to
the registered owner, and watch the per-worktree HEAD file.

```sh
python -m pytest -q tests/test_artifact_gc.py -k registered_checkout_must_still
```

## Independent review of 7c9ed60

Six failures and six controls in `a342d16` cover one P1 and one P2 finding.
Scratch uses the same checkout registration, repository and branch checks
as build outputs. A worktree moved out of the inventory cannot lose its
referenced scratch when an empty directory replaces it. Positive fixtures
now create actual linked worktrees, including the backlog cases.
Immediate checkout can consume enough space to delay the first launch.
Two additional failures in `e87d2fd` cover saved queues from before the
pin fields existed. Branch and commit changes prevent the first launch.
A continuation on the same thread still accepts subsequent commits.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_storage.py \
  -k 'scratch_checkout_registration or immediate_checkout_loses_admission or deletion_backlog or owned_temp_dry_run or scratch_preview_shares'
```

The dependency cycle test also reached teardown before a requested stop
had settled. Its isolated database showed the predecessor still starting
while the independent task had completed. The test now waits for stopped
status and passed ten consecutive isolated runs.

## Independent review of a050031

Three failures in `e35e21d` cover two P2 findings. A real post-checkout
hook can switch the branch or advance HEAD even when Git exits successfully.
Both cases now preserve the unexpected checkout and stop before submission.
A two-task capacity test consumes the free-space reserve after each Git add.
Each verified checkout waits for renewed capacity without using a retry.
Both tasks eventually run exactly once, with one checkout each.

```sh
python -m pytest -q tests/test_storage.py -k 'deferred_checkout_hook or capacity_lost_while_waiting'
```

## Git index contention in Linux CI at d4e9a14

Two [Autopilot cases](https://github.com/Kanade147359/codex-gui/actions/runs/48956986032/job/150577259083)
reported an existing worktree index lock. The CI log did not identify the
holder. In a temporary repository, pausing a status reader while its optional
lock existed made a concurrent Git add fail with exit 128. With optional
locks disabled the reader created no lock and the writer succeeded.

All four cases in `625cba0` showed that inspecting a touched but unchanged
file could replace the index. GUI status and Autopilot observations now
avoid optional refresh writes. Autopilot checks tracked paths using NUL
delimited porcelain output without rename detection. This preserves binary
and mode changes and avoids counting a timestamp alone as a change.
Patch generation disables the separate diff refresh. Name-only and stat
reports keep Git's usual comparison semantics. Writers still take their
required locks. The GUI never removes a competing Git lock.

```sh
python -m pytest -q tests/test_git_manager.py
python -m pytest -q \
  'tests/test_autopilot_goals.py::test_owner_proposals_do_not_stop_independent_work[propose_only-paths0]' \
  'tests/test_autopilot_semantic_recovery.py::test_semantic_recovery_resumes_same_work_before_independent_acceptance[BLOCKED-blocked]'
```

Both CI cases passed in ten consecutive runs with Git tracing enabled.

## Previous verification

The six P1 reproductions were committed first in `faccb27`. All six failed
on the original implementation because protected files disappeared. The
same selection passed after the change.

```sh
python -m pytest -q tests/test_artifact_gc.py tests/test_storage.py \
  -k 'pending_input or late_protected or hidden_reverse_reference'
```

The [disposable WSL check](storage-validation.md#owner-runbook) on Linux
6.18.58.1 under WSL2 detected only the open FD, reported unknown visibility,
zero candidates and zero released bytes. All 50 files and seven task rows
were unchanged and SQLite integrity passed. The negative control passed.
Full WSL host visibility remains unverified. The normal Linux job exercises
the regression and browser suites. The macOS job covers capacity, scratch,
cache configuration and retention without procfs. See the PR for final job
results, outstanding review and limitations.

Only disposable test data is used for deletion. The installed privileged
observer and production settings are outside this change. Keep automatic
deletion off pending independent review and host acceptance.
