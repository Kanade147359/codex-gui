"use strict";
(() => {
  const q = selector => document.querySelector(selector);
  const center = q("#notice-center"), settings = q("#notice-settings"), bell = q("#notice-bell");
  if (!bell) return;
  const base = "/api/notifications";
  const priorities = { action: "要対応", warning: "警告", complete: "完了", info: "情報" };
  const channels = { in_app: "アプリ内", push: "Web Push", ntfy: "ntfy" };
  const updates = "BroadcastChannel" in window ? new BroadcastChannel("codex-gui-notices") : null;
  const date = value => new Date(value * 1000).toLocaleString();
  const create = (name, content, className) => {
    const node = document.createElement(name);
    if (content !== undefined) node.textContent = content;
    if (className) node.className = className;
    return node;
  };

  let pageCursor = [null], nextCursor = null, shown = [], version = 0, refreshing = false, refreshAgain = false;
  function button(label, click) {
    const node = create("button", label);
    node.type = "button";
    node.addEventListener("click", click);
    return node;
  }
  function explain(error) {
    if (error.status === 401) return "ログインの有効期限が切れました。再ログインしてください（HTTP 401）。";
    if (error.status) return error.message + "（HTTP " + error.status + "）";
    if (error.name === "TimeoutError") return "サーバーからの応答がありません。";
    if (error instanceof TypeError) return "通信に失敗しました。ネットワークを確認してください。";
    return error.message;
  }
  function badge(unread) {
    const node = q("#notice-count");
    node.hidden = !unread;
    node.textContent = unread > 99 ? "99+" : unread;
    bell.setAttribute("aria-label", unread ? "通知、未読 " + unread + " 件" : "通知");
    bell.removeAttribute("title");
  }
  function readApi(path) {
    return api("GET", base + path, undefined, window.AbortSignal?.timeout?.(15000));
  }
  async function refreshHistory() {
    const ticket = ++version, params = new URLSearchParams();
    if (pageCursor.at(-1)) params.set("before", pageCursor.at(-1));
    if (q("#notice-action").checked) params.set("action", "true");
    const result = await readApi("?" + params);
    if (ticket !== version) return;
    badge(result.unread);
    q("#notice-status").textContent = result.items.length ? "" : "表示する通知はありません。";
    nextCursor = result.next;
    q("#notice-prev").disabled = pageCursor.length === 1;
    q("#notice-next").disabled = !nextCursor;
    shown = result.items.filter(item => item.seen === null).map(item => item.id);
    q("#notice-read-page").disabled = shown.length === 0;
    const list = q("#notice-items");
    if (list.dataset.snapshot === JSON.stringify(result.items)) return;
    list.dataset.snapshot = JSON.stringify(result.items);
    list.replaceChildren(...result.items.map(renderNotice));
  }
  function renderNotice(item) {
    const node = create("li", undefined, "notice-item");
    node.dataset.unread = item.seen === null;
    const detail = create("div");
    const meta = create("div", undefined, "notice-item-meta");
    const label = create("strong", priorities[item.priority], "notice-priority " + item.priority);
    const when = create("time", date(item.created));
    when.dateTime = new Date(item.created * 1000).toISOString();
    meta.append(label, when);
    if (item.priority === "action") {
      meta.append(create("span", item.resolved === null ? "未解決" : "解消済み"));
    }
    if (item.seen === null) meta.append(create("span", "未読"));
    const link = create("a", item.message, "notice-task-link");
    link.href = item.path;
    detail.append(meta, link);
    if (item.task) {
      const task = create(item.task_path ? "a" : "div", item.task, "notice-task-name");
      if (item.task_path) task.href = item.task_path;
      detail.append(task);
    }
    if (item.affected) detail.append(create("div", `影響を受けた後続タスク・予約 ${item.affected} 件`));
    if (item.resume_at && item.resolved === null) {
      detail.append(create("div", "再開見込み " + date(item.resume_at)));
    }
    node.append(detail);
    if (item.seen === null) node.append(button("既読にする", () => mark([item.id])));
    return node;
  }
  let saving = false;
  async function mark(ids) {
    if (!ids.length || saving) return;
    saving = true;
    const errorNode = q("#notice-write-error");
    errorNode.hidden = true;
    try {
      await api("POST", base + "/read", { ids });
      version++;
      updates?.postMessage("changed");
      await refresh();
    } catch (error) {
      errorNode.textContent = "既読を保存できませんでした。" + explain(error);
      errorNode.hidden = false;
    } finally {
      saving = false;
    }
  }
  let timer, failures = 0;
  async function refresh() {
    clearTimeout(timer);
    if (document.hidden) return;
    if (refreshing) { refreshAgain = true; return; }
    refreshing = true;
    const status = q("#notice-sync");
    try {
      if (center) await refreshHistory();
      else badge((await readApi("/count")).unread);
      if (settings && q("#notice-policy").hidden) await loadSettings(true);
      failures = 0;
      if (status) status.hidden = true;
    } catch (error) {
      failures++;
      const message = explain(error);
      bell.title = message;
      bell.setAttribute("aria-label", "通知 · " + message);
      if (status) {
        status.hidden = false;
        status.textContent = message;
      }
      if (error.status === 401) {
        q("#notice-count").hidden = true;
        if (center) {
          shown = [];
          const list = q("#notice-items");
          list.replaceChildren();
          delete list.dataset.snapshot;
          q("#notice-read-page").disabled = true;
        }
        if (settings) q("#notice-policy").hidden = true;
      }
    } finally {
      refreshing = false;
      const delay = failures ? Math.min(60000, 2000 * 2 ** failures) : center ? 4000 : 20000;
      if (!document.hidden) timer = setTimeout(refresh, refreshAgain ? 0 : delay);
      refreshAgain = false;
    }
  }
  if (center) {
    q("#notice-read-page").onclick = () => mark(shown);
    const navigate = () => {
      version++;
      q("#notice-read-page").disabled = true;
      refresh();
    };
    q("#notice-action").onchange = () => { pageCursor = [null]; navigate(); };
    q("#notice-prev").onclick = () => { pageCursor.pop(); navigate(); };
    q("#notice-next").onclick = () => { if (nextCursor) { pageCursor.push(nextCursor); navigate(); } };
  }
  const loadSettings = settings ? initSettings() : null;
  if (updates) updates.onmessage = refresh;
  document.addEventListener("visibilitychange", refresh);
  for (const event of ["focus", "pageshow", "online"]) window.addEventListener(event, refresh);
  refresh();

  const requestPanel = q("#codex-requests");
  if (requestPanel) {
    let before = "";
    const path = `/api/tasks/${encodeURIComponent(document.body.dataset.taskId)}/codex-requests`;
    const loadRequests = async () => {
      if (document.hidden) return;
      try {
        const { requests } = await api("GET", path);
        const snapshot = JSON.stringify(requests);
        if (snapshot === before) return;
        before = snapshot;
        requestPanel.hidden = requests.length === 0;
        q("#codex-request-items").replaceChildren(...requests.map(renderRequest));
        if (requests.length && location.hash === "#codex-requests") requestPanel.scrollIntoView();
      } catch { /* The task refresh separately handles missing tasks and permissions. */ }
    };
    const renderRequest = operation => {
      const item = create("form");
      item.className = "notice-requests-form";
      async function respond(answer) {
        const controls = [...item.elements];
        controls.forEach(c => c.disabled = true);
        try {
          await api("POST", path + "/" + operation.id, answer);
          updates?.postMessage("changed");
          q("#codex-request-status").textContent = "";
          await loadRequests();
          await refresh();
        } catch (error) { q("#codex-request-status").textContent = error.message; }
        finally { controls.forEach(c => c.disabled = false); }
      }
      if (operation.kind === "question") {
        item.append(...operation.questions.map((question, index) => {
          const label = create("label", [question.title, question.question].filter(Boolean).join(" "));
          const constrained = question.options.length && !question.allow_other;
          const entry = create(constrained ? "select" : "input");
          entry.name = question.id;
          entry.required = true;
          entry.maxLength = 4000;
          if (constrained) {
            const placeholder = create("option", "選択してください");
            placeholder.value = "";
            entry.append(placeholder, ...question.options.map(value => {
              const choice = create("option", value);
              choice.value = value;
              return choice;
            }));
          } else if (question.options.length) {
            const suggestions = create("datalist");
            suggestions.id = `request-${operation.id}-${index}`;
            for (const option of question.options) {
              const choice = create("option");
              choice.value = option;
              suggestions.append(choice);
            }
            entry.setAttribute("list", suggestions.id);
            label.append(suggestions);
          }
          label.append(entry);
          return label;
        }));
        item.append(create("button", "回答を送信", "primary"));
        item.onsubmit = event => {
          event.preventDefault();
          respond({ answers: Object.fromEntries(new FormData(item)) });
        };
      } else {
        item.append(create("strong", operation.title));
        if (operation.details) item.append(create("pre", operation.details));
        if (operation.reason) item.append(create("p", operation.reason));
        const controls = create("div", undefined, "notice-controls");
        if (operation.can_approve) {
          const wholeTurn = operation.scope === "turn";
          const label = wholeTurn ? "このターンの権限を付与" : "今回のみ承認";
          const prompt = wholeTurn ? "表示された権限を、このターンの終了まで付与しますか？"
            : "表示された操作を今回だけ承認しますか？";
          controls.append(button(label, () => {
            if (confirm(prompt)) respond({ approve: true, scope: wholeTurn ? "turn" : null,
                                           revision: operation.revision });
          }));
        }
        controls.append(button("拒否", () => respond({ approve: false })));
        item.append(controls);
      }
      return item;
    };
    loadRequests();
    const pollRequests = () => {
      if (document.hidden) return;
      const state = q("#task-status")?.dataset.status || q("#task-status")?.textContent || "";
      if (!requestPanel.hidden || /running|実行|starting|開始/i.test(state) || location.hash === "#codex-requests") loadRequests();
    };
    setInterval(pollRequests, 3500);
    document.addEventListener("visibilitychange", pollRequests);
    const target = document.getElementById(location.hash.slice(1));
    if (target?.tagName === "DETAILS") { target.open = true; target.scrollIntoView(); }
  }

  function initSettings() {
    const form = q("#notice-policy"), message = q("#notice-settings-status");
    const fields = {
      target: "target", include_names: "names", zone: "zone", night: "night", urgent_exception: "urgent",
      night_start: "night-start", night_end: "night-end", aggregate_minutes: "aggregate",
      summary_hours: "summary", stall_minutes: "stall", retention_days: "retention",
    };
    let model, firstLoad = true;
    const deviceButtons = [q("#notice-register"), q("#notice-test-push"), q("#notice-test-ntfy")];
    const id = name => q("#notice-" + name);
    const option = (value, label) => { const node = create("option", label); node.value = value; return node; };
    const control = (title, input) => { const node = create("label"); node.append(input, " " + title); return node; };
    const checkbox = (checked, disabled) => {
      const node = create("input");
      node.type = "checkbox";
      node.checked = checked;
      node.disabled = disabled;
      return node;
    };
    function browserCondition() {
      const appleMobile = /iPhone|iPad|iPod/.test(navigator.userAgent)
        || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
      if (!isSecureContext) return "Web Push には HTTPS または localhost が必要です。";
      if (appleMobile && !matchMedia("(display-mode: standalone)").matches && !navigator.standalone) {
        return "iPhone・iPad ではホーム画面に追加して、追加したアプリから登録してください。";
      }
      if (!("serviceWorker" in navigator && "PushManager" in window && "Notification" in window)) {
        return "このブラウザーは Web Push に対応していません。";
      }
      if (Notification.permission === "denied") return "通知が拒否されています。ブラウザーのサイト設定で許可してください。";
      return "";
    }
    function renderForm() {
      const external = model.can_manage_external;
      const { backend, https, invalid, external: configured } = model.origins;
      const here = location.origin;
      const lines = [
        "外部閲覧用URL　" + (configured || (invalid ? "設定が無効です" : "未設定")),
        "ブラウザー　" + here,
        "Backend　" + backend,
        "許可された HTTPS Origin　" + (https || "なし"),
      ];
      if (invalid || (here !== backend && here !== https)) {
        lines.push((invalid ? "URL にはパス・認証情報・クエリを含められません。" : "ブラウザーの Origin が一致しないため更新できません。")
          + " CODEX_GUI_NOTIFICATION_EXTERNAL_URL に閲覧用 HTTPS オリジン（標準以外のポートも含む）を設定して GUI を再起動してください。");
      } else if (https && here === https && !configured) {
        lines.push("Tailscale Serve の接続を認識しました。外部通知にリンクを付ける場合は CODEX_GUI_NOTIFICATION_EXTERNAL_URL を設定してください。");
      }
      id("origins").textContent = lines.join("\n");
      id("external-status").textContent = model.external_disabled
        ? "サーバー設定で外部配信を停止しています。" : external
        ? (model.external_link ? "外部通知に設定済みの閲覧URLを使用します。" : "外部閲覧用URLが未設定です。外部にはリンクを送信しません。")
        : "外部配信の設定には GUI の管理者ログインが必要です。";
      id("target").replaceChildren(option("", "未選択"), ...model.targets.map(target => option(target, target)));
      for (const [key, name] of Object.entries(fields)) {
        const input = id(name);
        if (input.type === "checkbox") input.checked = model.policy[key];
        else input.value = model.policy[key];
      }
      id("target").disabled = id("names").disabled = !external;
      const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      id("zones").replaceChildren(...[...new Set([localZone, "UTC", "Asia/Tokyo"])]
        .filter(Boolean).map(zone => option(zone, zone)));
      if (firstLoad && !model.configured && localZone) id("zone").value = localZone;
      firstLoad = false;
      id("channels").replaceChildren(...Object.entries(channels).map(([key, label]) => {
        const channel = model.policy[key], disabled = key !== "in_app" && !external;
        const group = create("div", undefined, "notice-channel");
        const enabled = checkbox(channel.enabled, disabled);
        enabled.id = `notice-enabled-${key}`;
        const minimum = create("select");
        minimum.id = `notice-minimum-${key}`;
        minimum.disabled = disabled;
        minimum.append(...Object.entries(priorities).map(([value, title]) => option(value, title)));
        minimum.value = channel.minimum;
        group.append(control(label + " を有効化", enabled), control("最低重要度", minimum));
        if (key !== "in_app") {
          const summary = checkbox(channel.summary, disabled);
          summary.id = `notice-summary-${key}`;
          group.append(control("定期サマリー", summary));
          if (channel.enabled && !model.channel_ready[key]) {
            group.append(create("small", "配信を開始するには設定を保存してください。", "muted"));
          }
        }
        return group;
      }));
      id("events").replaceChildren(...Object.entries(model.events).map(([kind, [priority, title]]) => {
        const group = create("fieldset", undefined, "notice-event");
        group.append(create("legend", `${priorities[priority]} · ${title}`));
        for (const [key, label] of Object.entries(channels)) {
          const enabled = checkbox(model.policy[key].events.includes(kind), key !== "in_app" && !external);
          enabled.id = `notice-event-${key}-${kind}`;
          group.append(control(label, enabled));
        }
        return group;
      }));
      form.hidden = false;
    }
    function renderStatus() {
      const condition = browserCondition();
      id("browser-status").textContent = condition || (model.can_manage_external
        ? "登録ボタンからこの端末の通知を許可できます。端末の登録はログインに紐づきます。"
        : "端末登録には GUI の管理者ログインが必要です。");
      deviceButtons[0].disabled = !model.can_manage_external || Boolean(condition);
      deviceButtons[1].disabled = !model.can_manage_external || !model.policy.push.enabled || !model.channel_ready.push
        || !model.devices.some(d => d.current);
      deviceButtons[2].disabled = !model.can_manage_external || !model.policy.ntfy.enabled || !model.channel_ready.ntfy;
      id("device-list").replaceChildren(...model.devices.map(device => {
        const row = create("li", device.name + (device.current ? " · 現在のログイン " : " "));
        row.append(button("解除", () => run(async () => {
          await api("DELETE", `${base}/devices/${device.id}`);
          if (device.current && "serviceWorker" in navigator) {
            const reg = await navigator.serviceWorker.getRegistration();
            const sub = await reg?.pushManager?.getSubscription();
            if (sub) await sub.unsubscribe();
          }
        }, "端末を解除しました。")));
        return row;
      }));
      const resultText = { accepted: "受付済み", accepted_duplicate_possible: "受付済み・重複の可能性あり",
        authentication: "認証に失敗", subscription_expired: "購読が失効", configuration: "設定を確認",
        response_unknown: "応答不明・重複の可能性あり", quiet_hours: "夜間抑制中",
        destination_rejected: "許可された送信先を確認", dns: "名前解決を再確認",
        tls_certificate: "TLS 証明書を確認", suppressed: "配信対象外", configuration_changed: "設定変更で停止" };
      id("results").replaceChildren(...model.results.map(result => {
        const state = { pending: "待機", sending: "送信中", accepted: "受付済み",
          failed: "失敗", cancelled: "停止" }[result.state];
        const exhausted = result.result?.startsWith("exhausted_");
        const reason = exhausted ? "再試行上限" : (resultText[result.result] || result.result || state);
        const duplicate = result.duplicate && !reason.includes("重複") ? " · 重複の可能性あり" : "";
        return create("li", `${date(result.updated)} · ${channels[result.channel]}${result.device ? " / " + result.device : ""} · ${reason}${duplicate}`
          + (result.next_attempt ? " · 次回 " + date(result.next_attempt) : ""));
      }));
    }
    async function read(render = false) {
      model = await readApi("/settings");
      if (render) renderForm();
      renderStatus();
    }
    async function run(action, success) {
      message.textContent = "";
      try { await action(); await read(); message.textContent = success; }
      catch (error) { message.textContent = explain(error); if (model) renderStatus(); }
    }
    form.onsubmit = async event => {
      event.preventDefault();
      const payload = structuredClone(model.policy);
      for (const [key, name] of Object.entries(fields)) {
        const input = id(name);
        if (input.disabled) continue;
        payload[key] = input.type === "checkbox" ? input.checked : input.type === "number" ? input.valueAsNumber : input.value;
      }
      for (const key of Object.keys(channels)) {
        if (key !== "in_app" && !model.can_manage_external) continue;
        payload[key].enabled = id("enabled-" + key).checked;
        payload[key].minimum = id("minimum-" + key).value;
        payload[key].summary = id("summary-" + key)?.checked || false;
        payload[key].events = Object.keys(model.events).filter(kind => id(`event-${key}-${kind}`).checked);
      }
      try {
        model = await api("PUT", base + "/settings", payload);
        renderForm();
        renderStatus();
        updates?.postMessage("changed");
        refresh();
        message.textContent = "通知設定を保存しました。";
      } catch (error) { message.textContent = explain(error); }
    };
    id("refresh").onclick = () => run(() => Promise.resolve(), "配信結果を更新しました。");
    id("clear").onclick = () => {
      if (confirm("未解決の通知を除き、保存済みの通知履歴を削除しますか？")) {
        run(async () => {
          await api("DELETE", base + "/history");
          updates?.postMessage("changed");
          refresh();
        }, "通知履歴を削除しました。");
      }
    };
    id("register").onclick = async () => {
      id("register").disabled = true;
      await run(async () => {
        if (await Notification.requestPermission() !== "granted") throw new Error("通知の許可を確認してください。");
        const [registration, { public_key }] = await Promise.all([
          navigator.serviceWorker.register("/notification-sw.js"), api("POST", base + "/vapid"),
        ]);
        await navigator.serviceWorker.ready;
        const bytes = Uint8Array.from(atob(public_key.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - public_key.length % 4) % 4)),
                                     character => character.charCodeAt(0));
        let subscription = await registration.pushManager.getSubscription();
        if (subscription && subscription.options?.applicationServerKey
            && !new Uint8Array(subscription.options.applicationServerKey).every((v, i) => v === bytes[i])) {
          await subscription.unsubscribe();
          subscription = null;
        }
        subscription ||= await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes });
        const name = matchMedia("(display-mode: standalone)").matches ? "インストール済みアプリ" : "ブラウザー";
        await api("POST", base + "/devices", { ...subscription.toJSON(), name });
      }, "端末を登録しました。");
    };
    for (const channel of ["push", "ntfy"]) id("test-" + channel).onclick = () => run(
      () => api("POST", base + "/test/" + channel), "テスト通知を予約しました。配信結果は「更新」で確認できます。");
    return read;
  }
})();
