"""FastAPI application: versioned, authenticated run API backed by the database."""

from __future__ import annotations

import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from typing import Callable, Iterator

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from recruitment_assistant import repository
from recruitment_assistant.auth import (
    ApiError,
    AuthenticatedUser,
    TokenVerifier,
    authenticate,
    firebase_token_verifier,
)
from recruitment_assistant.config import Settings
from recruitment_assistant.crew import run_crew
from recruitment_assistant.db import make_engine, make_session_factory, upgrade_database
from recruitment_assistant.models import Run
from recruitment_assistant.worker import QUOTA_MESSAGE, QueueWorker

logger = logging.getLogger("recruitment_assistant")
log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
logger.setLevel(log_level)
logging.basicConfig(
    level=log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)

CrewRunner = Callable[[str, str], str]


class RunRequest(BaseModel):
    job_requirements: str
    candidate_profiles: str | None = ""


class ConsentRequest(BaseModel):
    version: str


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _run_view(run: Run, report: str | None = None) -> dict:
    view = {
        "run_id": run.id,
        "status": run.status,
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
    }
    if run.status == "completed":
        view["report_markdown"] = report
    elif run.status == "failed":
        view["error"] = {"code": run.error_code, "message": run.error_message}
    return view


def _own_run(session: Session, user: AuthenticatedUser, run_id: str) -> Run:
    run = repository.get_user_run(session, user.uid, run_id)
    if run is None:
        raise ApiError(404, "run_not_found", "The run was not found.")
    return run


router = APIRouter(prefix="/api/v1")


@router.post("/runs", status_code=202)
def create_run(
    body: RunRequest,
    request: Request,
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> dict:
    requirements = body.job_requirements.strip()
    if not requirements:
        raise ApiError(400, "validation_error", "job_requirements must not be blank.")
    state = request.app.state
    if state.worker.quota_blocked():
        raise ApiError(429, "llm_quota_exhausted", QUOTA_MESSAGE)

    profiles = (body.candidate_profiles or "").strip()
    try:
        run = repository.create_queued_run(
            session,
            user.uid,
            requirements,
            profiles,
            "user" if profiles else "fixture",
            state.settings.daily_run_limit,
            state.settings.user_daily_run_limit,
        )
    except repository.QuotaExceeded as error:
        raise ApiError(429, error.code, error.message)
    state.worker.wake()
    return {"run_id": run.id, "status": run.status}


@router.get("/runs")
def list_runs(
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> dict:
    return {"runs": [_run_view(run) for run in repository.list_user_runs(session, user.uid)]}


@router.get("/runs/{run_id}")
def get_run(
    run_id: str,
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> dict:
    run = _own_run(session, user, run_id)
    report = repository.get_report(session, run.id) if run.status == "completed" else None
    return _run_view(run, report)


@router.delete("/runs/{run_id}", status_code=204)
def delete_run(
    run_id: str,
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> Response:
    run = _own_run(session, user, run_id)
    if run.status == "running":
        raise ApiError(409, "run_in_progress", "The run is being processed. Delete it when it finishes.")
    repository.delete_run(session, run)
    return Response(status_code=204)


@router.delete("/me", status_code=204)
def delete_me(
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> Response:
    repository.delete_user_data(session, user.uid)
    return Response(status_code=204)


@router.post("/consents", status_code=201)
def create_consent(
    body: ConsentRequest,
    user: AuthenticatedUser = Depends(authenticate),
    session: Session = Depends(get_session),
) -> dict:
    version = body.version.strip()
    if not version or len(version) > 64:
        raise ApiError(400, "validation_error", "version must be 1-64 characters.")
    consent = repository.add_consent(session, user.uid, version)
    return {"version": consent.version, "accepted_at": _iso(consent.accepted_at)}


def create_app(
    settings: Settings | None = None,
    token_verifier: TokenVerifier | None = None,
    crew_runner: CrewRunner | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.auto_migrate:
            upgrade_database(settings.database_url)
        engine = make_engine(settings.database_url)
        app.state.session_factory = make_session_factory(engine)
        app.state.worker = QueueWorker(
            app.state.session_factory,
            crew_runner or run_crew,
            settings.llm_quota_cooldown_seconds,
        )
        app.state.worker.start()
        logger.info("application_started name=recruitment_assistant version=0.2.0")
        yield
        app.state.worker.stop()
        engine.dispose()
        logger.info("application_stopped name=recruitment_assistant")

    app = FastAPI(title="Recruitment Assistant API", version="0.2.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.token_verifier = token_verifier or firebase_token_verifier
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_origin],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "Authorization"],
    )

    @app.middleware("http")
    async def log_http_requests(request: Request, call_next):
        started_at = time.monotonic()
        try:
            response = await call_next(request)
        except Exception as error:
            logger.error(
                "http_request_failed method=%s path=%s error_type=%s",
                request.method,
                request.url.path,
                type(error).__name__,
            )
            raise
        log_request = logger.warning if response.status_code >= 400 else logger.info
        log_request(
            "http_request_completed method=%s path=%s status_code=%s duration_seconds=%.3f",
            request.method,
            request.url.path,
            response.status_code,
            time.monotonic() - started_at,
        )
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(router)

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, error: ApiError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if error.status_code == 401 else None
        return JSONResponse(
            status_code=error.status_code,
            content={"error": {"code": error.code, "message": error.message}},
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if error.status_code == 404 else "http_error"
        return JSONResponse(
            status_code=error.status_code,
            content={"error": {"code": code, "message": str(error.detail)}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "validation_error", "message": "The request body is invalid."}},
        )

    return app


app = create_app()
