"""FastAPI app factory. Run with: uvicorn --factory app.main:create_app"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse

from .appserver import AppServerClient
from .catalog import ModelCatalog
from .cli_updates import CLIUpdates
from .codex_runner import CodexRunner
from .config import Settings
from .database import Database
from .gui_auth import GuiAuth, guard, router as gui_auth_router, secure_database
from .notification_delivery import Notifications
from .notification_routes import router as notification_router
from .notification_pull_requests import PullRequests, allowed_repositories
from .notification_transport import external_origin, ntfy_targets
from .routes import router
from .file_routes import router as file_router
from .attachments import AttachmentError
from .task_files import FileError
from .autopilot.routes import router as autopilot_router
from . import completion, ssh_agent
from .task_manager import TaskError, TaskManager
from .storage import ensure_startup_space


class NoCacheStaticFiles(StaticFiles):
    """Always revalidate (ETag) so GUI edits show up on the next load instead of after heuristic caching."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def create_app(settings: Optional[Settings] = None, runner: Optional[CodexRunner] = None,
               app_server: Optional[AppServerClient] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    ensure_startup_space(settings.home)
    settings.ensure_dirs()
    if settings.notification_password_file:
        secure_database(settings.db_path)
    db = Database(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.manager.recover()
        app.state.manager.scheduler.start()
        app.state.notices.start()
        diagnostics = None
        if ssh_agent.diagnostics_enabled():
            # Background: ssh -T may take seconds and must not delay startup.
            repos = list(dict.fromkeys([str(Path.cwd()), *db.recent_repos(5)]))
            diagnostics = asyncio.create_task(
                ssh_agent.log_diagnostics(repos, github_test=ssh_agent.github_test_enabled()))
        app.state.cli_updates.start()
        try:
            yield
        finally:
            await app.state.cli_updates.stop()
            await app.state.notices.stop()
            if diagnostics:
                diagnostics.cancel()
            await app.state.manager.shutdown()
            db.close()

    app = FastAPI(title="Codex GUI", lifespan=lifespan)
    @app.exception_handler(FileError)
    @app.exception_handler(AttachmentError)
    @app.exception_handler(TaskError)
    async def file_error(request, error):
        return JSONResponse(status_code=getattr(error, 'status', 400),
                            content={'detail': {'message': str(error), 'code': 'invalid_attachment' if isinstance(error, AttachmentError) else 'task_file'}})
    app.state.settings = settings
    app.state.gui_auth = GuiAuth(db, settings)
    try:
        origin = external_origin(settings.notification_external_url)
    except ValueError:
        # A malformed link must not take down the task manager or become a trusted Origin.
        origin = ""
    app.state.notices = Notifications(db, settings, app.state.gui_auth, ntfy_targets(settings.notification_ntfy_targets),
                                      origin)
    app.middleware("http")(guard)
    app.include_router(gui_auth_router)
    app.include_router(notification_router)
    app.state.completion_validation = completion.validation_capability()
    app.state.manager = TaskManager(settings, db, runner, app_server)
    if app.state.manager.uses_app_server:
        app.state.notices.probe = lambda: app.state.manager.read_limits("notification_check")
    repositories = allowed_repositories(settings.notification_github_repos)
    if repositories:
        app.state.notices.pull_requests = PullRequests(db, repositories, app.state.notices.clock)
    app.state.catalog = ModelCatalog(settings.codex_bin)
    app.state.cli_updates = CLIUpdates(db, settings.codex_bin, settings.backend)
    app.include_router(router)
    app.include_router(file_router)
    app.include_router(autopilot_router)
    app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
