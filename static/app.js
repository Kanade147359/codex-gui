// Codex GUI front end: plain JS, polling. Dispatches on <body data-page>.
"use strict";

const $ = (sel) => document.querySelector(sel);
const ACTIVE = ["queued", "starting", "running"];
const WAITING = ["waiting_dependencies", "retry_wait"];   // the scheduler holds them; no process is running
const BUSY = [...ACTIVE, ...WAITING];

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function hms(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d) ? "" : d.toLocaleTimeString([], { hour12: false });
}
function dt(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return isNaN(d) ? "-" : d.toLocaleString([], { hour12: false });
}
function errText(data) {
  const d = data && data.detail;
  if (!d) return "request failed";
  return typeof d === "string" ? d : d.message || JSON.stringify(d);
}
async function api(method, url, body) {
  const res = await fetch(url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) {
    const err = new Error(errText(data));
    err.code = data && data.detail && data.detail.code;
    throw err;
  }
  return data;
}
const statusBadge = (s) => `<span class="status ${esc(s)}">${esc(statusText(s))}</span>`;
const num = (n) => (n == null ? "-" : Number(n).toLocaleString("en-US"));
const pct = (r) => (r == null ? "-" : r.toFixed(r >= 99.95 || r === 0 ? 0 : 1) + "%");
// ----- Efficiency (credit/API-equivalent estimates, never real subscription savings) -----
const eqCredits = (v) => (v == null ? "-" : Number(v).toLocaleString("en-US", { maximumFractionDigits: 2 }) + " credits eq.");
const eqUsd = (v) => (v == null ? "-" : "$" + Number(v).toFixed(v !== 0 && Math.abs(v) < 0.01 ? 4 : 2) + " eq.");
const eqMultiplier = (v) => (v == null ? "-" : Number(v).toFixed(1) + "x");
const EFFICIENCY_PERIODS = [["today", "Today", "TODAY"], ["7d", "7 Days", "7 DAY"], ["lifetime", "Lifetime", "LIFETIME"]];
function efficiencyRows(a, mode) {
  // `a` is an aggregate (exact / estimated / total buckets). With estimated turns the exact-only part is shown too.
  const t = a.total, hasEst = a.estimated.turns > 0;
  const f = (fmt, path) => { const v = path(t); return v == null ? "-" : fmt(v) + (hasEst ? ` (exact only: ${fmt(path(a.exact))}; includes estimated)` : ""); };
  const rows = [];
  if (mode === "period") {
    rows.push(["Total input", num(a.input_tokens)], ["Cached input", num(a.cached_input_tokens)],
      ["Uncached input", `${num(a.uncached_input_tokens)} (${pct(a.uncached_input_rate)})`],
      ["Cache write", `${num(a.cache_write_input_tokens)} tokens (part of the uncached input; priced separately where a rate is known)`],
      ["Overall cache hit", pct(a.cache_hit_rate)]);
    if (!a.turns) { rows.push(["Savings", "no turns in this period"]); return rows; }
  } else rows.push(["Cache read (cached input)", num(a.cached_input_tokens)], ["Cache write", num(a.cache_write_input_tokens)],
    ["Uncached input", num(a.uncached_input_tokens)], ["Cache hit", pct(a.cache_hit_rate)]);
  if (!t.turns) { rows.push(["Savings", "pricing unavailable"]); return rows; }
  if (mode === "period") {
    rows.push(["Cache write cost (API-equivalent)", f(eqUsd, (b) => b.usd.cache_write_cost)],
      ["Effective input multiplier", f(eqMultiplier, (b) => b.effective_input_multiplier)],
      ["Credit-equivalent saved by cache", f(eqCredits, (b) => b.credits.saved_by_cache)],
      ["API-equivalent saved by cache", f(eqUsd, (b) => b.usd.saved_by_cache)],
      ["Credit-equivalent saved vs Astra (same-token estimate)", f(eqCredits, (b) => b.credits.saved_vs_astra)],
      ["API-equivalent saved vs Astra (same-token estimate)", f(eqUsd, (b) => b.usd.saved_vs_astra)]);
  } else {
    rows.push(["Actual credit-equivalent", f(eqCredits, (b) => b.credits.actual)],
      ["Without-cache equivalent", f(eqCredits, (b) => b.credits.no_cache)],
      ["Saved by cache", f(eqCredits, (b) => b.credits.saved_by_cache)],
      ["Cache write cost (API-equivalent)", f(eqUsd, (b) => b.usd.cache_write_cost)],
      ["Saved %", pct(t.saved_percent)],
      ["Astra Standard same-token equivalent (estimate)", f(eqCredits, (b) => b.credits.astra_same_token)],
      ["Saved vs Astra (same-token estimate)", f(eqCredits, (b) => b.credits.saved_vs_astra)]);
  }
  return rows;
}
function efficiencyHtml(a, mode) {
  const dl = efficiencyRows(a, mode).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  const fast = mode === "period" && a.fast_tasks
    ? `<p class="small">Fast tasks: ${a.fast_tasks}<br>Included allowance multiplier: ${a.allowance_multiplier_fast}x vs Standard <span class="muted">(allowance only; Fast pricing above is Standard x 2)</span></p>` : "";
  return `<dl class="usage">${dl}</dl>${fast}<p class="small muted">${a.notes.map(esc).join(" ")}</p>`;
}
const repoName = (p) => p.split("/").filter(Boolean).pop() || p;
const kfmt = (n) => (n == null ? "-" : n >= 1000 ? Math.round(n / 1000) + "k" : String(n));
const EFFORT_LABELS = { default: "Auto", low: "Low", medium: "Medium", high: "High", xhigh: "XHigh", max: "Max", ultra: "Ultra" };
const effortLabel = (e) => EFFORT_LABELS[e] || (e ? e[0].toUpperCase() + e.slice(1) : "-");
const STATUS_TEXT = { "waiting-for-quota": "Waiting for Codex quota", waiting_dependencies: "Waiting for dependencies", retry_wait: "Retrying", blocked: "Blocked" };
const statusText = (s) => STATUS_TEXT[s] || s;
// "Retry 1/3 in 18s": counts down in the browser from next_retry_at (the server only sends the time).
function retryIn(t) {
  const s = Math.max(0, Math.ceil((new Date(t.next_retry_at) - Date.now()) / 1000));
  return s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}
function taskStatusText(t) {
  if (t.status === "completed" && t.task_outcome) return t.task_outcome.replaceAll("_", " ").toUpperCase();
  if (t.status === "waiting_dependencies") {
    const issues = (t.dependencies || []).filter((d) => d.status === "completed" && d.task_outcome !== "success");
    if (issues.length) return "WAITING — " + issues.map((d) => `${d.name} ${d.task_outcome.replaceAll("_", " ")}`).join("; ");
  }
  if (t.status === "waiting_dependencies") return t.deps_total ? `Waiting (${t.deps_done}/${t.deps_total} complete)` : "Waiting for dependencies";
  if (t.status === "retry_wait") return `Retry ${t.retry_count}/${t.max_retries} in ${retryIn(t)}`;
  return statusText(t.status);
}
function statusCell(t) {
  const live = t.status === "retry_wait" ? ` data-retry-at="${esc(t.next_retry_at)}" data-retry="${t.retry_count}/${t.max_retries}"` : "";
  let html = `<span class="status ${esc(t.status === "completed" ? t.task_outcome || "needs_review" : t.status)}"${live}>${esc(taskStatusText(t))}</span>`;
  if (t.status === "blocked" && t.status_detail) html += `<div class="sub">${esc(t.status_detail)}</div>`;
  if (t.status === "waiting_dependencies" && t.status_detail) html += `<div class="sub">${esc(t.status_detail)}</div>`;
  if (t.status === "completed" && t.task_outcome !== "success") html += `<div class="sub">${esc(t.outcome_reason)}</div>`;
  if (t.status === "retry_wait" && t.last_failure_message) html += `<div class="sub" title="${esc(t.last_failure_message)}">${esc(t.last_failure_message.slice(0, 80))}</div>`;
  return html;
}
function tickRetryCountdowns() {
  document.querySelectorAll("[data-retry-at]").forEach((el) => {
    el.textContent = `Retry ${el.dataset.retry} in ${retryIn({ next_retry_at: el.dataset.retryAt })}`;
  });
}
setInterval(tickRetryCountdowns, 1000);
const DEP_MARK = { completed: ["✓", "ok"], failed: ["✗", "bad"], stopped: ["✗", "bad"], blocked: ["✗", "bad"] };
function resetText(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })
    : d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
}
function bar(percent, cls) {
  const p = percent == null ? 0 : Math.max(0, Math.min(100, percent));
  const level = cls || (p >= 95 ? "hot" : p >= 80 ? "warm" : "ok");
  return `<div class="bar ${level}"><div class="fill" style="width:${p}%"></div></div>`;
}

// Folded sections (<details data-fold>) start closed and remember what the user opened.
function rememberFolds() {
  document.querySelectorAll("details[data-fold]").forEach((d) => {
    const key = "fold:" + d.dataset.fold;
    try { d.open = localStorage.getItem(key) === "1"; } catch (_) {}
    d.addEventListener("toggle", () => { try { localStorage.setItem(key, d.open ? "1" : "0"); } catch (_) {} });
  });
}

function initCliUpdates() {
  const notice = $("#cli-notice"), check = $("#cli-check");
  if (!notice) return;
  const enabled = $("#cli-enabled"), interval = $("#cli-interval");
  const messages = {
    unchecked: "未チェック", available: "更新あり", current: "更新なし",
    missing: "CLI 未導入またはパスが見つかりません", cli_error: "CLI を実行できません",
    relative_path: "タスクごとに実行パスが異なるため確認できません。CODEX_BIN に絶対パスを指定してください。",
    network_error: "配布元との通信に失敗しました", parse_error: "バージョンを解析できません",
    check_error: "チェックに失敗しました",
  };
  let timer, sequence = 0, last;

  function render(data) {
    notice.hidden = data.status !== "available";
    notice.textContent = notice.hidden ? "" : `Codex CLI ${data.latest} に更新できます`;
    if (!check) return;
    enabled.checked = data.enabled;
    interval.value = String(data.interval_hours);
    check.disabled = data.checking || (data.status === "relative_path" && data.path?.includes("/"));
    const status = $("#cli-status");
    status.dataset.status = data.status;
    status.textContent = data.checking ? "確認中…" : messages[data.status];
    $("#cli-current").textContent = data.current || "—";
    $("#cli-latest").textContent = data.latest || "—";
    $("#cli-source").textContent = data.source ? `(${data.source})` : "";
    $("#cli-path").textContent = data.path || "";
    $("#cli-time").textContent = data.checked_at ? dt(data.checked_at * 1000) : "—";
    $("#cli-notes").href = "https://github.com/openai/codex/releases" +
      (data.latest ? "/tag/rust-v" + encodeURIComponent(data.latest) : "");
  }

  // Poll only the GUI's cached snapshot. A previous GET must never overwrite a user action.
  async function refresh(method = "GET", suffix = "", body) {
    const id = ++sequence;
    clearTimeout(timer);
    if (check && method !== "GET") {
      check.disabled = enabled.disabled = interval.disabled = true;
      if (method === "POST") $("#cli-status").textContent = "確認中…";
    }
    try {
      const data = await api(method, "/api/cli-updates" + suffix, body);
      if (id !== sequence) return;
      last = data;
      render(data);
      if (check) $("#cli-error").textContent = "";
    } catch (_) {
      if (id !== sequence || !check) return;
      if (last) render(last);
      else $("#cli-status").textContent = "状態不明";
      $("#cli-error").textContent = method === "PUT" ? "設定を保存できませんでした。" : "チェック結果を取得できませんでした。";
    } finally {
      if (id === sequence) {
        if (check) enabled.disabled = interval.disabled = !last;
        timer = setTimeout(() => refresh(), last?.checking ? 1000 : 30000);
      }
    }
  }
  if (check) {
    check.onclick = () => refresh("POST", "/check");
    enabled.onchange = interval.onchange = () => refresh("PUT", "/settings", {
      enabled: enabled.checked, interval_hours: Number(interval.value),
    });
  }
  refresh();
}

// ---------------- dashboard ----------------

