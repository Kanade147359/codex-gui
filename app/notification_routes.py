"""Notification center, owner policy, device enrollment and deep links."""
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import notification_store as store
from .gui_auth import origins
from .notification_delivery import Policy
from .notification_transport import generate_vapid, public_vapid, validate_subscription
from .routes import TEMPLATES

router = APIRouter()
_static = Path(__file__).resolve().parent.parent / "static"


def service(request):
    return request.app.state.notices


def session(request):
    ident = request.state.gui_session
    if not ident:
        raise HTTPException(403, "GUI の管理者ログインが必要です")
    return ident


@router.get("/notifications")
def center(request: Request):
    return TEMPLATES.TemplateResponse(request, "notification_center.html", {})


@router.get("/notifications/settings")
def settings(request: Request):
    return TEMPLATES.TemplateResponse(request, "notification_settings.html", {})


@router.get("/notification-sw.js")
def service_worker():
    return FileResponse(_static / "notification-sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@router.get("/notification.webmanifest")
def manifest():
    return FileResponse(_static / "notification.webmanifest", media_type="application/manifest+json")


@router.get("/api/notifications")
def history(request: Request, before: int = Query(2**63-1, ge=1, le=2**63-1), action: bool = False,
            limit: int = Query(25, ge=1, le=100)):
    n = service(request)
    with n.db._lock:
        policy = n.policy(n.db._conn).in_app
        return {**store.listing(n.db, before, action, limit, policy), "unread": store.count(n.db, policy)}


@router.get("/api/notifications/count")
def count(request: Request):
    n = service(request)
    with n.db._lock:
        return {"unread": store.count(n.db, n.policy(n.db._conn).in_app)}


class Read(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=100)


@router.post("/api/notifications/read")
def mark_read(request: Request, body: Read):
    if any(not 0 < i < 2**63 for i in body.ids):
        raise HTTPException(422, "無効な通知番号です")
    n = service(request)
    store.mark_read(n.db, body.ids, int(time.time()))
    return {"ok": True}


@router.delete("/api/notifications/history")
def clear(request: Request):
    service(request).clear()
    return {"ok": True}


@router.get("/notifications/open/{notice}")
def open_notification(request: Request, notice: int):
    if not 0 < notice < 2**63:
        raise HTTPException(404, "通知対象が見つかりません")
    n = service(request)
    with n.db._lock:
        row = n.db._conn.execute(f"SELECT task_id,kind FROM gui_notices n WHERE id=? AND {store.VISIBLE}",
                                 (notice,)).fetchone()
    if not row:
        raise HTTPException(404, "通知対象が見つかりません")
    return RedirectResponse(store.path(row["task_id"], row["kind"]), status_code=303)


@router.get("/api/notifications/settings")
def get_policy(request: Request):
    n = service(request)
    now = int(n.clock())
    ident = request.state.gui_session
    with n.db._lock:
        c = n.db._conn
        policy = n.policy(c)
        devices = c.execute("""SELECT d.id,d.name,d.session=? AS current FROM gui_notice_devices d
                            JOIN gui_notice_sessions s ON s.id=d.session WHERE s.revision=? AND s.expires>?""",
                            (ident, n.auth.revision, now)).fetchall() if ident else []
        results = c.execute("""SELECT d.channel,d.state,d.result,d.tries,d.updated,d.duplicate,
                               CASE WHEN d.state='pending' THEN d.due END AS next_attempt, device.name AS device
                               FROM gui_notice_delivery d
                               LEFT JOIN gui_notice_devices device ON device.id=d.destination AND d.channel='push'
                               LEFT JOIN gui_notice_sessions s ON s.id=device.session
                               WHERE d.channel='ntfy' OR s.revision=? OR d.result='subscription_expired'
                               ORDER BY d.updated DESC,d.notice DESC LIMIT 20""", (n.auth.revision,)).fetchall() if ident else []
        return {"policy": policy.model_dump(), "configured": store.meta(c, "policy") is not None,
                "events": {k: v[:2] for k, v in store.LABELS.items()
                if k not in ("test", "summary")}, "can_manage_external": bool(ident),
                "login_enabled": n.auth.enabled, "external_disabled": n.settings.notification_external_disabled, "targets": sorted(n.targets) if ident else [],
                "external_link": bool(n.origin), "origins": origins(request), "devices": [dict(r) for r in devices],
                "channel_ready": {k: bool(ident and n._authorized(c, k, policy)) for k in ("push", "ntfy")},
                "results": [dict(r) for r in results]}


@router.put("/api/notifications/settings")
def save_policy(request: Request, policy: Policy):
    try:
        service(request).save(policy, bool(request.state.gui_session))
    except PermissionError:
        raise HTTPException(403, "GUI の管理者ログインが必要です") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return get_policy(request)


@router.post("/api/notifications/vapid")
def vapid(request: Request):
    session(request)
    n = service(request)
    with store.transaction(n.db) as c:
        value = store.meta(c, "vapid_private")
        if not value:
            value = generate_vapid()
            store.set_meta(c, "vapid_private", value)
    return {"public_key": public_vapid(value)}


class Keys(BaseModel):
    auth: str = Field(min_length=22, max_length=22)
    p256dh: str = Field(min_length=87, max_length=87)


class Device(BaseModel):
    endpoint: str = Field(max_length=2048)
    keys: Keys
    name: str = Field("ブラウザー", max_length=60)


@router.post("/api/notifications/devices")
def add_device(request: Request, device: Device):
    ident = session(request)
    try:
        validate_subscription(device.endpoint, device.keys.p256dh, device.keys.auth)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    n = service(request)
    with store.transaction(n.db) as c:
        if not store.meta(c, "vapid_private"):
            raise HTTPException(409, "先に端末登録を開始してください")
        existing = c.execute("SELECT id,session FROM gui_notice_devices WHERE endpoint=?", (device.endpoint,)).fetchone()
        if existing and existing["session"] != ident:
            if c.execute("SELECT 1 FROM gui_notice_sessions WHERE id=? AND revision=? AND expires>?",
                         (existing["session"], n.auth.revision, int(n.clock()))).fetchone():
                raise HTTPException(409, "別のログインで登録済みです。端末を解除してから登録してください")
            c.execute("DELETE FROM gui_notice_devices WHERE id=?", (existing["id"],))
            existing = None
        name = " ".join(device.name.split()) or "ブラウザー"
        if existing:
            c.execute("UPDATE gui_notice_devices SET public_key=?,auth=?,name=? WHERE id=?",
                      (device.keys.p256dh, device.keys.auth, name, existing["id"]))
            return {"id": existing["id"]}
        if c.execute("SELECT count(*) FROM gui_notice_devices").fetchone()[0] >= 30:
            raise HTTPException(409, "登録できる端末数に達しました")
        ident_device = secrets.token_hex(16)
        c.execute("INSERT INTO gui_notice_devices VALUES (?,?,?,?,?,?,?)", (
            ident_device, ident, device.endpoint, device.keys.p256dh, device.keys.auth, name, store.latest(c)))
    return {"id": ident_device}


@router.delete("/api/notifications/devices/{device_id}")
def revoke_device(request: Request, device_id: str):
    session(request)
    n = service(request)
    with store.transaction(n.db) as c:
        c.execute("""DELETE FROM gui_notice_devices WHERE id=? AND session IN
                     (SELECT id FROM gui_notice_sessions WHERE revision=?)""", (device_id, n.auth.revision))
    return {"ok": True}


@router.post("/api/notifications/test/{channel}", status_code=202)
def test_notification(request: Request, channel: Literal["push", "ntfy"]):
    ident = session(request)
    try:
        service(request).test(channel, ident)
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    return {"queued": True}


class Answer(BaseModel):
    approve: bool | None = None
    answers: dict[str, str] = Field(default_factory=dict, max_length=12)
    scope: Literal["turn"] | None = None
    revision: str | None = Field(default=None, max_length=32)


@router.get("/api/tasks/{task_id}/codex-requests")
async def codex_requests(request: Request, task_id: str):
    manager = request.app.state.manager
    manager.get(task_id)
    return {"requests": manager.task_notices.list(task_id)}


@router.post("/api/tasks/{task_id}/codex-requests/{operation}")
async def reply(request: Request, task_id: str, operation: str, answer: Answer):
    from .appserver import AppServerError
    manager = request.app.state.manager
    task = manager.get(task_id)
    if any(len(k) > 150 or len(v) > 4000 for k, v in answer.answers.items()):
        raise HTTPException(422, "回答が長すぎます")
    if task["status"] != "running" or task_id in manager._stop_requested:
        raise HTTPException(409, "この操作はすでに終了しました")
    try:
        if not manager.task_notices.respond(task_id, operation, answer.approve, answer.answers,
                                            scope=answer.scope, revision=answer.revision):
            raise HTTPException(404, "操作が見つかりません")
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except AppServerError:
        raise HTTPException(409, "Codex との接続が切れました") from None
    return {"ok": True}


@router.get("/api/notifications/devices/{device_id}/active")
def device_active(request: Request, device_id: str):
    ident = session(request)
    n = service(request)
    with n.db._lock:
        c = n.db._conn
        policy = n.policy(c)
        active = (policy.push.enabled and n._authorized(c, "push", policy) and c.execute(
            "SELECT 1 FROM gui_notice_devices WHERE id=? AND session=?", (device_id, ident)).fetchone())
    if not active:
        raise HTTPException(404, "端末が見つかりません")
    return {"active": True}
