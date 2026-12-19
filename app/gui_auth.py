"""Optional single-owner GUI login. The Codex account login remains independent."""
import hmac
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import notification_store as store

COOKIE = "codex_gui_session"
_LIFETIME = 30 * 86400
router = APIRouter()
_SAFE = re.compile(r"/[a-zA-Z0-9_/.-]*(?:\?[a-zA-Z0-9_.=&%+~-]*)?(?:#[a-zA-Z0-9_-]*)?")


def safe_next(value):
    if not value or len(value) > 1500 or not _SAFE.fullmatch(value) or value.startswith("//"):
        return "/"
    if any(part in (".", "..") for part in urlsplit(value).path.split("/")):
        return "/"
    return value


def secure_database(path):
    """Protect SQLite and sidecars before creating external credentials."""
    for name in (str(path), str(path) + "-wal", str(path) + "-shm"):
        flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
        try:
            fd = os.open(name, flags | (os.O_CREAT if name == str(path) else 0), 0o600)
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("外部通知には所有者が管理する通常のデータベースファイルが必要です")
            if info.st_mode & 0o077:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def _session_id(token):
    return sha256(token.encode("ascii")).hexdigest() if re.fullmatch(r"[A-Za-z0-9_-]{43}", token or "") else ""


class GuiAuth:
    def __init__(self, db, settings):
        self.db = db
        self.user = settings.notification_owner
        self._password = ""
        self.revision = "local"
        self._attempts = {}
        self._login_lock = threading.Lock()
        if settings.notification_password_file:
            try:
                with Path(settings.notification_password_file).open(encoding="utf-8") as f:
                    self._password = f.read(513).rstrip("\r\n")
            except (OSError, UnicodeError):
                raise ValueError("GUI のパスワードファイルを読み込めません") from None
            if not 16 <= len(self._password) <= 512 or not 1 <= len(self.user) <= 128:
                raise ValueError("GUI のログイン設定を確認してください")
            with store.transaction(db) as c:
                key = store.meta(c, "auth_key")
                if not key:
                    key = secrets.token_hex(32)
                    store.set_meta(c, "auth_key", key)
                message = (self.user + "\0" + self._password).encode()
                self.revision = hmac.digest(bytes.fromhex(key), message, "sha256").hex()
                store.set_meta(c, "owner_revision", self.revision)
        else:
            with store.transaction(db) as c:
                if store.meta(c, "owner_revision") is not None:
                    c.execute("DELETE FROM gui_notice_meta WHERE key IN ('owner_revision','external_revision')")
                    c.execute("DELETE FROM gui_notice_devices")
                    c.execute("DELETE FROM gui_notice_sessions")

    @property
    def enabled(self):
        return bool(self._password)

    def verify(self, user, password):
        return (self.enabled and hmac.compare_digest(password.encode(), self._password.encode())
                and hmac.compare_digest(user.encode(), self.user.encode()))

    def current(self, c):
        return self.enabled and store.meta(c, "owner_revision") == self.revision

    def session(self, request):
        ident = _session_id(request.cookies.get(COOKIE))
        if self.enabled and ident:
            with self.db._lock:
                if self.current(self.db._conn) and self.db._conn.execute(
                        "SELECT 1 FROM gui_notice_sessions WHERE id=? AND revision=? AND expires>?",
                                        (ident, self.revision, int(time.time()))).fetchone():
                    return ident
        return None

    def login(self, request, user, password):
        now = int(time.time())
        host = request.client.host if request.client else ""
        with self._login_lock:
            self._attempts = {k: v for k, v in self._attempts.items() if v[0] > now - 60}
            _, count = self._attempts.get(host, (now, 0))
            if count >= 8 or len(self._attempts) >= 256 and host not in self._attempts:
                return None, 429
            if not self.verify(user, password):
                self._attempts[host] = (now, count + 1)
                return None, 401
            self._attempts.pop(host, None)
        token = secrets.token_urlsafe(32)
        with store.transaction(self.db) as c:
            if not self.current(c):
                return None, 401
            c.execute("INSERT INTO gui_notice_sessions VALUES (?,?,?)", (_session_id(token), self.revision, now + _LIFETIME))
        return token, 303

    def revoke(self, ident):
        with store.transaction(self.db) as c:
            c.execute("DELETE FROM gui_notice_devices WHERE session=?", (ident,))
            c.execute("DELETE FROM gui_notice_sessions WHERE id=?", (ident,))


def _loopback_https(request):
    return (request.client is not None and request.client.host in ("127.0.0.1", "::1")
            and request.headers.getlist("x-forwarded-proto") == ["https"])


