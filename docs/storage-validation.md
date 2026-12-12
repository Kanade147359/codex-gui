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

## Repeatable owner acceptance

1. Leave automatic deletion off. Use a disposable canonical GUI home and a
   separate loopback port if running the GUI. Never point a second GUI at a
   live database. Run the commands in [build storage](build-storage.md#validation).
2. From a normal WSL shell in the checkout, run the following read-only
   observer test. It creates and removes only its own temporary probe.
   Expected busy indexes are `[]`, `[0]`, `[]`. Any unknown result blocks
   acceptance for deletion, even if these indexes match.

```bash
CODEX_GUI_GC_PROCESS_HELPER=0 python3 - <<'PY'
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from app.gc_processes import inspect_usage

with TemporaryDirectory() as directory:
    def probe():
        result = inspect_usage([Path(directory)])
        print(result["source"], result["busy"], result["unknown"],
              Counter(item["reason"] for item in result["errors"]))
    probe()
    with (Path(directory) / "test").open("w"):
        probe()
    probe()
PY
```

3. Only with owner approval, use the [reviewed helper procedure](gc-process-helper.md)
   for protocol 3 and rerun with the opt-in enabled. Never relax visibility
   checks. Verify that mounting an idle alias alone leaves it idle and a
   process using the alias is detected. Real privileged and bind-mount
   acceptance remain outstanding. Synthetic namespace fixtures cover both.
4. In Storage, confirm the delete switch is off and deletion is disabled.
   Select **Dry Run**, inspect the new run ID and compare candidates with the
   disposable sources, uncommitted edits, declared outputs, DB and active
   tasks. Require zero released bytes, unchanged content and no protected
   candidates. Refresh must reuse the saved run. Keep automatic deletion off.
5. Before merging, require green final-head Actions, independent review and
   resolution of all P0/P1/P2 findings. A skipped test supplies no evidence
   for the corresponding platform or provider.
