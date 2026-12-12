# Storage acceptance for PR #27

## Integration on 2026-12-12

The starting PR head was `ae722d1`. Integration with main `8807c0f` required
one import-order resolution in `app/routes.py`. The previous
[Actions regression](https://github.com/Kanade147359/codex-gui/actions/runs/48222687059/job/148026577525)
failed because the file-reading test double invoked the host Codex executable
for its image probe. With Codex absent the backup test reproduced HTTP 400.
The test now verifies the async probe call and still checks real Git, SQLite,
image bytes, attachment references and restored reservations.

All local checks used temporary data. No production database, live GUI,
privileged helper, real provider or existing compiler daemon was used.
The PR description records the final head, CI results and review status.

| Check | Observed result |
| --- | --- |
| Python 3.12, focused suite including Playwright 1.56 Chromium tests | 347 passed during integration. The storage suite then passed 61 tests including missing procfs. |
| Mobile Chromium, width 390 | 105 saved rows. No details request on initial load. Checked reason counts, partial sizes, candidate/all/excluded filters, 30/50/100 limits, next/previous, last page, history and Dry Run. |
| API and SQLite | 1,474 items per saved report, bounded summary response, filtered pages, preserved full audit records. |
| WSL2 compiler smoke | Two disposable working directories, separate scratch and outputs, stable TMPDIR/TMP/TEMP on resume. With a 1 GiB setting per tool, ccache 4.12.3 reported 3 hits in 4 GCC compiles. sccache 0.21.0 reported 2 hits in 4 rustc library compiles, both on repeat builds. Both reported 1 GiB limits. Cross-directory Rust hits and eviction under sustained pressure remain unverified. |
| WSL2 host process probe, Linux 6.18.58.1, helper disabled | Empty and closed probes returned no busy roots. An open FD and a child cwd each returned root 0. All four observations remained unknown with permission denials. Thread churn also occurred. Inside the isolated PID namespace the reason was visibility_unknown. **Complete host visibility remains unverified.** |
| GC | Default deletion off, Dry Run preserved file identities, sizes and mtimes and reported zero release. Destructive test cases use only disposable fixtures. Missing ownership, active jobs, pending work, incomplete observations and bind mounts exclude removal. |

## WSL2 acceptance follow-up on 2026-12-12

The application and regression tests are unchanged from `308945e`. The follow-up
adds a [disposable check](../tools/check_storage_gc.py) and operator instructions.
The final commit and its Actions run are linked from PR #27. Independent review
was unavailable because the agent thread limit was reached. No severity sign-off
was obtained. Keep the draft open for an independent reviewer.

The check creates seven Git worktrees, a separate SQLite DB and three scratch
directories. It advances only the test process clock ten days for retention.
The filesystem, Git inventory, task ownership and process observer are real.
Both WSL runs used the assigned ext4 filesystem, disabled the helper, left
automatic deletion off, released zero bytes, preserved all 50 file hashes,
inodes and mtimes and seven task records, and passed SQLite integrity checks.

| Probe | Real process observation | Dry Run result |
| --- | --- | --- |
| Private user, PID and mount namespaces with tini as PID 1 | Only the FD holder was busy. No unknown. | Both eligible entries identified, all eight protected entries excluded. |
| Normal WSL host namespace | Only the FD holder was busy. Four permission denials left visibility unknown. | Zero candidates. Nine entries had incomplete process visibility. One had invalid ownership. Host acceptance remains inconclusive. |

Eligible entries were an idle Rust target and its owned scratch. Protected
entries were a running task's target and scratch, an open target, a declared
artifact, ignored source, a database, a keep marker and mismatched scratch
ownership. The two positive results cover this fixture only. A separate WSL
probe created a bind alias inside a private child mount namespace. It returned
idle, busy, idle before, during and after opening the aliased file, with no
unknown observations. No system mount or privileged helper was changed.

For both exec and app-server test doubles, raising the admission minimum to
23 GiB against about 15 GiB measured free space delayed initial checkout and
a continuation. Reducing the minimum to 1 GiB allowed one attempt per turn.
Repeated scheduler ticks preserved the thread, pending work and uncommitted
edit without a retry. This exercise changed only test settings. The storage
suite also injects disk and inode exhaustion and recovery.

## Owner runbook

From a reviewed checkout in a normal WSL shell, use the project Python
environment with development dependencies. The check needs no running GUI.
It creates a fresh home under the temporary directory and never opens the
configured production DB. Use an existing writable directory on the desired
filesystem as `TMPDIR`. Leave deletion disabled throughout.

```bash
CODEX_GUI_GC_PROCESS_HELPER=0 python -m tools.check_storage_gc
```

The two probe indexes represent the idle and open worktrees, respectively.
Require `busy [1]`, `unknown False`, two candidates, eight protected entries,
zero released bytes, unchanged files and tasks, and SQLite integrity `ok`.
An inconclusive result exits nonzero. A busy index means an observed
reference. Unknown means the observer could not clear the remaining roots.

For a reproducible positive control on WSL or Linux with unprivileged user
namespaces and an available tini binary, use the following isolated command.
No sudo is required. A successful isolated run cannot clear host uncertainty.

```bash
CODEX_GUI_GC_PROCESS_HELPER=0 unshare --map-current-user --mount \
  --propagation private --pid --fork --mount-proc -- tini -- \
  python -m tools.check_storage_gc
```

The WSL host had a protocol 2 observer installed. This PR requires protocol 3.
The old helper was neither invoked nor modified. If the ordinary host check
reports permission denials, only the owner may authorize a replacement after
reviewing the [helper and installer](gc-process-helper.md#install-from-a-reviewed-checkout).
Run the preflight first. Stop on errors. The second command installs privileged
files and must wait for explicit approval. The final commands verify the
observer and repeat the disposable test on the host.

```bash
bash tools/install-gc-process-helper.sh --check
# Owner approval required before installation
bash tools/install-gc-process-helper.sh
CODEX_GUI_GC_PROCESS_HELPER=1 /usr/bin/python3 -I -S app/gc_processes.py --check
CODEX_GUI_GC_PROCESS_HELPER=1 python -m tools.check_storage_gc
```

Require complete observations and the same candidate set on the host.
Permission fallback cannot clear other errors. Preserve exclusions and inspect
the reported stages if visibility remains unknown. Do not enable automatic GC,
restart the service or point another GUI at production for these checks.
Before merge, obtain independent review of the final diff and resolve any
P0/P1/P2 findings, then confirm final-head CI and the remaining acceptance gates.