def origins(request):
    """Pin rewritten hosts to the configured URL. Never take an authority from forwarding headers."""
    notices = request.app.state.notices
    configured = notices.settings.notification_external_url
    external = notices.origin
    url = request.url
    backend = f"{url.scheme}://{url.netloc.lower()}"
    https = external
    # run.sh preserves the real TCP peer. Only a loopback hop preserving the
    # Serve Host may upgrade its scheme, and only without an explicit pin.
    if (not configured and url.scheme == "http" and _loopback_https(request)
            and re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net(?::[0-9]{1,5})?", url.netloc.lower())):
        https = "https://" + url.netloc.lower().removesuffix(":443")
    return {"backend": backend, "https": https, "external": external,
            "invalid": bool(configured and not external)}


def require_origin(request):
    values = request.headers.getlist("origin")
    if request.headers.get("sec-fetch-site") == "cross-site" or len(values) > 1:
        return False
    if not values:
        return True  # Existing non-browser clients
    info = origins(request)
    return bool(values[0]) and values[0] in (info["backend"], info["https"])


async def guard(request, proceed):
    path = request.url.path
    auth = request.app.state.gui_auth
    protected = auth.enabled or path.startswith("/api/notifications") or "/codex-requests" in path
    if protected and request.method not in ("GET", "HEAD", "OPTIONS") and not require_origin(request):
        return JSONResponse({"detail": {"code": "origin_rejected", "message":
            "アクセス元を確認できません。CODEX_GUI_NOTIFICATION_EXTERNAL_URL にブラウザーの HTTPS オリジンを設定し、GUI を再起動してください。"}},
            status_code=403, headers={"Cache-Control": "no-store"})
    try:
        return await _authenticated(request, proceed, auth, path)
    except sqlite3.Error:
        if not path.startswith("/api/notifications"):
            raise
        return JSONResponse({"detail": {"code": "notice_database", "message":
            "通知DBを読み書きできません。ロック、空き容量、書き込み権限を確認してください。"}},
            status_code=503, headers={"Cache-Control": "no-store"})


async def _authenticated(request, proceed, auth, path):
    request.state.gui_session = auth.session(request) if auth.enabled else None
    public = path == "/login" or path.startswith("/static/") or path in ("/notification-sw.js", "/notification.webmanifest")
    if auth.enabled and not request.state.gui_session and not public:
        if request.method == "GET" and not path.startswith("/api/"):
            local = safe_next(path + ("?" + request.url.query if request.url.query else ""))
            return RedirectResponse("/login?" + urlencode({"next": local}), status_code=303,
                                    headers={"Cache-Control": "no-store"})
        return JSONResponse({"detail": "GUI にログインしてください"}, status_code=401,
                            headers={"Cache-Control": "no-store"})
    response = await proceed(request)
    if (auth.enabled and not public) or path.startswith(("/notifications", "/api/notifications")):
        response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/login")
def login_page(request: Request, next: str = "/"):
    if not request.app.state.gui_auth.enabled or request.state.gui_session:
        return RedirectResponse(safe_next(next), status_code=303)
    from .routes import TEMPLATES
    return TEMPLATES.TemplateResponse(request, "gui_login.html", {"next": safe_next(next), "error": ""},
                                     headers={"Cache-Control": "no-store"})


@router.post("/login")
def login_submit(request: Request, username: str = Form(max_length=128), password: str = Form(max_length=512),
                 next: str = Form(default="/", max_length=1500)):
    auth = request.app.state.gui_auth
    target = safe_next(next)
    if not auth.enabled:
        return RedirectResponse("/", status_code=303)
    if request.state.gui_session:
        return RedirectResponse(target, status_code=303)
    token, status = auth.login(request, username, password)
    if token:
        response = RedirectResponse(target, status_code=status, headers={"Cache-Control": "no-store"})
        # A proxy can rewrite Host to localhost and a login need not include Origin.
        # Tightening the cookie here never adds an Origin to the allowlist.
        secure = (request.url.scheme == "https" or _loopback_https(request)
                  or request.headers.get("origin", "").startswith("https://")
                  or request.url.hostname not in ("localhost", "127.0.0.1", "::1"))
        response.set_cookie(COOKIE, token, max_age=_LIFETIME, httponly=True, samesite="strict", secure=secure)
        return response
    from .routes import TEMPLATES
    error = "試行回数が多すぎます。1分後にお試しください。" if status == 429 else "ユーザー名またはパスワードを確認してください。"
    return TEMPLATES.TemplateResponse(request, "gui_login.html", {"next": target, "error": error}, status_code=status,
                                     headers={"Cache-Control": "no-store"})


@router.post("/logout")
def logout(request: Request):
    request.app.state.gui_auth.revoke(request.state.gui_session)
    response = RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE)
    return response
