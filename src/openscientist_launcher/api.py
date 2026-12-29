"""Fourteen JSON endpoints over a unix socket; foreign containers answer a uniform 404."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import TypeVar

import anyio
import anyio.to_thread
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from openscientist_launcher.backend import (
    LONG_CALL_THREADS,
    Created,
    Entry,
    ExecOutcome,
    Health,
    State,
    Stats,
    WaitOutcome,
    make_backend,
)
from openscientist_launcher.catalog import CATALOG_BY_KEY
from openscientist_launcher.config import LauncherConfig
from openscientist_launcher.datasets import (
    MEASURE_THREADS,
    Measure,
    measure_source,
    source_keys,
)
from openscientist_launcher.downloads import Catalog, unavailable_catalog
from openscientist_launcher.errors import (
    ApiError,
    bad_request,
    catalog_unavailable,
    dataset_source_unavailable,
    not_found,
)
from openscientist_launcher.validation import (
    ValidationError,
    validate_agent_request,
    validate_exec_request,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_STOP_TIMEOUT_CAP_SECONDS = 60
_STOP_TIMEOUT_DEFAULT_SECONDS = 10
_STORAGE_SAMPLE_SECONDS = 1.0
_DOWNLOAD_SAMPLE_SECONDS = 1.0


class Server:
    """Validates each request, then hands it to the configured backend."""

    def __init__(self, cfg: LauncherConfig) -> None:
        self.cfg = cfg
        self.backend = make_backend(cfg)

    def create_agent(self, body: object) -> Created:
        return self.backend.create_agent(_validated(lambda: validate_agent_request(body, self.cfg)))

    def run_exec(self, body: object) -> ExecOutcome:
        return self.backend.run_exec(_validated(lambda: validate_exec_request(body, self.cfg)))

    def inspect(self, ref: str) -> State:
        return self.backend.inspect(ref)

    def stop(self, ref: str, raw_body: bytes) -> dict[str, object]:
        timeout = _wait_timeout(
            _parse_json(raw_body),
            default=_STOP_TIMEOUT_DEFAULT_SECONDS,
            cap=_STOP_TIMEOUT_CAP_SECONDS,
        )
        self.backend.stop(ref, timeout)
        return {}

    def remove(self, ref: str) -> dict[str, object]:
        self.backend.remove(ref)
        return {}

    def logs(self, ref: str) -> dict[str, object]:
        return {"logs": self.backend.logs(ref)}

    def wait(self, ref: str, raw_body: bytes) -> WaitOutcome:
        timeout = _wait_timeout(_parse_json(raw_body), default=None, cap=None)
        return self.backend.wait(ref, timeout)

    def stats(self, ref: str) -> Stats:
        return self.backend.stats(ref)

    def list(self, labels: list[str]) -> list[Entry]:
        return self.backend.list(labels)

    def health(self) -> Health:
        return self.backend.health()

    def dataset_sources(self) -> dict[str, object]:
        root = self.cfg.datasets_root
        if root is None:
            return {"configured": False, "keys": []}
        try:
            return {"configured": True, "keys": source_keys(root)}
        except OSError as exc:
            raise dataset_source_unavailable(exc) from exc

    def measure_dataset(self, key: str) -> Measure:
        root = self.cfg.datasets_root
        if root is None:
            raise not_found()
        try:
            measure = measure_source(root, key)
        except OSError as exc:
            raise dataset_source_unavailable(exc) from exc
        if measure is None:
            raise not_found()
        return measure

    def dataset_catalog(self) -> Catalog:
        downloads = self.backend.downloads
        if downloads is None:
            return unavailable_catalog(self.cfg.max_lifetime_seconds)
        return downloads.catalog()

    def download_dataset(self, key: str) -> dict[str, object]:
        downloads = self.backend.downloads
        if key not in CATALOG_BY_KEY:
            raise not_found()
        if downloads is None:
            raise catalog_unavailable()
        downloads.start(key)
        return {"state": "downloading"}

    def monitor_downloads(self) -> None:
        if self.backend.downloads is not None:
            self.backend.downloads.monitor()

    def discard_downloads(self) -> None:
        if self.backend.downloads is not None:
            self.backend.downloads.discard()

    def enforce_storage_reserve(self) -> None:
        self.backend.enforce_storage_reserve()

    def close(self) -> None:
        self.backend.close()


def _validated(fn: Callable[[], _T]) -> _T:
    try:
        return fn()
    except ValidationError as exc:
        raise bad_request(str(exc)) from exc


def _wait_timeout(body: object, *, default: int | None, cap: int | None) -> int:
    value = body.get("timeout_seconds") if isinstance(body, dict) else None
    if value is None:
        if default is None:
            raise bad_request("timeout_seconds is required")
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise bad_request("timeout_seconds must be a positive integer")
    if cap is not None and value > cap:
        raise bad_request(f"timeout_seconds must be at most {cap}")
    timeout: int = value
    return timeout


def _parse_json(raw: bytes) -> object:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise bad_request("the request body is not valid JSON") from exc


async def _json_body(request: Request) -> object:
    return _parse_json(await request.body())


async def _api_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ApiError):
        raise exc
    return JSONResponse(status_code=exc.status, content={"error": f"{exc.code}: {exc.message}"})


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    # A path no route matches is a not-found, like every other miss.
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    return JSONResponse(status_code=exc.status_code, content={"error": f"not_found: {exc.detail}"})


async def _internal(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled launcher error on %s", request.url.path)
    return JSONResponse(
        status_code=500, content={"error": "internal: the launcher hit an unexpected error"}
    )


def create_app(cfg: LauncherConfig) -> Starlette:
    server = Server(cfg)
    # Executor runs and waits block until a container exits, so they get their
    # own limiter and never leave health, list or stop without a thread.
    long_calls = anyio.CapacityLimiter(LONG_CALL_THREADS)
    # Walking a large dataset takes minutes, so walks queue among themselves.
    measures = anyio.CapacityLimiter(MEASURE_THREADS)

    async def blocking(fn: Callable[..., _T], *args: object) -> _T:
        return await anyio.to_thread.run_sync(partial(fn, *args))

    async def long_blocking(fn: Callable[..., _T], *args: object) -> _T:
        return await anyio.to_thread.run_sync(partial(fn, *args), limiter=long_calls)

    async def monitor_storage() -> None:
        while True:
            try:
                await blocking(server.enforce_storage_reserve)
            except Exception:
                logger.exception("Cannot enforce the jobs filesystem reserve")
            await anyio.sleep(_STORAGE_SAMPLE_SECONDS)

    async def monitor_downloads() -> None:
        while True:
            try:
                await blocking(server.monitor_downloads)
            except Exception:
                logger.exception("Cannot check the catalog downloads")
            await anyio.sleep(_DOWNLOAD_SAMPLE_SECONDS)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            await blocking(server.discard_downloads)
        except Exception:
            logger.exception("Cannot discard the downloads a previous launcher left")
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(monitor_storage)
            tasks.start_soon(monitor_downloads)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
        server.close()

    async def agent_create(request: Request) -> JSONResponse:
        body = await _json_body(request)
        return JSONResponse(await blocking(server.create_agent, body))

    async def exec_run(request: Request) -> JSONResponse:
        body = await _json_body(request)
        return JSONResponse(await long_blocking(server.run_exec, body))

    async def list_containers(request: Request) -> JSONResponse:
        labels = request.query_params.getlist("label")
        return JSONResponse(await blocking(server.list, labels))

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.health))

    async def inspect_container(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.inspect, request.path_params["ref"]))

    async def stop_container(request: Request) -> JSONResponse:
        raw = await request.body()
        return JSONResponse(await blocking(server.stop, request.path_params["ref"], raw))

    async def remove_container(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.remove, request.path_params["ref"]))

    async def wait_container(request: Request) -> JSONResponse:
        raw = await request.body()
        return JSONResponse(await long_blocking(server.wait, request.path_params["ref"], raw))

    async def logs_container(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.logs, request.path_params["ref"]))

    async def stats_container(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.stats, request.path_params["ref"]))

    async def dataset_sources(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.dataset_sources))

    async def measure_dataset(request: Request) -> JSONResponse:
        measure = partial(server.measure_dataset, request.path_params["key"])
        return JSONResponse(await anyio.to_thread.run_sync(measure, limiter=measures))

    async def dataset_catalog(request: Request) -> JSONResponse:
        return JSONResponse(await blocking(server.dataset_catalog))

    async def download_dataset(request: Request) -> JSONResponse:
        started = await blocking(server.download_dataset, request.path_params["key"])
        return JSONResponse(started, status_code=202)

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/v1/containers/agent", agent_create, methods=["POST"]),
            Route("/v1/exec", exec_run, methods=["POST"]),
            Route("/v1/containers", list_containers, methods=["GET"]),
            Route("/v1/health", health, methods=["GET"]),
            Route("/v1/containers/{ref}", inspect_container, methods=["GET"]),
            Route("/v1/containers/{ref}/stop", stop_container, methods=["POST"]),
            Route("/v1/containers/{ref}/remove", remove_container, methods=["POST"]),
            Route("/v1/containers/{ref}/wait", wait_container, methods=["POST"]),
            Route("/v1/containers/{ref}/logs", logs_container, methods=["GET"]),
            Route("/v1/containers/{ref}/stats", stats_container, methods=["GET"]),
            Route("/v1/datasets/sources", dataset_sources, methods=["GET"]),
            Route("/v1/datasets/sources/{key}", measure_dataset, methods=["GET"]),
            Route("/v1/datasets/catalog", dataset_catalog, methods=["GET"]),
            Route("/v1/datasets/catalog/{key}/download", download_dataset, methods=["POST"]),
        ],
        exception_handlers={
            ApiError: _api_error,
            StarletteHTTPException: _http_error,
            Exception: _internal,
        },
    )
    return app