function initDashboard() {
  const dialog = $("#new-task-dialog");
  const form = $("#new-task-form");
  const images = window.ImageAttachments?.create(form.elements.prompt, $("#new-task-attachments"), "new-task");
  const f = form.elements; // f.name etc. would collide with form's built-in properties
  const formError = $("#form-error");
  const formOk = $("#form-ok");
  const filterEl = $("#repo-filter");
  let pageTasks = [], taskCounts = {}, repositories = [], taskPage = 1, totalPages = 1, taskTotal = 0;
  let requestVersion = 0, activeRequest = null, pollTimer = null, searchTimer = null;
  let lastTableHtml = "", pageClosed = false;
  let options = { models: [], default_model: "", default_effort: "", preferred_model: "", repos: [] };

  const store = {
    get(k) { try { return localStorage.getItem(k) || ""; } catch (_) { return ""; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) {} },
  };
  filterEl.dataset.want = store.get("repoFilter");
  const pageSizeEl = $("#task-page-size"), searchEl = $("#task-search"), statusEl = $("#task-status"), sortEl = $("#task-sort");
  pageSizeEl.value = ["10", "30", "50"].includes(store.get("taskPageSize")) ? store.get("taskPageSize") : "10";

  // ----- task table -----

  function renderTasks() {
    const repos = repositories;
    const want = filterEl.dataset.want;
    const repoHtml = `<option value="">All repositories</option>` +
      (want && !repos.includes(want) ? `<option value="${esc(want)}" selected>${esc(repoName(want))} — ${esc(want)}</option>` : "") +
      repos.map((r) => `<option value="${esc(r)}" ${r === want ? "selected" : ""}>${esc(repoName(r))} — ${esc(r)}</option>`).join("");
    if (filterEl.innerHTML !== repoHtml) filterEl.innerHTML = repoHtml;
    const tasks = pageTasks;
    window.MobileUI?.renderTasks(tasks);

    const tableHtml = tasks.length
      ? tasks.map((t) => `
        <tr data-id="${esc(t.id)}">
          <td class="wrap task-name"><a href="/tasks/${esc(t.id)}">${esc(t.name)}</a>${scheduledBadge(t)}</td>
          <td data-label="Repo" title="${esc(t.repository)}"><div class="task-value">${esc(repoName(t.repository))}</div></td>
          <td data-label="Model" title="${esc(t.effective_model || "")}"><div class="task-value">${esc(modelName(t.effective_model || t.model))}<small>${t.provider === "claude" ? "Claude Code" : "Codex"}</small></div></td>
          <td data-label="Effort"><div class="task-value">${esc(effortLabel(t.reasoning_effort))}${t.service_tier !== "default" ? ` <span class="warn" title="Fast mode consumes included usage more quickly.">fast</span>` : ""}</div></td>
          <td data-label="Cache" title="cache hit rate of the latest turn (cached / input)"><div class="task-value">${esc(pct(t.cache_hit_rate))}</div></td>
          <td data-label="Ctx" title="current context / model window"><div class="task-value">${ctxCell(t.context)}${ctxBadges(t)}</div></td>
          <td data-label="Status"><div class="task-value">${statusCell(t)}</div></td>
          <td data-label="Git"><div class="task-value">${esc(t.git_summary)}</div></td>
          <td data-label="Branch"><div class="task-value">${esc(t.branch)}${t.branch_deleted ? " (deleted)" : ""}</div></td>
          <td data-label="Created"><div class="task-value">${esc(dt(t.created_at))}</div></td>
        </tr>`).join("")
      : `<tr><td colspan="10" class="muted">No matching tasks. Adjust filters or click "+ New Task".</td></tr>`;
    if (lastTableHtml !== tableHtml) { $("#tasks-body").innerHTML = tableHtml; lastTableHtml = tableHtml; }
    const n = (k) => taskCounts[k] || 0;
    const active = n("queued") + n("starting") + n("running");
    $("#running-count").textContent = active;
    const nInt = n("interrupted");
    $("#resume-all-btn").hidden = !nInt;
    $("#resume-all-btn").textContent = `Resume interrupted (${nInt})`;
    $("#summary").innerHTML =
      `Running: <b>${active}</b> &nbsp; Completed: <b>${n("completed")}</b> &nbsp; Failed: <b>${n("failed")}</b>` +
      ` &nbsp; Waiting for quota: <b>${n("waiting-for-quota")}</b>` +
      ` &nbsp; Waiting: <b>${n("waiting_dependencies") + n("retry_wait")}</b> &nbsp; Blocked: <b>${n("blocked")}</b>` +
      ` &nbsp; Stopped: <b>${n("stopped") + n("interrupted")}</b> &nbsp; Total: <b>${taskTotal}</b>`;
    $("#task-page-info").textContent = `Page ${taskPage} / ${totalPages} · ${taskTotal} tasks`;
    $("#task-prev").disabled = taskPage <= 1;
    $("#task-next").disabled = taskPage >= totalPages;
  }

  // "Scheduled: 3 · Ready: 1" under the name: only a hint, the details are in Task Detail.
  function scheduledBadge(t) {
    if (!t.scheduled_pending) return "";
    return `<div class="sched-badge" title="Scheduled instructions for this task's thread (see Task Detail)">Scheduled: ${t.scheduled_pending}` +
      `${t.scheduled_ready ? ` · Ready: ${t.scheduled_ready}` : ""}</div>`;
  }

  // "GPT-6.1-Sol" for gpt-6.1-sol when the catalog knows it; otherwise the id; "default" when nothing is pinned.
  function modelName(slug) {
    if (!slug) return "default";
    const m = options.models.find((x) => x.slug === slug);
    return m ? m.name.replace(/^GPT-/i, "").replace(/-/g, " ") : slug;
  }
  // Long-context zone (from the latest request's context size) and the number of compactions of the thread.
  function ctxBadges(t) {
    const z = { long: ["LONG", "error", "GPT-6.1 Sol long-context pricing zone"], strong: ["!!", "error", "close to the long-context pricing threshold"],
                warning: ["!", "warn", "approaching the long-context pricing threshold"] }[t.ctx_zone];
    return (z ? ` <span class="${z[1]}" title="${z[2]}">${z[0]}</span>` : "") +
           (t.compactions ? ` <span class="muted" title="compactions of this thread">C${t.compactions}</span>` : "");
  }
  function ctxCell(c) {
    if (!c || c.tokens == null) return "-";
    const text = kfmt(c.tokens);
    return c.warn ? `<span class="warn" title="Context usage ${Math.round(c.percent)}%: this thread is large">${text} ⚠</span>` : text;
  }

  // ----- Codex sign-in (the same as `codex login`; the browser talks to OpenAI, the GUI never sees a password) -----

  const webUrl = (u) => (/^https?:\/\//.test(u || "") ? u : "");
  let accountTimer = null;
  async function refreshAccount() {
    clearTimeout(accountTimer);
    let signedIn = false;
    try {
      const a = await api("GET", "/api/codex/account");
      signedIn = a.signed_in && a.login.status !== "pending";
      renderAccount(a);
    } catch (e) {
      $("#codex-login").hidden = false;
      $("#codex-login-body").innerHTML = `<p class="muted">cannot read the Codex account: ${esc(e.message)}</p>`;
    }
    accountTimer = setTimeout(refreshAccount, signedIn ? 30000 : 3000);
  }
  function renderAccount(a) {
    const l = a.login || {}, box = $("#codex-login"), body = $("#codex-login-body");
    $("#codex-account").textContent = a.signed_in
      ? `Codex: signed in${a.email ? " as " + a.email : ""}${a.plan ? " (" + a.plan + ")" : ""}` : "";
    box.hidden = a.signed_in && l.status !== "pending";
    if (box.hidden) return;
    const url = webUrl(l.url), open = url ? `<a class="button" href="${esc(url)}" target="_blank" rel="noopener">Open sign-in page</a>` : "";
    if (l.status === "pending" && l.method === "device") {
      body.innerHTML = `<p>Open the page below, sign in, and enter this code:</p>
        <p class="login-code">${esc(l.user_code || "")}</p>
        <p>${open} <button data-login="cancel">Cancel</button></p>`;
    } else if (l.status === "pending") {
      body.innerHTML = `<p>Finish signing in in the browser tab that opened. When it is done this page updates by itself.</p>
        <p>${open} <button data-login="cancel">Cancel</button></p>
        <p class="muted small">The browser must be able to reach this machine's localhost (it returns there). From another computer, use a device code.</p>`;
    } else {
      const why = a.account_type === "apiKey" ? "Codex is using an API key, not a ChatGPT account." : "Codex is not signed in.";
      body.innerHTML = `<p>${why} ${l.status === "failed" ? `<span class="warn">Sign-in failed: ${esc(l.error || "")}</span>` : ""}</p>
        <p><button class="primary" data-login="browser">Sign in with ChatGPT (open browser)</button>
        <button data-login="device">Use a device code</button></p>`;
    }
  }
  $("#codex-login-body").addEventListener("click", async (ev) => {
    const method = ev.target.dataset && ev.target.dataset.login;
    if (!method) return;
    try {
      if (method === "cancel") {
        await api("POST", "/api/codex/login/cancel");
      } else {
        const l = await api("POST", "/api/codex/login", { method });
        const url = webUrl(l.url);
        if (url) window.open(url, "_blank", "noopener");  // may be blocked: the "Open sign-in page" link stays
      }
    } catch (e) {
      alert(e.message);
    }
    refreshAccount();
  });

  // Display provider-reported windows only. Unknown values have no inferred quota.
  async function refreshLimits() {
    try {
      const {codex, claude} = await api("GET", "/api/providers/limits");
      $("#usage-plan").textContent = codex.plan_type ? `(${codex.plan_type})` : "";
      renderLimits($("#limits"), $("#limits-note"), codex);
      renderLimits($("#claude-limits"), $("#claude-limits-note"), claude);
    } catch (e) {
      for (const id of ["limits", "claude-limits"]) {
        $("#"+id).textContent = "Unknown";
        $("#"+id+"-note").textContent = e.message;
      }
    }
  }
  function renderLimits(box, note, data) {
    box.className = "";
    box.innerHTML = data.windows.map(w => {
      const left = w.remaining_percent;
      const pct = left == null ? "Unknown" : (Math.floor(left * 10) / 10) + "% left";
      const reset = w.resets_at && !w.stale && !data.error ? "Reset: " + resetText(w.resets_at) : "";
      return `<div class="limit-row"><span class="limit-label">${esc(w.label)}</span>${bar(left, w.color)}
        <span class="limit-pct">${pct}</span><span class="muted limit-reset">${esc(reset)}</span></div>`;
    }).join("");
    note.textContent = [data.error, data.ordinary_usage_allowed === false ? "Ordinary usage unavailable" : "",
      data.reached_type, data.available_resets != null ? "Available resets: " + data.available_resets : "",
      data.fetched_at ? "Last reported: " + dt(data.fetched_at) : "No usage reported",
      data.stale && data.fetched_at ? "Expired" : ""].filter(Boolean).join(" · ");
  }

  // ----- repository bar: git state and AGENTS.md -----

  const repoInfoCache = {};
  async function repoInfo(repo) {
    try {
      repoInfoCache[repo] = await api("GET", `/api/repo-info?repository=${encodeURIComponent(repo)}`);
    } catch (_) {
      repoInfoCache[repo] = null;
    }
    return repoInfoCache[repo];
  }
  async function renderRepoBar() {
    const repo = filterEl.dataset.want;
    $("#repo-bar").hidden = !repo;
    if (!repo) return;
    $("#repo-path").textContent = repo;
    $("#repo-agents-btn").href = `/agents?repository=${encodeURIComponent(repo)}`;
    const info = await repoInfo(repo);
    if (filterEl.dataset.want !== repo) return;
    $("#repo-git").textContent = info ? info.git.label : "unknown";
    const a = info && info.agents_md;
    $("#repo-agents").textContent = !a ? "unknown" : (a.found ? "found" : "not found") + (a.nested.length ? ` (+${a.nested.length} nested)` : "");
  }
  $("#resume-all-btn").addEventListener("click", async () => {
    const count = taskCounts.interrupted || 0;
    if (!count || !confirm(`Resume ${count} interrupted task(s) matching the current filters in their existing Codex threads?\n\nTasks without a recorded session need Start New Session and are skipped.`)) return;
    try {
      const r = await api("POST", "/api/tasks/resume-interrupted", { repository: filterEl.dataset.want, q: searchEl.value });
      if (r.skipped.length) alert(`Resumed ${r.resumed.length}. Skipped ${r.skipped.length}:\n` + r.skipped.map((x) => `${x.id}: ${x.reason}`).join("\n"));
    } catch (e) { alert(e.message); }
    refresh();
  });
  $("#repo-new-btn").addEventListener("click", () => $("#new-task-btn").click());

  function pageQuery() {
    return new URLSearchParams({page: taskPage, page_size: pageSizeEl.value,
      repository: filterEl.dataset.want, status: statusEl.value, q: searchEl.value, sort: sortEl.value}).toString();
  }
  async function refresh() {
    clearTimeout(pollTimer);
    const version = ++requestVersion, query = pageQuery();
    activeRequest?.abort();
    const controller = new AbortController();
    activeRequest = controller;
    try {
      const response = await fetch("/api/tasks/page?" + query, {signal: controller.signal});
      const data = await response.json();
      if (!response.ok) throw new Error(errText(data));
      if (version !== requestVersion || query !== pageQuery()) return;
      pageTasks = data.tasks; taskCounts = data.counts; repositories = data.repositories;
      taskPage = data.page; totalPages = data.total_pages; taskTotal = data.total;
      $("#task-list-error").textContent = "";
      renderTasks();
    } catch (e) {
      if (e.name !== "AbortError" && version === requestVersion) $("#task-list-error").textContent = "Cannot update tasks: " + e.message;
    } finally {
      if (version === requestVersion && !pageClosed) pollTimer = setTimeout(refresh, 2000);
    }
  }

  function resetPage() { taskPage = 1; refresh(); }
  pageSizeEl.addEventListener("change", () => { store.set("taskPageSize", pageSizeEl.value); resetPage(); });
  statusEl.addEventListener("change", resetPage);
  sortEl.addEventListener("change", resetPage);
  searchEl.addEventListener("input", () => {
    clearTimeout(searchTimer);
    taskPage = 1;
    activeRequest?.abort();
    searchTimer = setTimeout(refresh, 250);
  });
  $("#task-prev").addEventListener("click", () => { if (taskPage > 1) { taskPage--; refresh(); } });
  $("#task-next").addEventListener("click", () => { if (taskPage < totalPages) { taskPage++; refresh(); } });
  window.addEventListener("pagehide", () => { pageClosed = true; clearTimeout(pollTimer); clearTimeout(searchTimer); activeRequest?.abort(); });
  window.addEventListener("pageshow", (event) => { if (event.persisted) { pageClosed = false; refresh(); } });

  filterEl.addEventListener("change", () => {
    filterEl.dataset.want = filterEl.value;
    store.set("repoFilter", filterEl.value);
    resetPage();
    renderRepoBar();
  });
  $("#tasks-body").addEventListener("click", (ev) => {
    const tr = ev.target.closest("tr[data-id]");
    if (tr && !ev.target.closest("a")) location.href = "/tasks/" + tr.dataset.id;
  });

  // ----- model / effort / speed selects -----

  const modelSel = $("#model-select");
  const effortSel = $("#effort-select");
  const tierSel = $("#tier-select");
  const CUSTOM = "__custom__";
  const FALLBACK_EFFORTS = ["low", "medium", "high"];

  let codexOptions = null;
  function switchProvider() {
    const id = f.provider.value;
    const p = window.ProviderUI?.info(id);
    options = id === 'codex' ? {...codexOptions, default_model:p?.settings.default_model || codexOptions?.default_model || '', default_effort:p?.settings.default_effort === 'default' ? codexOptions?.default_effort || '' : p?.settings.default_effort || ''} : {...codexOptions, models: p?.models || [], preferred_model: '',
      default_model: p?.settings.default_model || '', default_effort: p?.settings.default_effort || 'default'};
    $('#claude-options').hidden = id !== 'claude';
    for (const name of ['service_tier', 'auto_approval', 'web_search', 'network_access', 'adaptive_reasoning', 'context_guard', 'model_verbosity', 'sandbox', 'writable_dirs', 'feature_flags']) {
      const input = f[name];
      const label = input?.closest('label');
      if (label) label.hidden = id === 'claude';
    }
    for (const selector of ['#ctx-group']) {
      if ($(selector)) $(selector).hidden = id === 'claude';
    }
    if (id === 'codex') f.auto_approval.checked = p?.settings.permission_mode !== 'never';
    if (id === 'claude') {
      $('#claude-permission').innerHTML = (p?.permission_modes || ['dontAsk']).map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
      f.claude_permission.value = p?.settings.permission_mode || 'dontAsk';
      f.claude_subagents.checked = p?.settings.default_subagents || false;
      $('#claude-provider-note').textContent = `${p?.available ? p.version : 'CLI unavailable'} · Billing: ${p?.billing || 'Unknown'} · Model: manual CLI alias/full ID. Confirm subscription and extra usage disabled in Settings.`;
    }
    buildModelSelect(modelSel.dataset.provider !== id);
    modelSel.dataset.provider = id;
  }
  f.provider.addEventListener('change', switchProvider);

  let report = null, reportVersion = 0, lastProfile = null;

  function recommendationHtml(key) {
    const rec = report.profiles[key] || report.fallback[key.split(" / ")[1] || ""];
    const name = options.models.find((m) => m.slug === rec.model)?.name || rec.model;
    const choice = name ? esc(name) + " · " + esc(effortLabel(rec.effort)) : "Recommendation deferred";
    const added = report.new_models.length ? " · New in Codex: " + esc(report.new_models.join(", ")) : "";
    const rows = (rec.stats || []).map((s) =>
      `<li><b>${esc(s.model)} · ${esc(effortLabel(s.effort))}</b> — Gate ${s.passed}/${s.samples} (${(100*s.gate_pass_rate).toFixed(1)}%)` +
      ` · ${num(s.retries)} retries · ${num(s.seconds)} s · ${s.measured}/${s.samples} measured<br>` +
      `Input ${num(s.input_tokens)} (cached ${num(s.cached_input_tokens)}) · Output ${num(s.output_tokens)} (reasoning ${num(s.reasoning_output_tokens)})` +
      ` · Total ${num(s.total_tokens)} · Successful tasks ${num(s.completion_tokens)} · Per gate pass ${num(s.tokens_per_pass)}</li>`
    ).join("");
    return `<strong>${name ? "Recommended" : "Model comparison"}</strong> &nbsp;<b>${choice}</b> · ${esc(key || "Codex catalog")}` +
      `<div class="small">${esc(rec.reason)}</div>` +
      `<div class="small muted">${rec.samples} samples · Last ${report.days} days · Confidence ${esc(rec.confidence)}${added}</div>` +
      (rows ? `<details class="small"><summary>Compare measurements · ${report.since.slice(0,10)} – ${report.until.slice(0,10)} UTC</summary>` +
        `<ul>${rows}</ul>Totals include retries. A dash means unavailable. Token counts are separate from plan limits.</details>` : "");
  }

  function showTaskRecommendation() {
    if (f.provider.value !== "codex") {
      $("#task-recommendation").hidden = true;
      return;
    }
    if (!report) return;
    const prompt = Array.from(f.prompt.value.trim().replace(/\s+/gu, " "));
    const beginning = prompt.slice(0, 512).join("").toLowerCase();
    const kind = Object.keys(report.kinds).find(k => report.kinds[k].some(w => beginning.includes(w))) || "other";
    const size = Object.keys(report.sizes).find(k => prompt.length <= report.sizes[k]) || "large";
    const key = prompt.length ? kind + " / " + size : report.dashboard;
    if (lastProfile === key) return;
    lastProfile = key;
    const box = $("#task-recommendation");
    box.innerHTML = recommendationHtml(key);
    box.hidden = false;
    markRecommendation(report.profiles[key] || report.fallback[prompt.length ? size : ""]);
  }

  function markRecommendation(rec) {
    // Only relabel existing options. A recommendation never selects a model or effort.
    for (const opt of modelSel.options) {
      if (opt.dataset.label) opt.textContent = opt.dataset.label + (rec?.model && opt.value === rec.model ? " — Recommended · " + effortLabel(rec.effort) : "");
    }
  }
  f.prompt.addEventListener("input", showTaskRecommendation);

  async function refreshRecommendations() {
    const version = ++reportVersion;
    try {
      const next = await api("GET", "/api/recommendations");
      if (version !== reportVersion) return;
      report = next;
      const box = $("#dashboard-recommendation");
      box.innerHTML = recommendationHtml(report.dashboard);
      box.hidden = false;
      lastProfile = null;
      showTaskRecommendation();
    } catch (_) {
      if (version !== reportVersion) return;
      report = null;
      markRecommendation(null);
      $("#dashboard-recommendation").hidden = $("#task-recommendation").hidden = true;
    }
  }

  function buildModelSelect(reset) {
    const previous = !reset && modelSel.options.length ? modelSel.value : options.preferred_model || "";
    const def = options.default_model ? ` (${options.default_model})` : "";
    modelSel.innerHTML = `<option value="">Use provider default${esc(def)}</option>`;
    for (const m of options.models) {
      const opt = new Option(m.name + " — " + m.slug, m.slug);
      opt.dataset.label = opt.textContent;
      modelSel.add(opt);
    }
    modelSel.add(new Option("Other…", CUSTOM));
    modelSel.value = previous;
    if (modelSel.selectedIndex < 0) {
      modelSel.value = CUSTOM;
      f.model_custom.value = previous;
    }
    buildEffortSelect(reset || !effortSel.options.length);
    lastProfile = null;
    showTaskRecommendation();
  }

  function currentModelInfo() {
    const slug = modelSel.value || options.default_model;
    return options.models.find((m) => m.slug === slug);
  }

  function buildEffortSelect(reset) {
    // Inherit configured provider defaults; retain Codex's existing Low fallback otherwise.
    const info = currentModelInfo();
    const efforts = f.provider.value === "claude" ? window.ProviderUI?.info("claude")?.efforts || [] : info && info.efforts.length ? info.efforts : FALLBACK_EFFORTS;
    const prev = reset ? (!modelSel.value && options.default_effort ? "default" : "") : effortSel.value;
    const configured = window.ProviderUI?.info(f.provider.value)?.settings.default_effort;
    const providerDefault = configured && configured !== "default" ? configured : "";
    const cliDefault = options.default_effort && options.default_effort !== "default" ? options.default_effort : "";
    const dflt = providerDefault || cliDefault || info?.default_effort || "";
    effortSel.innerHTML = `<option value="default">Auto${dflt ? " (Provider default: " + esc(effortLabel(dflt)) + ")" : ""}</option>` +
      efforts.map((e) => `<option value="${esc(e)}">${esc(effortLabel(e))}</option>`).join("");
    const inherit = f.provider.value === "claude" || (configured && configured !== "default");
    const fallback = inherit ? "default" : efforts.includes("low") ? "low" : "default";
    const wanted = [...effortSel.options].some((o) => o.value === prev) ? prev : fallback;
    effortSel.value = wanted;
    $("#model-custom").hidden = modelSel.value !== CUSTOM;
    buildTierSelect();
    showNotes();
  }

  function buildTierSelect() {
    // Standard is the default and always possible; Fast (or whatever else the model offers) only if listed.
    const info = currentModelInfo();
    const tiers = info ? info.service_tiers : [];
    const prev = tierSel.value;
    tierSel.innerHTML = `<option value="default">Standard</option>` +
      tiers.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
    tierSel.value = [...tierSel.options].some((o) => o.value === prev) ? prev : "default";
  }

  function showNotes() {
    $("#ultra-note").hidden = effortSel.value !== "ultra";
    $("#fast-note").hidden = tierSel.value === "default";
  }
  modelSel.addEventListener("change", () => buildEffortSelect(false));
  effortSel.addEventListener("change", showNotes);
  tierSel.addEventListener("change", showNotes);

  function selectedModel() {
    return modelSel.value === CUSTOM ? f.model_custom.value.trim() : modelSel.value;
  }

  // ----- base ref (branches / worktrees / remotes / tags of the chosen repository) -----

  const baseSel = $("#base-select");
  let refsFor = "";

  function baseValue() {
    return baseSel.value === CUSTOM ? f.base_custom.value.trim() : baseSel.value;
  }

  async function loadRefs() {
    const repo = f.repository.value.trim();
    if (!repo || repo === refsFor) return;
    refsFor = repo;
    const prev = baseValue();
    let r = null;
    try { r = await api("GET", `/api/refs?repository=${encodeURIComponent(repo)}`); } catch (_) {}
    if (repo !== f.repository.value.trim()) return; // the field changed while we were waiting
    showRepoAgents();
    const opt = (v, label) => `<option value="${esc(v)}">${esc(label)}</option>`;
    const group = (title, items) => items.length ? `<optgroup label="${esc(title)}">${items.join("")}</optgroup>` : "";
    if (!r) {
      baseSel.innerHTML = opt("main", "main") + opt(CUSTOM, "Custom…");
      refsFor = ""; // not a usable repository (yet): try again next time
    } else {
      baseSel.innerHTML =
        group("Branches", r.branches.map((b) => opt(b.name, b.name + (b.name === r.current ? "  (checked out)" : "") + (b.subject ? "  — " + b.subject.slice(0, 50) : "")))) +
        group("Worktrees (committed state only)", r.worktrees.map((w) => opt(w.ref, `${w.ref}  — ${w.path.split("/").slice(-2).join("/")}`))) +
        group("Remote branches", r.remotes.map((b) => opt(b.name, b.name))) +
        group("Tags", r.tags.map((b) => opt(b.name, b.name))) +
        opt(CUSTOM, "Custom…");
    }
    const values = [...baseSel.options].map((o) => o.value);
    baseSel.value = values.includes(prev) && prev ? prev : r && values.includes(r.default) ? r.default : values[0];
    $("#base-custom").hidden = baseSel.value !== CUSTOM;
  }
  baseSel.addEventListener("change", () => { $("#base-custom").hidden = baseSel.value !== CUSTOM; });

  async function showRepoAgents() {
    const repo = f.repository.value.trim();
    const line = $("#repo-agents-line");
    if (!repo) { line.hidden = true; return; }
    const info = await repoInfo(repo);
    if (repo !== f.repository.value.trim()) return;
    line.hidden = !info;
    if (info) {
      const a = info.agents_md;
      line.innerHTML = `Git: ${esc(info.git.label)} &nbsp; AGENTS.md: <b>${a.found ? "Found" : "Not found"}</b>` +
        (a.nested.length ? ` (+${a.nested.length} nested)` : "") +
        ` &nbsp; <a href="/agents?repository=${encodeURIComponent(repo)}" target="_blank">${a.found ? "edit" : "create"}</a>`;
    }
  }

  // ----- recent repositories -----

  function renderRecent() {
    $("#recent-repos").innerHTML = options.repos.slice(0, 6)
      .map((r) => `<button type="button" class="chip" data-path="${esc(r)}" title="${esc(r)}">${esc(repoName(r))}</button>`).join("");
  }
  $("#recent-repos").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-path]");
    if (b) { f.repository.value = b.dataset.path; loadRefs(); f.prompt.focus(); }
  });

  // ----- folder picker -----

  const picker = $("#picker");
  let pickerPath = "";
  let pickerIsGit = false;

  async function browse(path) {
    const info = $("#picker-info");
    try {
      const d = await api("GET", `/api/fs?path=${encodeURIComponent(path)}&hidden=${$("#picker-hidden").checked}`);
      pickerPath = d.path;
      pickerIsGit = d.is_git;
      $("#picker-path").value = d.path;
      const rows = [];
      if (d.parent) rows.push(`<li data-path="${esc(d.parent)}"><span class="name">..</span></li>`);
      for (const e of d.entries) {
        rows.push(`<li data-path="${esc(e.path)}" class="${e.is_git ? "git" : ""}"><span class="name">${esc(e.name)}/</span>` +
          (e.is_git ? `<span class="badge">git</span><button type="button" class="pick" data-pick="${esc(e.path)}">Select</button>` : "") + `</li>`);
      }
      $("#picker-list").innerHTML = rows.join("") || `<li class="muted">(no sub-folders)</li>`;
      info.textContent = d.is_git ? "This folder is a Git repository." : "Open a folder marked “git”, or navigate into one.";
      info.className = d.is_git ? "ok" : "muted";
      $("#picker-select").disabled = !d.is_git;
    } catch (e) {
      info.textContent = e.message;
      info.className = "error";
    }
  }
  function showPicker(on) {
    picker.hidden = !on;
    $("#form-body").hidden = on;
  }
  $("#browse-btn").addEventListener("click", () => {
    showPicker(true);
    browse(f.repository.value.trim() || options.repos[0] || "");
  });
  $("#picker-list").addEventListener("click", (ev) => {
    const pick = ev.target.closest("button[data-pick]");
    if (pick) { f.repository.value = pick.dataset.pick; showPicker(false); loadRefs(); return; }
    const li = ev.target.closest("li[data-path]");
    if (li) browse(li.dataset.path);
  });
  $("#picker-go").addEventListener("click", () => browse($("#picker-path").value));
  $("#picker-path").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); browse(ev.target.value); } });
  $("#picker-hidden").addEventListener("change", () => browse(pickerPath));
  $("#picker-back").addEventListener("click", () => showPicker(false));
  $("#picker-select").addEventListener("click", () => {
    if (pickerIsGit) { f.repository.value = pickerPath; showPicker(false); loadRefs(); }
  });

  // ----- one-line summaries of the folded groups of the form -----

  function updateGroupSummaries() {
    const text = (sel) => { const el = $(sel); return el && el.selectedOptions && el.selectedOptions[0] ? el.selectedOptions[0].textContent : ""; };
    $("#recovery-summary").textContent = f.auto_retry.checked ? `· on, max ${f.max_retries.value} retries` : "· off";
    const sub = $("#ctx-subagents");
    $("#ctx-group-summary").textContent = ["Tool profile " + text("#ctx-tool-profile"), "output " + text("#ctx-tool-output"),
      "subagents " + (sub && sub.checked ? "on" : "off")].join(" · ").replace(/^/, "· ");
  }
  form.addEventListener("input", updateGroupSummaries);
  form.addEventListener("change", updateGroupSummaries);

  // ----- new task dialog -----

  $("#new-task-btn").addEventListener("click", async () => {
    formError.hidden = formOk.hidden = true;
    showPicker(false);
    try {
      options = await api("GET", "/api/options");
    } catch (_) {}
    codexOptions = {...options};
    if (!f.prompt.value.trim()) f.provider.value = options.default_provider || "codex";
    await window.ProviderUI?.load();
    switchProvider();
    refreshRecommendations();
    renderRecent();
    renderDepChoices();
    f.auto_retry.checked = options.default_auto_retry !== false;
    f.max_retries.value = options.default_max_retries ?? 3;
    if (window.CtxUI) CtxUI.initNewTask(options);
    if ($('#ctx-subagents') && f.provider.value === 'codex') $('#ctx-subagents').checked = window.ProviderUI?.info('codex')?.settings.default_subagents || false;
    updateGroupSummaries();
    if (options.error) { formError.textContent = options.error + " (use Custom… to type a model id)"; formError.hidden = false; }
    if (!f.repository.value) f.repository.value = filterEl.dataset.want || options.repos[0] || "";
    refsFor = "";
    loadRefs();
    dialog.showModal();
    (f.repository.value ? f.prompt : f.repository).focus();
  });
  if (new URLSearchParams(location.search).get("attach_artifacts")) {
    try {
      const incoming = JSON.parse(sessionStorage.getItem("codex-gui-artifact-draft") || "null");
      if (incoming) { images?.add(incoming.inputs || []); if (incoming.repository) f.repository.value = incoming.repository; sessionStorage.removeItem("codex-gui-artifact-draft"); }
    } catch (_) {}
    $("#new-task-btn").click();
  }
  // ----- run after other tasks -----

  async function renderDepChoices() {
    if (f.run_mode.value !== "after") return;
    const host = $("#deps-list");
    host.textContent = "Loading dependencies…";
    try {
      const tasks = (await api("GET", "/api/tasks")).tasks;
      host.innerHTML = tasks.map((t) =>
      `<label class="check"><input type="checkbox" name="dep" value="${esc(t.id)}"> ${esc(t.name)} ` +
      `<span class="muted">${esc(repoName(t.repository))} · ${esc(taskStatusText(t))}</span></label>`).join("") ||
      `<span class="muted">No tasks yet.</span>`;
    } catch (e) { host.textContent = "Cannot load dependencies: " + e.message; }
  }
  form.querySelectorAll('input[name="run_mode"]').forEach((r) => r.addEventListener("change", () => {
    $("#deps-box").hidden = f.run_mode.value !== "after";
    if (f.run_mode.value === "after") renderDepChoices();
  }));

  f.repository.addEventListener("change", loadRefs);
  f.repository.addEventListener("input", () => { clearTimeout(loadRefs.t); loadRefs.t = setTimeout(loadRefs, 400); });
  $("#cancel-btn").addEventListener("click", () => dialog.close());

  async function submitTask(keepOpen) {
    if (!form.reportValidity()) return;
    images?.setBusy(true);
    const buttons = [$("#run-btn"), $("#run-more-btn")];
    buttons.forEach((b) => (b.disabled = true));
    $("#run-btn").textContent = "Creating worktree…";
    formError.hidden = formOk.hidden = true;
    try {
      const after = f.run_mode.value === "after";
      const dependsOn = after ? [...form.querySelectorAll('input[name="dep"]:checked')].map((c) => c.value) : [];
      if (after && !dependsOn.length) throw new Error("Select at least one task to wait for, or choose Immediately.");
      const task = await api("POST", "/api/tasks", {
        depends_on: dependsOn,
        auto_retry: f.auto_retry.checked,
        max_retries: Number(f.max_retries.value),
        completion_contract: {
          required_paths: f.required_paths.value.split("\n").map((s) => s.trim()).filter(Boolean),
          required_changed_paths: f.required_changed_paths.value.split("\n").map((s) => s.trim()).filter(Boolean),
          require_any_change: f.require_any_change.checked,
          require_commit: f.require_commit.checked,
          manual_approval: f.manual_approval.checked,
          validation_commands: f.validation_commands.value.split("\n").map((s) => s.trim()).filter(Boolean),
        },
        repository: f.repository.value,
        base_ref: baseValue(),
        name: f.name.value,
        prompt: f.prompt.value,
        ...(images?.hasImages() ? { attachment_ids: await images.ids(), artifact_refs: images.refs() } : {}),
        provider: f.provider.value,
        ...(f.provider.value === 'claude' ? {provider_options: {permission_mode:f.claude_permission.value,
          trusted_repository:f.claude_trusted.checked, timeout_seconds:Number(f.claude_timeout.value)}} : {}),
        model: selectedModel(),
        reasoning_effort: f.provider.value === 'claude' && f.claude_effort_custom.value.trim() ? f.claude_effort_custom.value.trim() : effortSel.value,
        auto_approval: f.auto_approval.checked,
        service_tier: tierSel.value,
        model_verbosity: f.model_verbosity.value,
        web_search: f.web_search.value,
        network_access: f.network_access.checked,
        sandbox: f.sandbox.value,
        adaptive_reasoning: f.adaptive_reasoning.checked,
        context_guard: f.context_guard.checked,
        writable_dirs: f.writable_dirs.value,
        feature_flags: f.feature_flags.value,
        ...(window.CtxUI ? CtxUI.formValues() : {}),
        ...(f.provider.value === 'claude' ? {allow_subagents:f.claude_subagents.checked, service_tier:'default', adaptive_reasoning:false, context_guard:false,
          tool_profile:'full', tool_output:'default', tool_output_limit:null, skills:'default', skills_budget:null, feature_flags:'', writable_dirs:''} : {}),
      });
      f.prompt.value = "";
      showTaskRecommendation();
      images?.clear();
      f.name.value = "";
      if (keepOpen) {
        formOk.textContent = task.status === "waiting_dependencies"
          ? `Queued “${task.name}”: it starts when ${dependsOn.length} task(s) have completed. Add the next one.`
          : `Started “${task.name}” on ${task.branch}. Add the next one.`;
        formOk.hidden = false;
        f.prompt.focus();
      } else {
        dialog.close();
      }
      refresh();
    } catch (e) {
      formError.textContent = e.message;
      formError.hidden = false;
    } finally {
      images?.setBusy(false);
      buttons.forEach((b) => (b.disabled = false));
      $("#run-btn").textContent = "Run";
    }
  }
  form.addEventListener("submit", (ev) => { ev.preventDefault(); submitTask(false); });
  $("#run-more-btn").addEventListener("click", () => submitTask(true));

  async function loadOptions() {
    try {
      options = await api("GET", "/api/options");
      $("#default-model").textContent = options.preferred_model ? modelName(options.preferred_model) : (options.default_model || "Codex default");
      $("#backend-note").textContent = options.backend === "app-server" ? "via codex app-server" : "legacy codex exec backend";
      $("#default-provider").value = options.default_provider || "codex";
      const validation = options.completion_validation;
      if (validation) {
        $("#completion-validation-capability").textContent = validation.bwrap_available ? "✓ bwrap: Available" : "⚠ bwrap: Missing";
        $("#completion-validation-note").textContent = validation.message || "";
      }
      $("#completion-auto-approve").checked = options.completion_approval?.auto_approve_verified_success !== false;
    } catch (_) {}
  }

  $("#default-provider").addEventListener("change", async ev => {
    const select = ev.target;
    select.disabled = true;
    try {
      const saved = await api("PUT", "/api/providers/settings", {default_provider: select.value});
      options.default_provider = saved.default_provider;
      $("#default-provider-note").textContent = "Saved";
    } catch (e) {
      select.value = options.default_provider || "codex";
      $("#default-provider-note").textContent = e.message;
    } finally { select.disabled = false; }
  });

  $("#completion-auto-approve").addEventListener("change", async () => {
    const toggle = $("#completion-auto-approve"), enabled = toggle.checked;
    toggle.disabled = true;
    try {
      const value = await api("PUT", "/api/completion/settings", {auto_approve_verified_success: enabled});
      toggle.checked = value.auto_approve_verified_success;
      $("#completion-approval-note").textContent = "Saved. Applies to future completion checks; custom contracts take priority.";
    } catch (e) {
      toggle.checked = !enabled;
      $("#completion-approval-note").textContent = e.message;
    } finally { toggle.disabled = false; }
  });

  loadOptions().then(() => { renderTasks(); refreshRecommendations(); });
  setInterval(() => {
    if (!dialog.open && !document.hidden) refreshRecommendations();
  }, 600000);
  refresh();
  refreshLimits();
  setInterval(refreshLimits, 15000);
  refreshAccount();
  const effBox = $("#efficiency-box");
  effBox.open = store.get("efficiencyOpen") !== "0";  // remembered across reloads
  effBox.addEventListener("toggle", () => store.set("efficiencyOpen", effBox.open ? "1" : "0"));
  let effPeriod = "lifetime";
  const effTabs = $("#efficiency-tabs");
  effTabs.innerHTML = EFFICIENCY_PERIODS.map(([id, label]) => `<button type="button" data-period="${id}">${label}</button>`).join("");
  effTabs.addEventListener("click", (e) => {
    const id = e.target.dataset && e.target.dataset.period;
    if (!id || id === effPeriod) return;
    effPeriod = id;
    refreshEfficiency();
  });
  async function refreshEfficiency() {
    const period = effPeriod;
    effTabs.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.period === period));
    $("#efficiency-title").textContent = EFFICIENCY_PERIODS.find((p) => p[0] === period)[2] + " EFFICIENCY";
    try {
      const a = await api("GET", "/api/efficiency?period=" + period);
      if (period === effPeriod) $("#efficiency").innerHTML = efficiencyHtml(a, "period"); // drop a stale response
    } catch (_) {}
  }
  refreshEfficiency();
  setInterval(refreshEfficiency, 15000);
  setTimeout(renderRepoBar, 300);
  if (window.CtxUI) { CtxUI.bindNewTask(); CtxUI.initThresholds(); }
  setInterval(() => { delete repoInfoCache[filterEl.dataset.want]; renderRepoBar(); }, 20000);
}

