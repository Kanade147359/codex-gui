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
from .routes import router
from .file_routes import router as file_router
from .attachments import AttachmentError
from .task_files import FileError
from .autopilot.routes import router as autopilot_router
from . import completion, ssh_agent
from .task_manager import TaskError, TaskManager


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
    settings.ensure_dirs()
    db = Database(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.manager.recover()
        app.state.manager.scheduler.start()
        diagnostics = None
        if ssh_agent.diagnostics_enabled():
            # Background: ssh -T may take seconds and must not delay startup.
            repos = list(dict.fromkeys([str(Path.cwd()), *db.recent_repos(5)]))
            diagnostics = asyncio.create_task(
                ssh_agent.log_diagnostics(repos, github_test=ssh_agent.github_test_enabled()))
        updates = asyncio.create_task(app.state.cli_updates.run())
        try:
            yield
        finally:
            updates.cancel()
            await asyncio.gather(updates, return_exceptions=True)
            await app.state.cli_updates.stop()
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
    app.state.completion_validation = completion.validation_capability()
    app.state.manager = TaskManager(settings, db, runner, app_server)
    app.state.catalog = ModelCatalog(settings.codex_bin)
    app.state.cli_updates = CLIUpdates(db, settings.codex_bin)
    app.include_router(router)
    app.include_router(file_router)
    app.include_router(autopilot_router)
    app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
