"use strict";

self.addEventListener("push", event => {
  let message;
  try { message = event.data?.json(); } catch { return; }
  event.waitUntil((async () => {
    if (!/^[a-f0-9]{32}$/.test(message?.device || "")) return;
    let online = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3000);
    try {
      const device = await fetch(`/api/notifications/devices/${message.device}/active`,
                                 { credentials: "same-origin", cache: "no-store", redirect: "error", signal: controller.signal });
      if (!device.ok || !(await device.json()).active) return;
      online = true;
    } catch { /* Offline browsers receive only the product name and a generic prompt. */ }
    finally { clearTimeout(timeout); }
    await self.registration.showNotification("Codex GUI", {
      body: online && typeof message.body === "string" ? message.body : "通知を確認してください",
      icon: "/static/notification-icon-192.png",
      data: { url: online && typeof message.url === "string" ? message.url : "" },
    });
  })());
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil((async () => {
    let target = new URL("/notifications", self.location.origin);
    try {
      const candidate = new URL(event.notification.data?.url);
      if (candidate.origin === self.location.origin && /^\/notifications(?:\/open\/\d+)?$/.test(candidate.pathname)
          && !candidate.search && !candidate.hash) target = candidate;
      else if (candidate.protocol === "https:" && !candidate.username && !candidate.password
               && /^\/notifications(?:\/open\/\d+)?$/.test(candidate.pathname)
               && !candidate.search && !candidate.hash) {
        // A browser enrolled on localhost may have a separate configured external viewer.
        target = candidate;
      }
    } catch { /* no external link configured */ }
    const windows = await clients.matchAll({ type: "window", includeUncontrolled: true });
    const existing = windows.find(item => item.url === target.href);
    if (existing) await existing.focus();
    else await clients.openWindow(target.href);
  })());
});
