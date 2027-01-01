"""
NiceGUI web interface for OpenScientist.

Provides web UI for job submission, monitoring, and results viewing. The
package's ``__main__`` starts it, so ``python -m openscientist.web_app`` loads
this module once, under the name the pages import it by.
"""

import asyncio
import importlib
import logging
import mimetypes
import os
import secrets
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import cache
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from nicegui import app, core, ui
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.middleware import Middleware

from openscientist.container_manager import get_container_manager
from openscientist.database.login_guard import (
    DATABASE_SECRETS,
    database_login_problem,
    leaked_database_secrets,
)
from openscientist.database.models import Job
from openscientist.database.rls import APP_ROLE, tables_without_enforced_rls
from openscientist.exceptions import MissingImageError
from openscientist.job_manager import JobManager
from openscientist.listener import ListenerBindError
from openscientist.security import (
    register_scanner_block_middleware,
    register_security_headers_middleware,
)
from openscientist.settings import Settings, dev_mode_problems, get_settings
from openscientist.upload_limits import UploadLimitsMiddleware
from openscientist.version import get_version_string
from openscientist.webapp_components.components.badges import register_badge_head_html
from openscientist.webapp_components.components.common import (
    _inject_density_styles,
    _inject_thinking_status_styles,
    place_toasts_below_header,
    render_not_found_state,
    render_page_title,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.socket_transport import DisconnectedSessionMiddleware

_PACKAGE_DIR = Path(__file__).parent.parent
# Path to assets directory (favicon, icons, etc.)
ASSETS_DIR = _PACKAGE_DIR / "assets"
# Pinned Swagger UI and ReDoc bundles, served same-origin by the docs pages.
DOCS_ASSETS_DIR = _PACKAGE_DIR / "docs_assets"
# Pinned Font Awesome Free 7.3.1 solid stylesheets and webfonts, served
# same-origin for the file type icons and the icons the agent writes.
FA_ASSETS_DIR = _PACKAGE_DIR / "fa_assets"
# Path to built-in skills directory at project root
BUILTIN_SKILLS_DIR = _PACKAGE_DIR.parent.parent / "skills"
JOBS_DIR_ENV = "OPENSCIENTIST_JOBS_DIR"


@cache
def _patch_nicegui_timer() -> None:
    """Tolerate a deleted parent slot when a timer's loop reads its context."""
    # The base timer guards only the callback, not `with self._get_context():` in timer.py.
    from contextlib import nullcontext

    from nicegui.elements.timer import Timer as _NiceGUITimer

    _orig = _NiceGUITimer._get_context

    def _safe_get_context(self):  # type: ignore[no-untyped-def]
        try:
            return _orig(self)
        except RuntimeError:
            self.deactivate()
            return nullcontext()

    _NiceGUITimer._get_context = _safe_get_context  # type: ignore[method-assign]


def _replace_nicegui_500() -> None:
    """The internal app's 500 page without the exception text, the traceback going to the log."""
    from nicegui.client import Client
    from nicegui.error import error_content
    from nicegui.page import page

    async def _page_500(request: Request, exception: Exception) -> Response:
        logger.error("Unhandled page exception", exc_info=exception)
        if not request.scope.get("nicegui_page_path"):
            raise exception
        with Client(page(""), request=request) as client:
            render_page_title("Server error")
            error_content(500)
        return client.build_response(request, 500)

    # Captured into the middleware stack at build time, so this must run before the first request.
    app.add_exception_handler(Exception, _page_500)


def _replace_nicegui_404() -> None:
    """The internal app's 404 page in the site's own style, with a way back."""
    from nicegui.client import Client
    from nicegui.page import page

    from openscientist.auth.middleware import load_signed_in_user

    nicegui_404 = cast(
        Callable[[Request, Exception], Awaitable[Response]], app.exception_handlers[404]
    )

    async def _page_404(request: Request, exception: Exception) -> Response:
        # NiceGUI's mount leaves itself as the endpoint when no route matched.
        endpoint = request.scope.get("endpoint")
        raised_by_route = endpoint not in (None, app) and not request.scope.get("nicegui_page_path")
        # NiceGUI answers a route's or static file's own 404 with JSON, and
        # serves its root page, when one is set, from this handler.
        if raised_by_route or core.root is not None:
            return await nicegui_404(request, exception)
        logger.warning("%s not found", request.url)
        with Client(page(""), request=request) as client:
            signed_in = await load_signed_in_user()
            if signed_in:
                render_navigator()
            render_not_found_state(
                title="Page not found",
                message="There is no page at this address.",
                back_label="Back to Jobs" if signed_in else "Go to Sign In",
                back_url="/jobs" if signed_in else "/login",
            )
        return client.build_response(request, 404)

    app.add_exception_handler(404, _page_404)


def _configure_nicegui_app() -> None:
    """The NiceGUI app's own patches, error pages and middleware, set up before it starts."""
    _patch_nicegui_timer()
    _replace_nicegui_500()
    _replace_nicegui_404()
    app.add_middleware(DisconnectedSessionMiddleware)


logger = logging.getLogger(__name__)


def _validate_settings() -> str | None:
    """The configuration error that keeps the web app from starting, if any.

    The admin URL is checked here and not in the settings model, because agent
    containers load the same settings without it.
    """
    try:
        from openscientist.settings import get_settings

        get_settings().database.required_admin_database_url()
    except Exception as e:
        return str(e)
    return None


# Validate settings at import time (but don't fail yet - defer to main())
_settings_error = _validate_settings()
if _settings_error is None:
    STORAGE_SECRET = get_settings().auth.storage_secret
else:
    # The error mode has no settings to derive a secret from, so it signs storage per process.
    STORAGE_SECRET = secrets.token_hex(32)


def _require_valid_secret_key() -> None:
    """Exit when the master secret is missing, the published placeholder, or too short."""
    try:
        get_settings()
    except ValidationError as error:
        logger.error("Refusing to start: %s", error)
        raise SystemExit(1) from error


def _restrict_socket_io_origins() -> None:
    """Socket.io handshakes come only from the app's own origin."""
    parts = urlsplit(get_settings().base_url)
    allowed = f"{parts.scheme}://{parts.netloc}"
    core.sio.eio.cors_allowed_origins = lambda requested, _environ: requested == allowed


def _render_config_error_page() -> None:
    """The generic configuration-error page, answered with status 500.

    Only a generic error is shown, and the details go to the server log."""
    ui.context.client.status_code = 500

    with ui.column().classes("absolute-center items-center gap-6 max-w-lg p-8"):
        # Error icon
        ui.icon("error", size="80px", color="red")

        # Title
        render_page_title("Server Error", visible=True).classes("text-red-600")

        # Generic message - no internal details exposed
        ui.markdown(
            "_The server encountered a configuration error and cannot process requests._"
        ).classes("text-gray-600 text-center")

        ui.separator().classes("w-full")

        # Instructions card
        with ui.card().classes("w-full bg-blue-50 border-l-4 border-l-blue-500"):
            ui.label("What to do").classes("font-bold text-blue-800 mb-2")
            ui.markdown(
                """
Please contact your **system administrator** to resolve this issue.

Administrators can find detailed error information in the server logs.
                """
            ).classes("text-blue-700")

        # HTTP 500 indicator
        ui.label("HTTP 500 - Internal Server Error").classes("text-gray-400 text-sm mt-4")


def _create_config_error_page(error_message: str) -> None:
    """Serve the configuration-error page on every route.

    This page is shown when required configuration keys are missing.
    For security, only a generic error is shown to users - full details
    are logged server-side for administrators.
    """
    # Log full error details server-side for administrators
    logger.error("Server configuration error (details hidden from UI): %s", error_message)

    # Registered before the catch-all page, which would otherwise answer /health.
    @app.get("/health")
    def health_check() -> Response:
        return Response(
            content='{"status": "error", "message": "Server error"}',
            status_code=500,
            media_type="application/json",
        )

    @ui.page("/")
    @ui.page("/{path:path}")
    def config_error_page(_path: str = "") -> None:
        """Display generic server error with 500 status."""
        _render_config_error_page()


class _AppState:
    """Module-level singleton holding mutable app state (avoids bare globals)."""

    def __init__(self) -> None:
        self.job_manager: JobManager | None = None
        self.jobs_dir: Path = Path("jobs")
        self.app_configured: bool = False
        self.host_app: FastAPI | None = None


_state = _AppState()


def _register_oauth_routes() -> None:
    """Register OAuth authentication routes with the mounted NiceGUI app."""
    try:
        from openscientist.auth.fastapi_routes import router as auth_router

        app.include_router(auth_router)
        logger.info("OAuth authentication routes registered")
    except Exception as e:
        logger.warning("Failed to register OAuth routes: %s", e)


def _register_api_routes(host_app: FastAPI) -> None:
    """Register REST API routes with the host FastAPI app."""
    try:
        from openscientist.api import api_router
        from openscientist.api.errors import register_database_error_handlers

        host_app.include_router(api_router)
        register_database_error_handlers(host_app)
        logger.info("REST API routes registered at /api/v1")
    except Exception as e:
        logger.warning("Failed to register API routes: %s", e)


def _register_share_routes() -> None:
    """Register web share routes for session-based job sharing."""
    try:
        from openscientist.webapp_components.share_routes import router as share_router

        app.include_router(share_router)
        logger.info("Share routes registered at /web/shares")
    except Exception as e:
        logger.warning("Failed to register share routes: %s", e)


def _register_download_routes() -> None:
    """Register the session-authenticated artifact download route."""
    try:
        from openscientist.webapp_components.artifact_routes import router as download_router

        app.include_router(download_router)
        logger.info("Artifact download route registered at /web/jobs")
    except Exception as e:
        logger.warning("Failed to register artifact download routes: %s", e)


def _register_review_routes() -> None:
    """Register review token routes on the NiceGUI app."""
    try:
        from openscientist.auth.fastapi_routes import (
            redeem_review_token,
            review_confirmation_page,
        )

        app.add_api_route(
            "/review/{token}",
            review_confirmation_page,
            methods=["GET"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/review/{token}",
            redeem_review_token,
            methods=["POST"],
            include_in_schema=False,
        )
        logger.info("Review token route registered at /review/{token}")
    except Exception as e:
        logger.warning("Failed to register review routes: %s", e)


# Configure OpenAPI metadata
_APP_TITLE = "OpenScientist API"
_APP_VERSION = "1.0.0"
_APP_DESCRIPTION = "REST API for Scientific Hypothesis Agent for Novel Discovery"


# The docs pages render the vendored bundles and, for ReDoc, spawn a Web
# Worker from a blob: URL, so they carry their own CSP that adds worker-src
# blob: to the app's self-only policy. The security-headers middleware
# leaves responses that already set a CSP untouched.
_DOCS_CSP = (
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'"
)


def _docs_page(page: HTMLResponse) -> HTMLResponse:
    """``page`` of FastAPI, which declares no language, under the docs' own CSP."""
    content = bytes(page.body).replace(b"<html>", b'<html lang="en">', 1)
    return HTMLResponse(content, headers={"content-security-policy": _DOCS_CSP})


def _register_openapi_docs(host_app: FastAPI) -> None:
    """Register OpenAPI documentation routes (Swagger UI and ReDoc).

    NiceGUI disables FastAPI's built-in docs, so we add them manually. The
    Swagger/ReDoc bundles are served same-origin (no CDN) so the pages load
    under the app's self-only CSP and work air-gapped.
    """
    host_app.mount("/docs-assets", StaticFiles(directory=str(DOCS_ASSETS_DIR)))

    @host_app.get("/api-docs", include_in_schema=False)
    async def swagger_ui_html() -> HTMLResponse:
        """Swagger UI documentation."""
        return _docs_page(
            get_swagger_ui_html(
                openapi_url="/openapi.json",
                title=f"{host_app.title} - Swagger UI",
                swagger_js_url="/docs-assets/swagger-ui-bundle.js",
                swagger_css_url="/docs-assets/swagger-ui.css",
                swagger_favicon_url="/assets/favicon-32.png",
            )
        )

    @host_app.get("/api-redoc", include_in_schema=False)
    async def redoc_html() -> HTMLResponse:
        """ReDoc documentation."""
        return _docs_page(
            get_redoc_html(
                openapi_url="/openapi.json",
                title=f"{host_app.title} - ReDoc",
                redoc_js_url="/docs-assets/redoc.standalone.js",
                redoc_favicon_url="/assets/favicon-32.png",
                with_google_fonts=False,
            )
        )

    @host_app.get("/openapi.json", include_in_schema=False)
    async def openapi_json() -> JSONResponse:
        """OpenAPI schema as JSON, filtered to only include /api/v1/* paths."""
        schema = host_app.openapi()
        # Filter to only include API paths
        filtered_paths = {
            path: ops for path, ops in schema.get("paths", {}).items() if path.startswith("/api/")
        }
        filtered_schema = {**schema, "paths": filtered_paths}
        return JSONResponse(filtered_schema)

    logger.info("OpenAPI documentation registered at /api-docs and /api-redoc")


def _register_health_endpoint(host_app: FastAPI) -> None:
    """Register a lightweight health endpoint for container checks."""

    @host_app.get("/health", include_in_schema=False)
    def health_check() -> JSONResponse:
        # Return JSON without touching NiceGUI storage to avoid reload churn.
        return JSONResponse({"status": "ok"})


def _register_robots_txt(host_app: FastAPI) -> None:
    """Serve robots.txt that disallows all crawlers."""

    @host_app.get("/robots.txt", include_in_schema=False)
    def robots_txt() -> Response:
        return Response(
            content="User-agent: *\nDisallow: /\n",
            media_type="text/plain",
        )


def _register_apple_touch_icon_redirect(host_app: FastAPI) -> None:
    """Redirect root-level apple-touch-icon requests to /assets/."""

    @host_app.get("/apple-touch-icon.png", include_in_schema=False)
    @host_app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def apple_touch_icon() -> RedirectResponse:
        return RedirectResponse("/assets/apple-touch-icon.png", status_code=301)


def _new_job_manager(jobs_dir: Path) -> JobManager:
    return JobManager(jobs_dir=jobs_dir)


def get_job_manager() -> JobManager:
    """
    Get the global job manager instance, initializing if needed.

    This handles cases where the module is reloaded (e.g., in dev mode with --reload)
    and the global variable is reset.

    Returns:
        The global JobManager instance.
    """
    if _state.job_manager is None:
        logger.warning("Job manager was None, initializing now (likely due to module reload)")
        _state.job_manager = _new_job_manager(_state.jobs_dir)
    return _state.job_manager


#: Mapped tables that hold no per-user rows, so no RLS policy guards them.
# The admin settings hold deployment-wide policy, not per-user rows.
_TABLES_WITHOUT_RLS = frozenset(
    {"pubmed_articles", "pubmed_corpus_meta", "admin_settings", "admin_setting_changes"}
)


class RlsNotEnforcedError(RuntimeError):
    """A table that holds per-user rows is missing, or its RLS is not both
    enabled and forced, so the web would serve rows past their policies."""


async def _verify_db_connection_and_rls(engine: AsyncEngine) -> None:
    """Verify the database connection and the RLS configuration.

    A database that cannot be reached only logs, so the web still starts and
    shows its outage page. A reachable database whose RLS is not enforced, on a
    table that holds per-user rows or through an app role that bypasses it,
    raises ``RlsNotEnforcedError``, which stops the web from starting.

    Raises:
        RlsNotEnforcedError: RLS is not enforced on a table or by the app role.
    """
    from sqlalchemy import text

    protected = frozenset(Job.metadata.tables) - _TABLES_WITHOUT_RLS
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            logger.info("Database connection verified")
            unprotected = await tables_without_enforced_rls(conn, protected)
            role = (
                await conn.execute(
                    text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :role"),
                    {"role": APP_ROLE},
                )
            ).first()
    except Exception as e:
        logger.error("Database connection failed: %s", e)
        logger.warning("Application will continue but database features may not work")
        return

    problems = []
    if unprotected:
        problems.append(f"RLS is not enabled and forced on {', '.join(unprotected)}")
    if role is None:
        problems.append(f"the '{APP_ROLE}' role does not exist")
    elif role.rolsuper:
        problems.append(f"the '{APP_ROLE}' role is a SUPERUSER, which bypasses every policy")
    elif role.rolbypassrls:
        problems.append(f"the '{APP_ROLE}' role has BYPASSRLS, which bypasses every policy")
    if problems:
        raise RlsNotEnforcedError(
            f"{'; '.join(problems)}. Run 'alembic upgrade head' as the owner, or restore "
            "the RLS configuration, before starting the web."
        )
    logger.info(
        "RLS CHECK: all %d tables with per-user rows have RLS enabled and forced, and "
        "the %s role enforces it",
        len(protected),
        APP_ROLE,
    )


# The default K-Dense source's repository name before its upstream rename.
_RENAMED_SKILLS_URL = "https://github.com/K-Dense-AI/claude-scientific-skills"


async def _ensure_default_skill_sources() -> None:
    """Ensure default skill sources exist in the database."""
    from sqlalchemy import select

    from openscientist.database.models import SkillSource
    from openscientist.database.session import get_admin_session

    default_sources = [
        {
            "source_type": "github",
            "name": "Claude Scientific Skills",
            "url": "https://github.com/K-Dense-AI/scientific-agent-skills",
            "branch": "main",
            "skills_path": "skills",
            "is_enabled": True,
        },
        {
            "source_type": "local",
            "name": "OpenScientist Built-in Skills",
            "path": str(BUILTIN_SKILLS_DIR),
            "is_enabled": True,
        },
    ]

    try:
        async with get_admin_session() as session:
            for source_data in default_sources:
                stmt = select(SkillSource).where(SkillSource.name == source_data["name"])
                result = await session.execute(stmt)
                existing = result.scalar_one_or_none()

                if not existing:
                    source = SkillSource(**source_data)
                    session.add(source)
                    logger.info("Added default skill source: %s", source_data["name"])
                else:
                    new_path = source_data.get("path")
                    if isinstance(new_path, str) and existing.path != new_path:
                        existing.path = new_path
                    if (
                        existing.source_type == "github"
                        and existing.url in (source_data.get("url"), _RENAMED_SKILLS_URL)
                        and existing.branch == source_data.get("branch")
                        and existing.skills_path == "scientific-skills"
                    ):
                        existing.url = str(source_data["url"])
                        existing.skills_path = str(source_data["skills_path"])
                        existing.last_commit_sha = None

            await session.commit()
    except Exception as e:
        logger.warning("Failed to seed default skill sources: %s", e)


def _missing_container_images() -> list[str] | None:
    """The agent and executor images the launcher lacks, or None when the
    launcher cannot be asked."""
    manager = get_container_manager()
    if not manager.is_available():
        return None
    container = get_settings().container
    return [
        image
        for image in (container.agent_image, container.executor_image)
        if not manager.check_image_available(image)
    ]


async def _check_container_images() -> None:
    """Name at startup each image a job would need and the launcher lacks. The
    launcher's socket blocks, so the check runs off the event loop."""
    try:
        missing = await asyncio.to_thread(_missing_container_images)
    except Exception as e:
        logger.warning("Could not check the container images: %s", e)
        return
    if missing is None:
        logger.warning("The launcher is not reachable, so the container images were not checked")
    elif missing:
        logger.error(
            "%s Jobs and chat turns fail until the images are built.",
            " ".join(str(MissingImageError(image)) for image in missing),
        )
    else:
        logger.info("Container images present")


async def _start_background_tasks(engine: AsyncEngine) -> None:
    """Start background tasks after database verification."""
    await _verify_db_connection_and_rls(engine)
    from openscientist.admin_settings import seed_admin_settings

    await seed_admin_settings()
    await _ensure_default_skill_sources()
    await _check_container_images()

    # Start skill sync scheduler
    try:
        from openscientist.skill_scheduler import start_skill_scheduler

        await start_skill_scheduler()
        logger.info("Skill sync scheduler started")
    except Exception as e:
        logger.warning("Failed to start skill sync scheduler: %s", e)

    # Start the LLM key-replacement proxy. Agent jobs need it and the execution
    # broker, so a port that cannot be bound stops the web from starting.
    try:
        from openscientist.llm_proxy import start_llm_proxy

        await start_llm_proxy()
    except ListenerBindError:
        raise
    except Exception as e:
        logger.warning("Failed to start LLM proxy: %s", e)

    # Start the execution broker
    try:
        from openscientist.exec_broker import start_exec_broker

        await start_exec_broker()
        logger.info("Execution broker started")
    except ListenerBindError:
        raise
    except Exception as e:
        logger.warning("Failed to start execution broker: %s", e)

    # Drop database logins and run homes that agent containers left behind, and
    # harness homes past runs left in job directories. The first run follows
    # JobManager's startup cleanup of stale containers.
    from openscientist.async_tasks import create_background_task
    from openscientist.dataset_downloads import resume_downloads
    from openscientist.job_container.db_login import run_agent_login_reaper
    from openscientist.job_manager import run_budget_queue_recheck

    create_background_task(
        run_agent_login_reaper(_state.jobs_dir), name="agent-login-reaper", logger=logger
    )

    # The queue is picked on a slot freeing alone, so a project limit holding a
    # job back would otherwise wait for a slot free that may never come.
    create_background_task(
        run_budget_queue_recheck(get_job_manager()),
        name="budget-queue-recheck",
        logger=logger,
    )

    create_background_task(resume_downloads(), name="dataset-download-resume", logger=logger)


def _initialize_job_manager_runtime(jobs_dir: Path) -> None:
    if _state.job_manager is not None:
        return
    _state.job_manager = _new_job_manager(jobs_dir)
    # Recovery waits out a database that is still down, so startup does not.
    threading.Thread(
        target=_state.job_manager.recover_after_restart, name="job-recovery", daemon=True
    ).start()


def _register_nicegui_static_files() -> None:
    """Register the static assets on the mounted NiceGUI app. Job files are
    not static, since only users who may see the job get them, through
    ``artifact_routes``."""
    try:
        app.add_static_files("/assets", str(ASSETS_DIR))
    except (RuntimeError, ValueError) as e:
        logger.debug("Static files already registered for /assets: %s", e)


def _jobs_dir_from_env(default: Path = Path("jobs")) -> Path:
    return Path(os.getenv(JOBS_DIR_ENV, str(default)))


def _create_lifespan() -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(_host_app: FastAPI) -> AsyncIterator[None]:
        try:
            from openscientist.database.engine import get_engine

            engine = get_engine()
            await _start_background_tasks(engine)
        except (ListenerBindError, RlsNotEnforcedError):
            raise
        except Exception as e:
            logger.error("Failed to initialize database: %s", e)
            logger.warning("Application will continue but database features may not work")
        yield

    return lifespan


def _register_pwa_metadata() -> None:
    """Register Progressive Web App metadata globally for all pages.

    Adds Apple iOS web-app tags, theme color, icon links, and manifest link
    so that every page (including the login page) gets proper PWA support.
    """
    ui.add_head_html(
        "<!-- PWA & iOS Web App -->\n"
        '<meta name="apple-mobile-web-app-capable" content="yes">\n'
        '<meta name="apple-mobile-web-app-status-bar-style" content="default">\n'
        '<meta name="apple-mobile-web-app-title" content="OpenScientist">\n'
        '<meta name="mobile-web-app-capable" content="yes">\n'
        '<meta name="theme-color" content="#0891b2">\n'
        '<meta name="theme-color" content="#0c4a6e" media="(prefers-color-scheme: dark)">\n'
        '<link rel="apple-touch-icon" sizes="180x180" href="/assets/apple-touch-icon.png">\n'
        '<link rel="icon" type="image/png" sizes="32x32" href="/assets/favicon-32.png">\n'
        '<link rel="icon" type="image/png" sizes="16x16" href="/assets/favicon-16.png">\n'
        '<link rel="manifest" href="/assets/manifest.json">',
        shared=True,
    )


def _configure_host_app(host_app: FastAPI, jobs_dir: Path) -> None:
    """Configure middleware, routes, and mounted NiceGUI app before startup."""
    if _state.app_configured:
        return

    # Middleware and routes must be registered before startup. The scanner
    # middleware stays outermost so probe 404s carry no app headers.
    _configure_nicegui_app()
    host_app.add_middleware(UploadLimitsMiddleware, include_nicegui=False)
    # Keep receive exceptions inside NiceGUI's task-group middleware.
    app.user_middleware.append(Middleware(UploadLimitsMiddleware))
    register_security_headers_middleware(host_app)
    register_scanner_block_middleware(host_app)
    _register_openapi_docs(host_app)
    # The job page loads the vendored Font Awesome stylesheets and webfonts
    # same-origin, the way the docs pages load their bundles.
    # The web image has no /etc/mime.types, and Python's built-in map lacks these.
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("font/woff", ".woff")
    host_app.mount("/fa", StaticFiles(directory=str(FA_ASSETS_DIR)))
    _register_health_endpoint(host_app)
    _register_robots_txt(host_app)
    _register_apple_touch_icon_redirect(host_app)
    _register_api_routes(host_app)
    _register_oauth_routes()
    _register_share_routes()
    _register_download_routes()
    _register_review_routes()

    _initialize_job_manager_runtime(jobs_dir)

    # Import page modules so @ui.page decorators are registered.
    importlib.import_module("openscientist.webapp_components.pages")
    _register_nicegui_static_files()
    _register_pwa_metadata()
    register_badge_head_html()
    _inject_density_styles()
    _inject_thinking_status_styles()
    place_toasts_below_header()

    _restrict_socket_io_origins()

    # The session cookie carries no login, but it must never travel over plain
    # HTTP, so Secure follows the deployment URL.
    ui.run_with(
        host_app,
        mount_path="/",
        title="OpenScientist",
        viewport="width=device-width, initial-scale=1, viewport-fit=cover",
        language="en-US",
        favicon=ASSETS_DIR / "favicon.ico",
        storage_secret=STORAGE_SECRET,
        session_middleware_kwargs={
            "https_only": get_settings().auth.app_url.startswith("https"),
            "same_site": "lax",
        },
    )

    _state.app_configured = True
    logger.info("Web app initialized with jobs_dir=%s", jobs_dir)


def create_app(jobs_dir: Path | None = None) -> FastAPI:
    """Create a host FastAPI app and mount NiceGUI at root."""
    _require_valid_secret_key()
    resolved_jobs_dir = Path(jobs_dir) if jobs_dir is not None else _jobs_dir_from_env()

    if _state.host_app is not None:
        if _state.jobs_dir != resolved_jobs_dir:
            logger.warning(
                "create_app called with jobs_dir=%s after initialization; using existing jobs_dir=%s",
                resolved_jobs_dir,
                _state.jobs_dir,
            )
        return _state.host_app

    _state.jobs_dir = resolved_jobs_dir
    host_app = FastAPI(
        title=_APP_TITLE,
        version=_APP_VERSION,
        description=_APP_DESCRIPTION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_create_lifespan(),
    )
    _configure_host_app(host_app, resolved_jobs_dir)
    _state.host_app = host_app
    return host_app


def _refuse_unsafe_database_login(database_url: str) -> None:
    """Exit when the web would hold more database rights than openscientist_web."""
    problems = [
        f"{name} reached the web's environment. Move it from .env to {DATABASE_SECRETS[name]}."
        for name in leaked_database_secrets(os.environ)
    ]
    try:
        problem = asyncio.run(database_login_problem(database_url))
    except (OSError, SQLAlchemyError) as error:
        logger.warning("Could not check the database login: %s", error)
        problem = None
    if problem is not None:
        problems.append(problem)
    for message in problems:
        logger.error("Refusing to start: %s", message)
    if problems:
        raise SystemExit(1)


def _refuse_unsafe_dev_mode(settings: Settings) -> None:
    """Exit when dev mode would expose the mock logins past this machine."""
    problems = dev_mode_problems(settings)
    for message in problems:
        logger.error("Refusing to start: %s", message)
    if problems:
        raise SystemExit(1)


def _configure_logging() -> None:
    """The web process root logging, with the chatty HTTP clients at warnings only."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def main(
    host: str = "0.0.0.0",
    port: int = 8080,
    jobs_dir: Path = Path("jobs"),
) -> None:
    """
    Run the web application.

    Args:
        host: Host to bind to
        port: Port to bind to
        jobs_dir: Directory for jobs
    """
    # The web process's own environment first, then .env without overriding it,
    # from the image's /app or else the working directory. Importing this module
    # leaves the environment alone, so a CLI that imports it hands compose no copy.
    if not load_dotenv("/app/.env", override=False):
        load_dotenv(".env", override=False)

    _configure_logging()

    # Log version info at startup
    logger.info("=" * 60)
    logger.info(get_version_string())
    logger.info("=" * 60)

    _require_valid_secret_key()

    # Check for configuration errors
    if _settings_error is not None:
        logger.error("Configuration error: %s", _settings_error)
        logger.info("Starting minimal error page to display configuration error in UI")

        # Create the error page and run with minimal config
        _configure_nicegui_app()
        _create_config_error_page(_settings_error)
        _restrict_socket_io_origins()

        ui.run(
            host=host,
            port=port,
            title="OpenScientist - Server Error",
            language="en-US",
            favicon=ASSETS_DIR / "favicon.ico",
            reload=False,  # No reload in error mode
            show=False,
            storage_secret=STORAGE_SECRET,
        )
        return  # Exit after running error mode

    logger.info("Settings validated successfully")

    from openscientist.settings import get_settings

    settings = get_settings()
    _refuse_unsafe_database_login(settings.database.database_url)
    _refuse_unsafe_dev_mode(settings)
    reload = settings.dev.dev_mode
    os.environ[JOBS_DIR_ENV] = str(jobs_dir)

    logger.info("Starting NiceGUI server on %s:%s (reload=%s)", host, port, reload)

    if reload:
        # Reload mode requires an import string application target. The
        # reloader watches the source tree, so job files, NiceGUI storage and
        # whatever else sits in the working directory never restart the server.
        uvicorn.run(
            "openscientist.web_app:create_app",
            host=host,
            port=port,
            reload=True,
            factory=True,
            reload_dirs=[str(_PACKAGE_DIR.resolve().parent)],
            log_level="warning",
        )
        return

    host_app = create_app(jobs_dir=jobs_dir)
    uvicorn.run(
        host_app,
        host=host,
        port=port,
        reload=False,
        log_level="warning",
    )