// ---------------- task detail ----------------

function initTask() {
  rememberFolds();
  const id = document.body.dataset.taskId;
  const images = window.ImageAttachments?.create($("#instruction"), $("#instruction-attachments"), "task:" + id);
  let task = null;
  let gitTab = "status";
  let stopping = false;
  let sending = false;
  let gateWorking = false;
  let contractLoaded = false;
  const logEl = $("#log");

  function setMsg(text, isError) {
    const el = $("#action-msg");
    el.textContent = text || "";
    el.className = isError ? "error" : "muted";
    el.hidden = !text;
  }

  function renderTask() {
    const t = task;
    const active = ACTIVE.includes(t.status);
    const waiting = WAITING.includes(t.status);
    const busy = active || waiting;
    document.title = `${t.name} - Codex GUI`;
    $("#task-name").textContent = t.name;
    $("#task-status").className = "status " + (t.status === "completed" ? t.task_outcome || "needs_review" : t.status);
    $("#task-status").textContent = taskStatusText(t);
    if (t.status === "retry_wait") { $("#task-status").dataset.retryAt = t.next_retry_at; $("#task-status").dataset.retry = `${t.retry_count}/${t.max_retries}`; }
    else { delete $("#task-status").dataset.retryAt; }
    $("#prompt").textContent = t.prompt;
    window.ImageAttachments?.history($("#image-message-history"), t.messages);
    $("#git-branch").textContent = t.branch;
    const rows = [
      ["Status", taskStatusText(t)], ["Provider", t.provider === "claude" ? "Claude Code" : "Codex"], ["Repository", t.repository],
      ["Branch", t.branch + (t.branch_deleted ? " (deleted)" : "")], ["Worktree", t.worktree + (t.worktree_removed ? " (removed)" : t.worktree_pending ? " (created when the task starts)" : "")],
      ["Base ref", `${t.base_ref} (${t.base_sha.slice(0, 10)})`], ["Model", t.effective_model || t.model || "default"],
      ["Reasoning", effortLabel(t.reasoning_effort)], ["Speed", t.service_tier === "default" ? "Standard" : t.service_tier],
      ["Output verbosity", t.model_verbosity], ["Web search", { cached: "cached", live: "live", disabled: "off" }[t.web_search_mode] || (t.web_search_enabled ? "live" : "off")], ["Network access", t.network_access ? "on" : "off"],
      ["Auto approval", t.auto_approval ? "on (--approve-for-me)" : "off"], ["Sandbox", t.sandbox],
      ["Adaptive reasoning", t.adaptive_reasoning ? "on (suggestions only)" : "off"], ["Context guard", t.context_guard ? "on" : "off"],
      ["Started at", dt(t.started_at)], ["Finished at", dt(t.finished_at)],
      ["Backend", t.backend], ["Exit code", t.exit_code ?? "-"],
      ["Session", (t.session_id || t.codex_thread_id) || "-"], ["Last turn at", dt(t.last_turn_at)],
    ];
    if (t.provider === 'claude') {
      const codexOnly = ['Speed', 'Output verbosity', 'Web search', 'Network access', 'Auto approval', 'Sandbox', 'Adaptive reasoning', 'Context guard'];
      for (let i = rows.length - 1; i >= 0; --i) if (codexOnly.includes(rows[i][0])) rows.splice(i, 1);
      rows.push(['Permission mode', t.provider_options?.permission_mode || 'dontAsk'], ['Sandbox', 'Claude CLI sandbox (no unsandboxed fallback)']);
    }
    window.ProviderUI?.task(t);
    if (t.status_detail) rows.push(["Detail", t.status_detail]);
    $("#meta").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
    $("#meta-summary").textContent = "· " + [t.effective_model || t.model || "default", effortLabel(t.reasoning_effort),
      t.service_tier === "default" ? "Standard" : t.service_tier, t.sandbox, t.branch].join(" · ") + (t.status_detail ? ` · ${t.status_detail}` : "");

    if (!busy) stopping = false;
    $("#stop-btn").hidden = !busy;
    $("#stop-btn").disabled = stopping;
    $("#stop-btn").textContent = stopping ? "Stopping…" : "Stop";
    const hasWorktree = !t.worktree_removed && !t.worktree_pending;
    const canGit = !busy && hasWorktree;
    $("#commit-btn").hidden = !canGit;
    $("#push-btn").hidden = !canGit;
    $("#del-wt-btn").hidden = busy || !hasWorktree;
    $("#del-branch-btn").hidden = !(t.worktree_removed && !t.branch_deleted);
    $("#agents-btn").hidden = !hasWorktree;

    // Additional instruction. Idle: Send resumes the thread. Running (app-server): Send steers the running turn.
    const idle = !busy && t.status !== "blocked" && hasWorktree;
    const fastScheduleLabel = $('#sched-speed-fast').closest('label');
    if (fastScheduleLabel) fastScheduleLabel.hidden = t.capabilities?.fast === false;
    if (t.capabilities?.fast === false) $('#sched-speed-standard').checked = true;
    const steerable = active && t.status === "running" && t.backend === "app-server" && !t.worktree_removed;
    $("#send-btn").textContent = steerable ? "Send to running turn" : "Send Standard";
    $("#send-btn").disabled = sending || !(steerable || (idle && (t.session_id || t.codex_thread_id)));
    $("#send-fast-btn").hidden = active || t.capabilities?.fast === false;  // the speed is chosen per turn; an instruction added to a running turn has none
    $("#send-fast-btn").disabled = sending || !(idle && (t.session_id || t.codex_thread_id));
    $("#new-session-btn").disabled = !idle || sending;
    $("#resume-btn").hidden = t.status !== "interrupted";
    $("#resume-btn").disabled = sending || !(t.session_id || t.codex_thread_id);
    const canSchedule = !t.worktree_removed;  // a reservation can be made while the thread is busy: that is its point
    $("#instruction").disabled = sending || !(idle || steerable || canSchedule);
    $("#session-id").textContent = (t.session_id || t.codex_thread_id) ? `session ${(t.session_id || t.codex_thread_id)}` : "";
    $("#instruction-hint").textContent =
      waiting ? "The task is waiting for the scheduler; it takes instructions once it has run." :
      t.status === "blocked" ? "The task is blocked by a dependency: use Run Anyway or retry the failed dependency." :
      active && !steerable ? (t.backend === "app-server" ? "The turn is starting: you can add an instruction in a moment." :
                                                          "Task is running: send the next instruction when it has finished (the exec backend cannot add to a running turn).") :
      t.worktree_removed ? "The worktree was deleted." :
      !(t.session_id || t.codex_thread_id) ? "No provider session was recorded for this task: use Start New Session." : "";

    // Retry with more reasoning: only ever on click. The suggested step is highlighted after a failed turn.
    const ladder = ["low", "medium", "high"];
    // "default" (Auto) is below both steps; xhigh / max / ultra are above them: never offer a step down.
    const at = ladder.includes(t.reasoning_effort) ? ladder.indexOf(t.reasoning_effort) : t.reasoning_effort === "default" ? -1 : 99;
    const canRetry = idle && (t.session_id || t.codex_thread_id) && t.adaptive_reasoning !== 0 && !sending;
    for (const [id, effort, rank] of [["#retry-medium-btn", "medium", 1], ["#retry-high-btn", "high", 2]]) {
      const el = $(id);
      el.hidden = !(canRetry && at < rank);
      el.classList.toggle("primary", !!t.retry_suggestion && t.retry_suggestion.effort === effort);
    }
    $("#retry-hint").hidden = $("#retry-medium-btn").hidden && $("#retry-high-btn").hidden;
    $("#retry-hint").textContent = t.retry_suggestion
      ? `The last turn failed. Retry with ${effortLabel(t.retry_suggestion.effort)} sends the instruction below (or the last one) again in the same thread with that effort.`
      : "Retry with … sends the instruction below (or the last one) again in the same thread with more reasoning effort.";

    // Quota
    $("#quota-banner").hidden = t.status !== "waiting-for-quota";
    $("#quota-detail").textContent = t.status_detail ? `(${t.status_detail})` : "";
    $("#quota-retry-btn").disabled = sending;

    // Context guard (warning only) and manual compaction
    const ctx = t.context || {};
    $("#context-guard").hidden = !ctx.warn;
    if (ctx.warn) $("#guard-title").textContent = `Context usage: ${Math.round(ctx.percent)}%`;
    const canCompact = idle && (t.session_id || t.codex_thread_id) && t.backend === "app-server" && !sending;
    $("#compact-btn").hidden = !(t.backend === "app-server" && (t.session_id || t.codex_thread_id));
    document.querySelectorAll(".compact-btn").forEach((b) => (b.disabled = !canCompact));
    renderContext(t);
    renderObserved(t);
    renderDeps(t);
    renderCompletion(t);
    renderSchedule(t, canSchedule);
    renderRecovery(t);
    if (window.CtxUI) CtxUI.renderTask(t, ctxHandlers);
    window.MobileUI?.renderTask(t);
  }

  // ----- dependencies and recovery -----

  function renderCompletion(t) {
    const evidence = t.evidence_result || "UNKNOWN";
    const approval = t.approval_source === "auto_evidence" ? "✓ Auto-approved" :
      t.approval_source === "manual" || t.manual_override ? (t.task_outcome === "success" ? "✓ Approved manually" : "Marked blocked manually") :
      t.outcome_source === "legacy" ? "Legacy success" :
      t.status === "completed" && t.task_outcome === "success" ? "Previously accepted" :
      t.semantic_status === "SUCCESS" && evidence === "PASS" ? "Awaiting approval" : "Not approved";
    const rows = [["Execution", t.status === "completed" ? "Completed normally" : statusText(t.status)],
      ["Semantic result", t.semantic_status === "SUCCESS" ? "✓ SUCCESS" : t.semantic_status || "UNKNOWN"],
      ["Evidence", ({PASS: "✓ Verified", FAIL: "✗ Failed", UNKNOWN: "⚠ Unknown"})[evidence]],
      ["Evidence reason", t.evidence_reason || "Completion has not been checked."],
      ["Approval", approval], ["Approved at", dt(t.approved_at)],
      ["Outcome", (t.task_outcome || "needs_review").replaceAll("_", " ").toUpperCase()],
      ["Reason", t.outcome_reason || "Completion has not been checked."], ["Checked at", dt(t.completion_checked_at)],
      ["Source", t.outcome_source || "unverified"]];
    if (t.manual_override) rows.push(["Manual override", `${t.manual_override_by} · ${dt(t.manual_override_at)}`]);
    $("#completion-summary").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
    $("#completion-approvals").innerHTML = (t.completion_approvals || []).map((a) =>
      `<li>${esc(dt(a.approved_at))} · ${esc(a.approval_source)} · ${esc(a.semantic_status)} / ${esc(a.evidence_result)} → ${esc(a.task_outcome)} · ${esc(a.actor || "automatic")}<br>${esc(a.reason)}</li>`
    ).join("") || '<li class="muted">No approval recorded.</li>';
    const checks = t.completion_checks || [];
    $("#completion-checks").innerHTML = checks.map((c) => {
      const approved = c.name === "manual approval" && t.manual_override && t.task_outcome === "success";
      return `<li>${({pass: "✓", fail: "✗", skipped: "−", pending: "⏸", unavailable: "⚠"})[approved ? "pass" : c.status] || "−"} ${esc(c.name)} <span class="muted">${esc(approved ? "approved manually" : c.reason)}</span></li>`;
    }).join("");
    const paused = (t.dependents || []).filter((d) => ["waiting_dependencies", "blocked"].includes(d.status)).length;
    $("#completion-dependents").textContent = `Dependents: ${paused} paused`;
    for (const sel of ["#completion-check-btn", "#completion-success-btn", "#completion-blocked-btn"]) $(sel).disabled = gateWorking || t.completion_pending || t.status !== "completed";
    $("#completion-contract-save-btn").disabled = gateWorking || t.completion_pending || [...ACTIVE, "retry_wait"].includes(t.status);
    $("#completion-instruction-btn").disabled = gateWorking || t.completion_pending || BUSY.includes(t.status) || !(t.session_id || t.codex_thread_id);
    $("#completion-cancel-btn").disabled = gateWorking || !paused;
    if (!contractLoaded) {
      $("#completion-contract-editor").value = JSON.stringify(t.completion_contract || {}, null, 2);
      contractLoaded = true;
    }
  }

  async function gateAction(action) {
    if (gateWorking) return;
    gateWorking = true;
    renderCompletion(task);
    try { await action(); setMsg("Completion gate updated."); await refresh(); }
    catch (e) { setMsg(e.message, true); }
    finally { gateWorking = false; if (task) renderCompletion(task); }
  }
  $("#completion-instruction-btn").addEventListener("click", () => { $("#instruction").scrollIntoView({block: "center"}); $("#instruction").focus(); });
  $("#completion-check-btn").addEventListener("click", () => gateAction(() => api("POST", `/api/tasks/${id}/completion/checks`)));
  $("#completion-success-btn").addEventListener("click", () => {
    if (!confirm("Mark this task SUCCESS despite its current completion outcome? Dependent tasks may start immediately. Your account, time and reason will be recorded.")) return;
    const reason = prompt("Reason for manual success:");
    if (!reason || !reason.trim()) return;
    gateAction(() => api("POST", `/api/tasks/${id}/completion/override`, {outcome: "success", reason, confirm: true}));
  });
  $("#completion-blocked-btn").addEventListener("click", () => {
    const reason = prompt("Reason this task is blocked:");
    if (!reason || !reason.trim()) return;
    gateAction(() => api("POST", `/api/tasks/${id}/completion/override`, {outcome: "blocked", reason}));
  });
  $("#completion-cancel-btn").addEventListener("click", () => {
    if (confirm("Cancel all waiting dependent tasks, including downstream dependents?")) gateAction(() => api("POST", `/api/tasks/${id}/dependents/cancel`));
  });
  $("#completion-contract-save-btn").addEventListener("click", () => gateAction(() => api("PUT", `/api/tasks/${id}/completion/contract`, JSON.parse($("#completion-contract-editor").value))));

  function renderDeps(t) {
    const deps = t.dependencies || [], blocks = t.dependents || [];
    $("#deps-section").hidden = !deps.length && !blocks.length;
    const left = t.deps_total - t.deps_done;
    $("#deps-summary").textContent = deps.length
      ? `(${t.deps_done}/${t.deps_total} complete)` + (t.status === "waiting_dependencies" ? ` · Waiting for ${left} task${left === 1 ? "" : "s"}` : "")
      : "";
    $("#deps-items").innerHTML = deps.map((d) => {
      const [mark, cls] = d.status === "completed" && d.task_outcome !== "success" ? ["⏸", "wait"] : DEP_MARK[d.status] || (ACTIVE.includes(d.status) || WAITING.includes(d.status) ? ["…", "wait"] : ["⏸", "wait"]);
      return `<li><span class="mark ${cls}">${mark}</span> <a href="/tasks/${esc(d.id)}">${esc(d.name)}</a> <span class="muted">${esc(taskStatusText(d))}${d.status === "completed" && d.task_outcome !== "success" ? ": " + esc(d.outcome_reason) : ""}</span></li>`;
    }).join("");
    $("#blocks-line").hidden = !blocks.length;
    $("#blocks-line").innerHTML = blocks.length ? "Waiting for this task: " + blocks.map((d) => `<a href="/tasks/${esc(d.id)}">${esc(d.name)}</a> (${esc(statusText(d.status))})`).join(", ") : "";
    $("#run-anyway-btn").hidden = !["waiting_dependencies", "blocked"].includes(t.status);
    $("#retry-deps-btn").hidden = t.status !== "blocked";
  }

  // ----- scheduled instructions: a follow-up turn for this task's existing thread, after other tasks complete -----

  const SCHED_LABEL = { waiting_dependencies: "WAITING", waiting_thread: "WAITING FOR THREAD", ready: "READY", running: "RUNNING",
                        completed: "COMPLETED", blocked: "BLOCKED", cancelled: "CANCELLED", failed: "FAILED" };
  const SCHED_FINISHED = ["completed", "cancelled", "failed"];
  const SCHED_CANCELLABLE = ["waiting_dependencies", "waiting_thread", "ready", "blocked"];
  const schedDeps = new Set();   // the tasks ticked in "Depends on" (kept across the re-renders of the list)
  let schedTasks = [];
  let schedTasksAt = 0;
  let schedDepsKey = "";

  function schedItem(r) {
    const deps = (r.dependencies || []).map((d) => {
      const [mark, cls] = d.status === "completed" && d.task_outcome !== "success" ? ["⏸", "wait"] : DEP_MARK[d.status] || (ACTIVE.includes(d.status) || WAITING.includes(d.status) ? ["…", "wait"] : ["⏸", "wait"]);
      return `<span class="dep"><span class="mark ${cls}">${mark}</span><a href="/tasks/${esc(d.id)}">${esc(d.name)}</a>` +
        `${d.status === "completed" && d.task_outcome === "success" ? "" : ` <span class="muted">${esc(taskStatusText(d))}${d.status === "completed" ? ": " + esc(d.outcome_reason) : ""}</span>`}</span>`;
    }).join("");
    const note = r.status === "waiting_thread" ? `This thread is busy (${esc(r.wait_note || "")}): it is sent when the thread is idle.`
      : r.status === "running" ? "Sent. Use Stop to stop it; if Codex stops unexpectedly the task's automatic recovery continues the same thread."
      : ["blocked", "failed", "cancelled"].includes(r.status) && r.blocked_reason ? esc(r.blocked_reason) : "";
    const cancel = SCHED_CANCELLABLE.includes(r.status) ? `<button class="sched-cancel" data-sid="${r.id}">Cancel</button>` : "";
    const when = r.finished_at ? ` · ${esc(dt(r.finished_at))}` : r.started_at ? ` · sent ${esc(dt(r.started_at))}` : "";
    return `<li id="scheduled-${r.id}" class="${SCHED_FINISHED.includes(r.status) ? "done" : ""}"><div class="sched-head"><b>#${r.id}</b>` +
      `<span class="status ${esc(r.status)}">${esc(SCHED_LABEL[r.status] || r.status)}</span>` +
      `<span class="muted">Speed: ${esc(r.speed)}${when}</span><span class="spacer"></span>${cancel}</div>` +
      (r.dependencies && r.dependencies.length ? `<div class="sched-deps"><span class="muted">After:</span> ${deps}</div>` : "") +
      `<div class="sched-prompt">“${esc(r.prompt.length > 400 ? r.prompt.slice(0, 400) + "…" : r.prompt)}”</div>` +
      (window.ImageAttachments ? `<div class="attachment-list">${ImageAttachments.gallery(r.attachments)}</div>` : "") +
      (note ? `<div class="small muted">${note}</div>` : "") + `</li>`;
  }

  function renderSchedule(t, canSchedule) {
    const list = t.scheduled_instructions || [];
    const open = list.filter((r) => !SCHED_FINISHED.includes(r.status));
    const done = list.filter((r) => SCHED_FINISHED.includes(r.status));
    $("#scheduled-section").hidden = !list.length;
    $("#scheduled-summary").textContent = open.length ? `(${open.length} pending${open.some((r) => r.status === "ready") ? ", ready to send" : ""})` : "";
    $("#scheduled-items").innerHTML = open.map(schedItem).join("");
    $("#scheduled-done").hidden = !done.length;
    $("#scheduled-done-summary").textContent = `Finished (${done.length})`;
    $("#scheduled-done-items").innerHTML = done.slice().reverse().map(schedItem).join("");
    $("#schedule-box").hidden = !canSchedule;
    $("#schedule-btn").disabled = sending || !canSchedule;
    $("#schedule-hint").textContent = t.status === "completed" ? "" :
      t.status === "failed" || t.status === "stopped" || t.status === "interrupted" || t.status === "waiting-for-quota" || t.status === "blocked"
        ? `This task is ${statusText(t.status)}: a scheduled instruction waits until it has completed.`
        : "This thread is busy: a scheduled instruction waits for the current turn to finish.";
    const target = (window.location?.hash || '').match(/^#scheduled-(\d+)$/);
    if (target && done.some(r=>String(r.id)===target[1])) $("#scheduled-done").open = true;
    if (target && !document.body.dataset.scheduleLocated) {
      const row = document.getElementById('scheduled-'+target[1]);
      if (row) { row.scrollIntoView({block:'center'}); document.body.dataset.scheduleLocated='1'; }
    }
    renderSchedChoices();
  }

  // The "Depends on" list: every other task. Rebuilt only when it changed, so a tick does not undo what the user is doing.
  function renderSchedChoices() {
    const after = $("#delivery-after").checked;
    $("#sched-deps-box").hidden = !after;
    if (!after) return;
    const tasks = schedTasks.filter((x) => x.id !== id);
    const key = tasks.map((x) => `${x.id}:${x.status}:${x.name}`).join("|");
    if (key === schedDepsKey) return;
    schedDepsKey = key;
    $("#sched-deps").innerHTML = tasks.map((x) =>
      `<label class="check"><input type="checkbox" class="sched-dep" value="${esc(x.id)}" ${schedDeps.has(x.id) ? "checked" : ""}> ${esc(x.name)} ` +
      `<span class="muted">${esc(repoName(x.repository))} · ${esc(taskStatusText(x))}</span></label>`).join("") ||
      `<span class="muted">No other tasks.</span>`;
  }
  async function loadSchedTasks() {
    if (!$("#delivery-after").checked || Date.now() - schedTasksAt < 5000) { renderSchedChoices(); return; }
    schedTasksAt = Date.now();
    try { schedTasks = (await api("GET", "/api/tasks")).tasks || []; } catch (_) { /* the list stays as it was */ }
    renderSchedChoices();
  }
  $("#delivery-idle").addEventListener("change", renderSchedChoices);
  $("#delivery-after").addEventListener("change", () => { schedTasksAt = 0; loadSchedTasks(); });
  $("#sched-deps").addEventListener("change", (ev) => {
    const el = ev.target;
    if (!el || el.type !== "checkbox" || !el.value) return;
    if (el.checked) schedDeps.add(el.value); else schedDeps.delete(el.value);
  });
  $("#scheduled-section").addEventListener("click", (ev) => {
    const b = ev.target && ev.target.closest ? ev.target.closest("button.sched-cancel") : null;
    if (!b) return;
    const sid = b.dataset.sid;
    if (!confirm(`Cancel scheduled instruction #${sid}? It will not be sent.`)) return;
    action("Cancel", async () => { await api("DELETE", `/api/tasks/${id}/scheduled/${sid}`); return `Scheduled instruction #${sid} cancelled`; });
  });
  $("#schedule-btn").addEventListener("click", async () => {
    const prompt = $("#instruction").value;
    if (!prompt.trim() && !images?.hasImages()) { setMsg("Write an instruction or attach a file first.", true); return; }
    const after = $("#delivery-after").checked;
    const deps = after ? [...schedDeps] : [];
    if (after && !deps.length) { setMsg("Select at least one task to wait for, or choose “Send when thread is idle”.", true); return; }
    const fast = $("#sched-speed-fast").checked;
    if (fast && !confirm("Schedule this instruction at Fast speed?\n\nFast costs 2x at API-equivalent prices and consumes your included usage faster. Only this turn is Fast.")) return;
    sending = true;
    images?.setBusy(true);
    renderTask();
    try {
      await action("Schedule Instruction", async () => {
        await api("POST", `/api/tasks/${id}/scheduled`, { prompt, ...(images?.hasImages() ? { attachment_ids: await images.ids() } : {}), depends_on: deps, service_tier: fast ? "fast" : "standard" });
        $("#instruction").value = "";
        images?.clear();
        schedDeps.clear();
        schedDepsKey = "";
        return after ? `Scheduled: sent when ${deps.length} task(s) have completed and this thread is idle` : "Scheduled: sent when this thread is idle";
      });
    } finally {
      sending = false;
      images?.setBusy(false);
      renderTask();
    }
  });

  function renderRecovery(t) {
    const rows = [["Auto retry", t.auto_retry_enabled ? "ON" : "OFF"], ["Retries", `${t.retry_count} / ${t.max_retries}`]];
    if (t.last_failure_message) rows.push(["Last failure", `${t.last_failure_message}${t.last_failure_kind ? ` [${t.last_failure_kind}]` : ""}`]);
    if (t.status === "retry_wait") rows.push(["Next retry", `${dt(t.next_retry_at)} (in ${retryIn(t)})`]);
    $("#recovery-summary").textContent = `· auto retry ${t.auto_retry_enabled ? "ON" : "OFF"} · ${t.retry_count}/${t.max_retries}` +
      (t.last_failure_kind ? ` · last failure: ${t.last_failure_kind}` : "");
    $("#recovery-dl").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
    $("#retry-now-btn").hidden = t.status !== "retry_wait";
    $("#retry-btn").hidden = !["failed", "stopped"].includes(t.status);
    $("#auto-retry-btn").textContent = t.auto_retry_enabled ? "Disable Auto Retry" : "Enable Auto Retry";
    $("#recovery-hint").textContent =
      t.status === "retry_wait" ? "The task stopped unexpectedly. It is retried in the same worktree and the same Codex thread, with a short instruction to check the current state first." :
      t.status === "failed" || t.status === "stopped" ? "Retry runs the task again in the same worktree and Codex thread. Use Start New Session for a different thread." :
      "Only unexpected stops are retried. Stop, quota, authentication and configuration problems are not.";
  }

  function renderAttempts(list) {
    $("#attempts").hidden = !list.length;
    $("#attempts-body").innerHTML = list.map((a) => {
      const how = { initial: "first run", instruction: "instruction", new_session: "new session", compact: "compact", auto_retry: "auto retry",
                    manual_retry: "manual retry", restart_recovery: "GUI restart" }[a.trigger_kind] || a.trigger_kind;
      const result = a.result + (a.was_resume ? " (resumed same thread)" : "");
      const session = a.provider_session_id || a.codex_thread_id || "";
      return `<tr><td>${a.attempt_number}</td><td>${esc(hms(a.started_at))}</td><td>${esc(how)}</td><td>${esc(result)}</td>` +
        `<td title="${esc(session)}">${esc((session || "-").slice(0, 8))}</td>` +
        `<td title="${esc(a.failure_message || "")}">${esc(a.failure_kind ? `${a.failure_kind}: ${(a.failure_message || "").slice(0, 70)}` : "")}</td></tr>`;
    }).join("");
  }
  async function refreshAttempts() {
    try { renderAttempts((await api("GET", `/api/tasks/${id}/attempts`)).attempts); } catch (_) {}
  }

  function renderContext(t) {
    const c = t.context || {};
    const known = c.window != null || c.tokens != null;
    $("#context-box").hidden = !known && !(t.session_id || t.codex_thread_id);
    if ($("#context-box").hidden) return;
    $("#context-dl").innerHTML =
      `<dt>Current</dt><dd>${c.tokens == null ? "unknown" : esc(kfmt(c.tokens))}</dd>` +
      `<dt>Model window</dt><dd>${c.window == null ? "unknown" : esc(kfmt(c.window))}</dd>`;
    const bar_ = $("#context-bar");
    bar_.className = "bar " + (c.warn ? "warm" : "ok");
    bar_.firstElementChild.style.width = (c.percent == null ? 0 : Math.min(100, c.percent)) + "%";
    $("#context-note").textContent =
      c.tokens == null ? "Measured from the next turn (Codex reports the context size with each model request)." :
      c.percent == null ? "" : `${c.percent.toFixed(0)}% of the model window`;
  }

  function renderObserved(t) {
    const o = t.observed_quota;
    $("#observed-box").hidden = !o;
    if (!o) return;
    const row = (label, pair) => pair ? `<dt>${label}</dt><dd>${Math.round(pair[0])}% → ${Math.round(pair[1])}%</dd>` : "";
    $("#observed-dl").innerHTML = row("5 hour", o.five_hour) + row("Weekly", o.weekly);
    $("#observed-note").textContent = o.note;
    $("#observed-summary").textContent = "· " + [["5 hour", o.five_hour], ["Weekly", o.weekly]].filter(([, p]) => p)
      .map(([l, p]) => `${l} ${Math.round(p[0])}% → ${Math.round(p[1])}%`).join(", ");
  }

  function renderUsage(u) {
    const l = u.latest;
    const rows = l ? [
      ["Input", num(l.input_tokens)], ["Cached", num(l.cached_input_tokens)],
      ["Uncached", num(l.uncached_input_tokens)], ["Cache hit", pct(l.cache_hit_rate)],
      ["Output", num(l.output_tokens)],
      ...(l.reasoning_output_tokens != null ? [["Reasoning", num(l.reasoning_output_tokens)]] : []),
      ...(l.cache_write_input_tokens ? [["Cache write", num(l.cache_write_input_tokens)]] : []),
    ] : [];
    $("#latest-usage").innerHTML = l
      ? `<div class="muted">Latest turn (${l.turn})</div><dl class="usage">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`
      : "no completed turn yet";
    $("#usage-summary").textContent = l ? `· input ${num(l.input_tokens)} · cache hit ${pct(l.cache_hit_rate)} · output ${num(l.output_tokens)}` : "";
    $("#efficiency").innerHTML = u.turns.length ? efficiencyHtml(u.efficiency, "task") : "no turn yet";
    const eff = u.turns.length ? u.efficiency : null, saved = eff && eff.total && eff.total.turns ? eff.total.saved_percent : null;
    $("#efficiency-summary").textContent = eff ? `· cache hit ${pct(eff.cache_hit_rate)}` + (saved != null ? ` · saved ${pct(saved)}` : "") : "";
    $("#turns").hidden = !u.turns.length;
    $("#turns-body").innerHTML = u.turns.map((r) =>
      `<tr><td>${r.turn}${r.kind === "compact" ? " (compact)" : ""}${r.status !== "completed" ? ` <span class="muted">${esc(r.status)}</span>` : ""}</td><td>${r.session}</td>` +
      `<td>${num(r.input_tokens)}</td><td>${num(r.cached_input_tokens)}</td>` +
      `<td>${esc(pct(r.cache_hit_rate))}</td><td>${num(r.output_tokens)}</td><td>${num(r.reasoning_output_tokens)}</td></tr>`).join("");
  }

  async function refreshUsage() {
    try { renderUsage(await api("GET", `/api/tasks/${id}/usage`)); } catch (_) {}
  }

  // One request at a time. The DOM is a contiguous byte range of this task's JSONL.
  const latestBtn = $("#log-latest"), olderBtn = $("#log-older"), newerBtn = $("#log-newer");
  const logError = $("#log-error");
  const MAX_ROWS = 750;
  let followLog = true, paused = false, reading = false, initialized = false;
  let start = 0, offset = 0, logTimer;

  function logControls() {
    olderBtn.hidden = !start;
    newerBtn.hidden = !paused;
    latestBtn.hidden = followLog && !paused;
    olderBtn.disabled = newerBtn.disabled = latestBtn.disabled = reading;
  }
  logEl.addEventListener("scroll", () => {
    followLog = !paused && logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 30;
    logControls();
  });

  async function logRequest(view, cursor) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const res = await fetch(`/api/tasks/${id}/log?view=${view}&offset=${cursor}`, { signal: controller.signal, cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function logRow(e) {
    const div = document.createElement("div");
    div.dataset.start = e.start;
    div.dataset.end = e.end;
    const kind = e.stream === "stdout" ? (e.type === "raw" ? "raw" : "") : e.stream;
    div.className = "entry " + kind + (/\/(agent_message|agentMessage)$/.test(e.type) ? " agent_message" : "") + (e.detail ? " has-event" : "");
    if (/commandExecution|command_execution|fileChange|file_change/.test(e.type)) div.classList.add("literal");
    div.innerHTML = `<span class="ts">${esc(hms(e.ts))}</span><span class="type" title="${esc(e.type)}">${esc(e.type)}</span><span class="msg">${esc(e.message)}</span>`;
    if (e.detail) {
      div.querySelector(".type").addEventListener("click", async () => {
        const next = div.querySelector("pre.raw-json");
        if (next) { next.remove(); return; }
        const pre = document.createElement("pre");
        pre.className = "raw-json";
        pre.textContent = "Loading…";
        div.querySelector(".msg").appendChild(pre);
        try {
          const data = await logRequest("entry", e.start);
          const item = data.entries[0];
          if (!item || data.offset !== e.end) throw new Error("Log entry changed");
          if (pre.isConnected) pre.textContent = item.event == null ? item.message : JSON.stringify(item.event, null, 2);
        } catch (err) {
          pre.textContent = err.message;
        }
      });
    }
    return div;
  }

  function displayLog(view, data) {
    const older = view === "older", tail = view === "tail";
    if (!tail && (older ? data.offset !== start : data.start !== offset)) throw new Error("Log position changed");
    if (!tail && !data.entries.length) return;
    // Don't evict what the user is reading when a burst arrives.
    if (!tail && !older && !paused && !followLog && logEl.childElementCount + data.entries.length > MAX_ROWS) {
      paused = true;
      return;
    }
    const frag = document.createDocumentFragment();
    for (const e of data.entries) frag.appendChild(logRow(e));
    const previous = logEl.firstElementChild;
    if (tail) {
      logEl.replaceChildren(frag);
      paused = false;
      followLog = true;
    } else if (older) {
      logEl.prepend(frag);
      followLog = false;
    } else {
      logEl.appendChild(frag);
      if (paused) paused = data.more;
    }
    while (logEl.childElementCount > MAX_ROWS) {
      if (older) paused = true;
      (older ? logEl.lastElementChild : logEl.firstElementChild).remove();
    }
    start = Number(logEl.firstElementChild?.dataset.start || 0);
    offset = Number(logEl.lastElementChild?.dataset.end || 0);
    $("#log-count").textContent = `(${logEl.childElementCount} shown)`;
    if (followLog) logEl.scrollTop = logEl.scrollHeight;
    else if (older && previous) {
      const added = previous.getBoundingClientRect().top - logEl.firstElementChild.getBoundingClientRect().top;
      logEl.scrollTop = Math.max(0, added - logEl.clientHeight);
    }
  }

  async function pullLog(view = initialized ? "newer" : "tail") {
    if (reading) return;
    clearTimeout(logTimer);
    reading = true;
    logControls();
    let delay = task && BUSY.includes(task.status) ? 1000 : 4000;
    try {
      let data = await logRequest(view, view === "older" ? start : view === "tail" ? 0 : offset);
      if (data.reset) {
        view = "tail";
        data = await logRequest(view, 0);
      }
      displayLog(view, data);
      initialized = true;
      if (view === "newer" && data.more && data.entries.length) delay = 50;
      logError.hidden = true;
    } catch (err) {
      logError.textContent = "ログ取得失敗 " + err.message;
      logError.hidden = false;
      delay = 1000;
    } finally {
      reading = false;
      logControls();
      if (!paused) logTimer = setTimeout(() => pullLog(), delay);
    }
  }
  olderBtn.addEventListener("click", () => pullLog("older"));
  newerBtn.addEventListener("click", async () => {
    await pullLog("newer");
    logEl.scrollTop = logEl.scrollHeight;
  });
  latestBtn.addEventListener("click", () => {
    if (paused) return pullLog("tail");
    followLog = true;
    logEl.scrollTop = logEl.scrollHeight;
    logControls();
  });
  pullLog();

  function colorDiff(text) {
    return text.split("\n").map((l) => {
      const e = esc(l);
      if (l.startsWith("diff --git")) return `<span class="file">${e}</span>`;
      if (l.startsWith("@@")) return `<span class="hunk">${e}</span>`;
      if (l.startsWith("+") && !l.startsWith("+++")) return `<span class="add">${e}</span>`;
      if (l.startsWith("-") && !l.startsWith("---")) return `<span class="del">${e}</span>`;
      return e;
    }).join("\n");
  }

  async function refreshGit() {
    try {
      const g = await api("GET", `/api/tasks/${id}/git`);
      if (!g.available) {
        const msg = g.error ? "git error: " + g.error : "worktree no longer exists";
        $("#git-status").textContent = $("#git-stat").textContent = $("#git-diff-body").textContent = $("#git-log").textContent = msg;
        return;
      }
      $("#git-status").textContent = g.status || "(clean)";
      $("#git-stat").textContent = g.diff_stat || "(no changes vs base)";
      $("#git-diff-body").innerHTML = g.diff ? colorDiff(g.diff) : "";
      $("#git-log").textContent = g.log;
    } catch (e) {
      $("#git-status").textContent = "error: " + e.message;
    }
  }

  document.querySelectorAll("#git-tabs button").forEach((b) => b.addEventListener("click", () => {
    gitTab = b.dataset.tab;
    document.querySelectorAll("#git-tabs button").forEach((x) => x.classList.toggle("active", x === b));
    $("#git-status").hidden = gitTab !== "status";
    $("#git-diff").hidden = gitTab !== "diff";
    $("#git-log").hidden = gitTab !== "log";
    $("#task-files").hidden = gitTab !== "files";
    if (gitTab === "files") window.TaskFileUI.refresh();
  }));

  async function action(label, fn) {
    setMsg(label + "…");
    try {
      const out = await fn();
      setMsg(out || label + ": done");
    } catch (e) {
      setMsg(label + " failed: " + e.message, true);
    }
    await tick(true);
  }

  $("#run-anyway-btn").addEventListener("click", () => {
    if (!confirm("Start this task now, without waiting for its dependencies?")) return;
    action("Run Anyway", async () => { await api("POST", `/api/tasks/${id}/run-anyway`); return "Run Anyway: started"; });
  });
  $("#retry-deps-btn").addEventListener("click", () => action("Retry Failed Dependency", async () => {
    let r;
    try {
      r = await api("POST", `/api/tasks/${id}/retry-dependencies`, {});
    } catch (e) {
      if (e.code !== "over_limit" || !confirm(`${e.message}\n\nRetry anyway?`)) throw e;
      r = await api("POST", `/api/tasks/${id}/retry-dependencies`, { confirm_over_limit: true });
    }
    return `Retried ${r.retried.length} task(s)` + (r.problems.length ? `; skipped: ${r.problems.join("; ")}` : "");
  }));
  $("#retry-now-btn").addEventListener("click", () => action("Retry Now", async () => { await api("POST", `/api/tasks/${id}/retry`, {}); return "Retry Now: started"; }));
  $("#retry-btn").addEventListener("click", () => action("Retry", async () => {
    try {
      await api("POST", `/api/tasks/${id}/retry`, {});
    } catch (e) {
      if (e.code !== "over_limit" || !confirm(`${e.message}\n\nRetry anyway?`)) throw e;
      await api("POST", `/api/tasks/${id}/retry`, { confirm_over_limit: true });
    }
    return "Retry: started (same worktree, same Codex thread)";
  }));
  $("#auto-retry-btn").addEventListener("click", () => {
    const enable = !task.auto_retry_enabled;
    if (!enable && task.status === "retry_wait" && !confirm("Turn off automatic retry? The pending retry is cancelled and the task is marked failed (Retry still works by hand).")) return;
    action(enable ? "Enable Auto Retry" : "Disable Auto Retry", async () => { await api("POST", `/api/tasks/${id}/auto-retry`, { enabled: enable }); });
  });
  $("#max-retries-btn").addEventListener("click", () => {
    const v = prompt("Maximum automatic retries (0-10):", String(task.max_retries));
    if (v === null) return;
    action("Max retries", async () => { await api("POST", `/api/tasks/${id}/auto-retry`, { max_retries: Number(v) }); });
  });
  $("#stop-btn").addEventListener("click", () => {
    if (window.MobileUI && !MobileUI.confirmAction("このタスクの実行を停止しますか？")) return;
    stopping = true;
    action("Stop", async () => { await api("POST", `/api/tasks/${id}/stop`); });
  });
  $("#commit-btn").addEventListener("click", () => {
    const message = prompt("Commit message (all changes are staged with git add -A):", `codex-gui: ${task.name}`);
    if (message === null) return;
    action("Commit", async () => (await api("POST", `/api/tasks/${id}/commit`, { message })).output);
  });
  $("#push-btn").addEventListener("click", () => {
    if (!confirm(`git push -u origin ${task.branch}?`)) return;
    action("Push", async () => (await api("POST", `/api/tasks/${id}/push`)).output || "pushed");
  });
  $("#del-wt-btn").addEventListener("click", () => action("Delete worktree", async () => {
    if (window.MobileUI && !MobileUI.confirmAction("このタスクのworktreeを削除しますか？")) return "cancelled";
    try {
      await api("DELETE", `/api/tasks/${id}/worktree`);
    } catch (e) {
      if (e.code !== "dirty") throw e;
      if (!confirm("The worktree has uncommitted changes (incl. untracked files) that will be LOST.\nThe branch and its commits are kept.\n\nDelete anyway?")) {
        throw new Error("cancelled");
      }
      await api("DELETE", `/api/tasks/${id}/worktree?force=true`);
    }
    return "worktree deleted (branch kept)";
  }));
  $("#del-branch-btn").addEventListener("click", () => action("Delete branch", async () => {
    if (!confirm(`Delete branch ${task.branch}? (git branch -d; refuses if unmerged)`)) throw new Error("cancelled");
    try {
      await api("DELETE", `/api/tasks/${id}/branch`);
    } catch (e) {
      if (e.code !== "unmerged") throw e;
      if (!confirm("The branch has commits that are not merged anywhere and will be lost.\n\nForce delete (git branch -D)?")) {
        throw new Error("cancelled");
      }
      await api("DELETE", `/api/tasks/${id}/branch?force=true`);
    }
    return "branch deleted";
  }));

  async function sendInstruction({ path = "messages", label = "Send", confirmText = "", effort = null, fallbackToLast = false, tier = null }) {
    let prompt = $("#instruction").value;
    let previousImages = [];
    if (!prompt.trim() && !images?.hasImages() && fallbackToLast) {
      prompt = task.last_prompt || "";
      const lastMessage = task.messages?.at(-1);
      if (lastMessage?.prompt === prompt) previousImages = lastMessage.attachment_ids || [];
    }
    if (!prompt.trim() && !images?.hasImages() && !previousImages.length) { setMsg("Write an instruction or attach a file first.", true); return; }
    if (confirmText && !confirm(confirmText)) return;
    sending = true;
    images?.setBusy(true);
    renderTask();
    try {
      await action(label, async () => {
        const body = { prompt, ...(images?.hasImages() ? { attachment_ids: await images.ids() } : {}) };
        if (path === 'new-session' && $('#new-session-provider')?.value && $('#new-session-provider').value !== task.provider) {
          body.provider = $('#new-session-provider').value;
          body.model = $('#new-session-model').value;
          if (body.provider === 'claude') body.provider_options = {trusted_repository:$('#new-session-trust').checked};
        }
        if (previousImages.length) body.attachment_ids = previousImages;
        if (effort) body.reasoning_effort = effort;
        if (tier) body.service_tier = tier;  // Send Standard / Send Fast: the speed of this turn only
        await api("POST", `/api/tasks/${id}/${path}`, body);
        $("#instruction").value = "";
        images?.clear();
        return label + ": started";
      });
    } finally {
      sending = false;
      images?.setBusy(false);
      renderTask();
    }
  }
  $("#send-btn").addEventListener("click", () => sendInstruction(ACTIVE.includes(task.status) ? { label: "Send to running turn" } : { label: "Send Standard", tier: "standard" }));
  $("#send-fast-btn").addEventListener("click", () => sendInstruction({ label: "Send Fast", tier: "fast",
    confirmText: "Send this instruction at Fast speed?\n\nFast costs 2x at API-equivalent prices and consumes your included usage faster. Only this turn is Fast; the next Send is Standard." }));
  // Context Efficiency panel actions (the choices are the user's; the GUI never does any of them on its own)
  const ctxHandlers = {
    zoneAction: async (what) => {
      if (what === "continue") { await action("Continue", async () => { await api("POST", `/api/tasks/${id}/context-ack`); return "Continuing in the same thread (nothing changed)"; }); return; }
      if (what === "compact") { $("#compact-btn").click(); return; }
      $("#instruction").focus();
      setMsg("Write the first instruction of the new session, then press Start New Session.", false);
    },
    changeProfile: async (current) => {
      const next = (prompt(`Tool profile (full / development / minimal). Current: ${current}\n\nChanging tool configuration may reduce prompt cache reuse.`, current) || "").trim().toLowerCase();
      if (!next || next === current) return;
      if (!confirm(`Change the tool profile to "${next}"?\n\nChanging tool configuration may reduce prompt cache reuse.`)) return;
      await action("Change tool profile", async () => { await api("POST", `/api/tasks/${id}/tool-profile`, { profile: next, confirm: true }); return "tool profile changed"; });
    },
  };
  if (window.CtxUI) {
    CtxUI.loadAudit(id);
    $("#ctx-agents-details").addEventListener("toggle", (ev) => { if (ev.target.open) CtxUI.loadAudit(id); });
  }
  $("#retry-medium-btn").addEventListener("click", () => sendInstruction({ label: "Retry with Medium", effort: "medium", fallbackToLast: true }));
  $("#retry-high-btn").addEventListener("click", () => sendInstruction({ label: "Retry with High", effort: "high", fallbackToLast: true }));
  $("#resume-btn").addEventListener("click", () => action("Resume", async () => {
    const r = await api("POST", "/api/tasks/resume-interrupted", { task_ids: [id] });
    if (r.skipped.length) throw new Error(r.skipped[0].reason);
    return "Resume: started";
  }));
  $("#new-session-btn").addEventListener("click", () => sendInstruction({ path: "new-session", label: "Start New Session",
    confirmText: "Start a NEW Codex thread in this worktree?\n\nThe conversation so far is not carried over and the previous thread's cached input is not reused." }));
  $("#quota-retry-btn").addEventListener("click", () => {
    // No thread yet (the first turn never ran): a plain first run. Otherwise the same thread continues.
    sendInstruction({ path: (task.session_id || task.codex_thread_id) ? "messages" : "new-session", label: "Retry", fallbackToLast: true });
  });
  document.querySelectorAll(".compact-btn").forEach((b) => b.addEventListener("click", () => {
    if (!confirm("Compact this thread?\n\nCodex summarizes the older context to shrink it. The task, worktree, branch and thread stay the same.\n" +
                 "Compaction itself uses some of your included usage.")) return;
    action("Compact", async () => { await api("POST", `/api/tasks/${id}/compact`); return "Compact: started"; });
  }));

  let lastGit = 0;
  let lastUsage = 0;
  let wasActive = true;
  async function tick(forceGit) {
    try {
      task = await api("GET", `/api/tasks/${id}`);
      renderTask();
      await loadSchedTasks();
      const active = ACTIVE.includes(task.status);
      const now = Date.now();
      if (forceGit || (active && now - lastUsage > 3000) || (wasActive && !active) || lastUsage === 0) {
        lastUsage = now;
        await refreshUsage();
        await refreshAttempts();
      }
      if (forceGit || (active && now - lastGit > 3000) || (wasActive && !active) || lastGit === 0) {
        lastGit = now;
        await refreshGit();
      }
      wasActive = active;
    } catch (e) {
      setMsg("cannot refresh: " + e.message, true);
    }
  }

  // Poll fast while active; slow down once the task is finished.
  (async function loop() {
    await tick();
    setTimeout(loop, task && BUSY.includes(task.status) ? 1000 : 4000);
  })();
}

// ---------------- AGENTS.md editor ----------------

function initAgents() {
  const scope = document.body.dataset.scope;            // "repository" | "task"
  const repository = document.body.dataset.repository;
  const taskId = document.body.dataset.taskId;
  const text = $("#agents-text");
  let current = { path: "AGENTS.md", sha256: "", exists: false, content: "" };

  const base = () => (scope === "task" ? `/api/tasks/${taskId}/agents-md` : "/api/agents-md");
  const query = (path) => (scope === "task" ? `?path=${encodeURIComponent(path)}` : `?repository=${encodeURIComponent(repository)}&path=${encodeURIComponent(path)}`);
  const dirty = () => text.value !== current.content;

  function msg(textContent, kind) {
    const el = $("#agents-msg");
    el.textContent = textContent || "";
    el.className = kind || "muted";
    el.hidden = !textContent;
  }
  function updateGutter() {
    const n = text.value.split("\n").length;
    $("#gutter").textContent = Array.from({ length: n }, (_, i) => i + 1).join("\n");
    $("#gutter").scrollTop = text.scrollTop;
    $("#dirty-flag").textContent = dirty() ? "● unsaved changes" : "";
  }

  function renderGit(g) {
    $("#agents-git").hidden = false;
    const label = { untracked: "Untracked", modified: "Modified", added: "Added", deleted: "Deleted", clean: "Clean (no changes)",
                    missing: "Does not exist", ignored: "Ignored by git", conflict: "Conflict" }[g.state] || g.state;
    $("#git-state").textContent = (g.short ? g.short + "\n" : "") + label;
    $("#agents-diff").hidden = true;
  }

  async function load(path) {
    msg("");
    try {
      const r = await api("GET", base() + query(path));
      current = { path: r.path, sha256: r.sha256, exists: r.exists, content: r.content };
      $("#agents-root").textContent = r.root;
      const files = r.files.includes("AGENTS.md") || !r.exists ? r.files : ["AGENTS.md", ...r.files];
      $("#file-pick-wrap").hidden = files.length < 2;
      $("#file-pick").innerHTML = files.map((f) => `<option value="${esc(f)}" ${f === r.path ? "selected" : ""}>${esc(f)}</option>`).join("");
      $("#agents-missing").hidden = r.exists;
      $("#agents-editor").hidden = !r.exists;
      if (r.exists) text.value = r.content;
      $("#agents-missing p b").textContent = `${r.path} does not exist`;
      $("#create-btn").textContent = `Create ${r.path}`;
      renderGit(r.git);
      updateGutter();
    } catch (e) {
      $("#agents-missing").hidden = $("#agents-editor").hidden = $("#agents-git").hidden = true;
      msg(e.message, "error");
    }
  }

  async function save() {
    try {
      const body = { content: text.value, path: current.path, expected_sha: current.sha256 };
      if (scope === "repository") body.repository = repository;
      const r = await api("PUT", base(), body);
      msg(r.changed ? `Saved ${current.path}` : `No changes: ${current.path} was not written`, "ok");
      current.sha256 = r.sha256;
      current.exists = true;
      current.content = text.value;
      $("#agents-missing").hidden = true;
      $("#agents-editor").hidden = false;
      const g = await api("GET", base() + query(current.path));
      renderGit(g.git);
      updateGutter();
    } catch (e) {
      msg((e.code === "changed" ? "Not saved: " : "Save failed: ") + e.message, "error");
    }
  }

  text.addEventListener("input", updateGutter);
  text.addEventListener("scroll", () => { $("#gutter").scrollTop = text.scrollTop; });
  text.addEventListener("keydown", (ev) => {
    if (ev.key === "Tab" && !ev.shiftKey && !ev.ctrlKey && !ev.altKey) {
      ev.preventDefault();
      const { selectionStart: a, selectionEnd: b } = text;
      text.setRangeText("\t", a, b, "end");
      updateGutter();
    }
  });
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      if (!$("#agents-editor").hidden) save();
    }
  });
  window.addEventListener("beforeunload", (ev) => { if (dirty()) { ev.preventDefault(); ev.returnValue = ""; } });

  $("#save-btn").addEventListener("click", save);
  $("#reload-btn").addEventListener("click", () => {
    if (dirty() && !confirm("Discard your unsaved changes and reload the file from disk?")) return;
    load(current.path);
  });
  $("#create-btn").addEventListener("click", () => {
    current.sha256 = "";  // "I expect it to be absent": a file that appeared meanwhile is not overwritten
    current.content = "";
    $("#agents-missing").hidden = true;
    $("#agents-editor").hidden = false;
    text.value = "# Project instructions\n\n";
    text.focus();
    updateGutter();
    msg("Not created yet: press Save to write the file.", "muted");
  });
  $("#file-pick").addEventListener("change", (ev) => {
    if (dirty() && !confirm("Discard your unsaved changes?")) { ev.target.value = current.path; return; }
    load(ev.target.value);
  });
  $("#diff-btn").addEventListener("click", async () => {
    const pre = $("#agents-diff");
    if (!pre.hidden) { pre.hidden = true; return; }
    try {
      const d = await api("GET", base() + "/diff" + query(current.path));
      pre.innerHTML = d.diff ? colorDiffText(d.diff) : esc(d.state === "missing" ? "(file does not exist)" : "(no changes)");
      pre.hidden = false;
    } catch (e) {
      msg(e.message, "error");
    }
  });

  load(new URLSearchParams(location.search).get("path") || "AGENTS.md");  // the health check's Edit button names the file
}

function colorDiffText(text) {
  return text.split("\n").map((l) => {
    const e = esc(l);
    if (l.startsWith("diff --git")) return `<span class="file">${e}</span>`;
    if (l.startsWith("@@")) return `<span class="hunk">${e}</span>`;
    if (l.startsWith("+") && !l.startsWith("+++")) return `<span class="add">${e}</span>`;
    if (l.startsWith("-") && !l.startsWith("---")) return `<span class="del">${e}</span>`;
    return e;
  }).join("\n");
}

const page = document.body.dataset.page;
initCliUpdates();
if (page === "dashboard") initDashboard();
else if (page === "task") initTask();
else if (page === "agents") initAgents();
