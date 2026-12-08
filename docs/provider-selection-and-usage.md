# Provider selection and usage verification

## Implementation

The task manager remains the owner of worktrees, queue claims, dependency release,
recovery, scheduled instructions, and Completion Gate. `ClaudeRunner` adds Claude
Code's print/stream-json transport to that same process lifecycle. Existing Codex
app-server and exec paths remain available.

Tasks persist `provider` (legacy/default: `codex`) and the owner's confirmation that
Claude extra usage is disabled. The existing `codex_thread_id` column holds the
owning provider's session ID for compatibility; task details also expose
`provider_session_id`. Claude init/result identities must match on resume. The
reported model is pinned after init. No fallback provider/model is selected for a
task. Unexpected process exits may retry the same session; quota, authentication,
configuration, malformed/missing terminal output and semantic BLOCKED do not release
dependents. Scheduled turns reuse the same atomic, serial queue.

Autopilot resolves basic settings, COMMON, node settings and assigned Markdown in
that order. Provider changes clear an inherited model from the other provider.
Claude implementation fixes retain their session/model; independent review starts
with Codex. Existing reviewer isolation remains in place, and completed Claude
review streams can also update the shared quota cache.

| API | Purpose |
| --- | --- |
| `GET /api/options` | Existing Codex catalog, Claude CLI aliases/capability metadata, persisted default Provider |
| `GET/PUT /api/providers/settings` | Default Provider (`codex` or `claude`) |
| `GET /api/providers/limits` | Both Providers in the common display format |
| `GET /api/limits`, `/api/limits/history` | Existing Codex API retained |

Quota windows contain kind, label, reported used percentage, reset timestamp,
remaining percentage (or null), stale flag and color. Snapshots include fetch time,
source, acquisition/auth state and rate-limit state. Missing windows remain visible
as unknown. Claude snapshots persist in GUI settings and retain separate bucket
fetch times; one task's five-hour event cannot refresh an old weekly reading.
The cache is updated synchronously on the event loop, not by concurrent file writes.

Codex refreshes retain their existing 30-second cache; failed/concurrent Dashboard
reads are coalesced. Claude metadata probes are cached for five minutes. Rendering
quota never creates a model turn. Numeric values expire after five minutes or the
reported reset, whichever comes first. No token allowance is estimated.

## Verification (2026-12-08)

After incorporating main `c51e99d`, the complete suite with browser and localhost
CLI smoke enabled passed **1148 tests, 19 skipped, 2 warnings**, in **681.15 seconds**.
The final process-identity correction additionally passed 94 Provider/recovery
tests, and the final Provider browser controls passed at both 390px and 1440px.
These runs overlap; counts are not added together.

Tests used dedicated temporary databases, repositories, worktrees and localhost
servers. Because the work disk and `/tmp` initially ran out of space, test dependencies,
data, Chromium and logs were initially placed in a task-specific `/dev/shm` directory.
After disk space became available, latest-main validation used a worktree-local
ignored `.venv` and a dedicated `/var/tmp` test data directory: Codex sandboxes
hide host `/dev/shm`, and repository-local test data affects AGENTS ancestor discovery.
Production GUI ports, databases, processes and other task worktrees were untouched.

- Original-base full suite with `CODEX_GUI_BROWSER=1 CODEX_GUI_CLAUDE_CLI_SMOKE=1 pytest -q`:
  **1039 passed, 16 skipped, 2 warnings**, 255.47 seconds. The skips retain the
  existing unavailable/opt-in integration gates; real paid/subscription inference
  was not enabled. Warnings: FastAPI/httpx deprecation and an intentional duplicate
  ZIP entry in an import-rejection test.
- After the final UTC-Z timestamp compatibility/display correction:
  `tests/test_usage.py tests/test_providers.py tests/test_providers_browser.py`:
  **37 passed**. This includes Python 3.10 handling of Codex UTC timestamps,
  independent bucket expiry, corrupted cache handling, schema migration/reopen,
  auth failures, parallel Providers, retry/restart/session continuity and schedules.
- Final browser controls at 390px and 1440px: **2 passed**. Image upload, Claude task
  creation, continuation and scheduling via actual buttons, remaining context,
  quota bars, persisted Dashboard defaults and Autopilot model choices were checked.
  These follow-up runs overlap the full suite and are not added to its count.
- Installed Claude Code **2.1.185**, localhost-only response fixture: **1 passed**.
  The child used an isolated HOME/config and synthetic API auth. It produced
  `system`, `assistant`, `result`, terminal `success`, and one local model-response
  request. No statusLine execution or rate-limit event was observed in this setup.
- The same CLI with the adapter's sandbox settings refused startup because socat
  was missing: **exit 1, zero model requests**. It did not fall back to unsandboxed
  execution. No system packages or user settings were changed to make it pass.
- Changed JavaScript passed `node --check`; `git diff --check` passed.

The task branch also incorporates main `c51e99d`, preserving its generic file and
Artifact inputs. A dedicated merge-focused run passed **109 tests**, including the
installed Codex/local-response file transfer smoke and a new Claude file-manifest
ownership/continuation test. Ordinary files are not encoded as image blocks.
A final process-lifecycle correction passed **94 Provider/recovery tests**: live
Claude/renamed launchers are matched by their recorded boot/start-time identity,
adopted after a GUI crash, and reaped on Stop without launching a duplicate task.

The scheduled API regression now waits for the fake turn to be running before
steering and asserts the HTTP response. This fixes a startup timing race without
weakening the completion/dependency assertions.

## Limits

The localhost smoke uses synthetic API authentication only inside the test child;
the production adapter rejects API-key/alternate routes. It does **not** establish
real subscription entitlement, real exhausted-quota behavior, billing state or the
availability of five-hour/weekly/model-specific percentages. Those event fields are
covered by synthetic structured fixtures. Missing information remains unknown in
the UI. Owner confirmation of disabled extra usage is required because the CLI has
no supported read-only account-setting verification for it.

`statusLine.rate_limits` was considered, but no hook or user configuration is
installed: headless statusLine did not execute in the measured setup. Acquisition
uses only ordinary CLI streams, never a private OAuth endpoint or credential
extraction. Exact remaining tokens are not inferred from utilization.

Claude model choices are CLI aliases plus a custom ID, not an entitlement list.
Effort currently uses the CLI default and speed Standard. macOS/WSL execution relies
on Claude's supported OS sandbox; only Linux was measured. Real provider model
turns and physical mobile devices were not tested. No merge into main or production
deployment is part of this change.

Sources: [CLI reference](https://code.claude.com/docs/en/cli-reference),
[headless mode](https://code.claude.com/docs/en/headless),
[rate-limit events](https://code.claude.com/docs/en/agent-sdk/typescript#sdkratelimitevent),
[statusLine](https://code.claude.com/docs/en/statusline),
[sandboxing](https://code.claude.com/docs/en/sandboxing).
