"""Single background worker that drains the persistent run queue."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Callable

from sqlalchemy.orm import Session, sessionmaker

from recruitment_assistant import repository
from recruitment_assistant.crew import (
    CrewConfigurationError,
    QuotaExhaustedError,
    ReportValidationError,
)

logger = logging.getLogger("recruitment_assistant")

QUOTA_MESSAGE = (
    "The AI service has reached its free usage limit for now. "
    "Your run was saved; try again later."
)


def classify_failure(error: Exception) -> tuple[str, str]:
    """Map an exception to a stable code and a client-safe message."""
    if isinstance(error, QuotaExhaustedError):
        return "llm_quota_exhausted", QUOTA_MESSAGE
    if isinstance(error, CrewConfigurationError):
        return "provider_failed", str(error)
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timeout", "The analysis exceeded the 480-second run limit."
    if isinstance(error, ReportValidationError):
        return (
            "crew_failed",
            "The crew returned a report that did not meet required safety and format checks.",
        )
    error_module = type(error).__module__.split(".", maxsplit=1)[0]
    if error_module in {"openai", "litellm"} or "provider" in type(error).__name__.lower():
        return (
            "provider_failed",
            "The language model provider could not complete the run. Check provider availability and credentials.",
        )
    return (
        "crew_failed",
        "The crew could not complete this run. Check the backend configuration and try again.",
    )


class QueueWorker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        crew_runner: Callable[[str, str], str],
        quota_cooldown_seconds: int,
    ) -> None:
        self._session_factory = session_factory
        self._crew_runner = crew_runner
        self._cooldown = quota_cooldown_seconds
        self._blocked_until = 0.0
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def quota_blocked(self) -> bool:
        return time.monotonic() < self._blocked_until

    def start(self) -> None:
        with self._session_factory() as session:
            stale = repository.fail_stale_running(session)
        if stale:
            logger.warning("stale_runs_failed count=%s", stale)
        self._thread = threading.Thread(target=self._loop, name="recruitment-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.process_next()
            except Exception as error:
                logger.error("worker_loop_error error_type=%s", type(error).__name__)
                worked = False
            if not worked:
                self._wake.wait(timeout=1.0)
                self._wake.clear()

    def process_next(self) -> bool:
        """Run the oldest queued run, if any. Returns True when a run was processed."""
        if self.quota_blocked():
            return False
        with self._session_factory() as session:
            claimed = repository.claim_next_run(session)
        if claimed is None:
            return False

        started_at = time.monotonic()
        logger.info("run_started run_id=%s", claimed.run_id)
        try:
            report = self._crew_runner(claimed.requirements, claimed.profiles)
        except Exception as error:
            code, message = classify_failure(error)
            self._record_failure(claimed.run_id, code, message)
            log = logger.error if code == "crew_failed" else logger.warning
            log("run_failed run_id=%s code=%s error_type=%s", claimed.run_id, code, type(error).__name__)
        else:
            with self._session_factory() as session:
                stored = repository.complete_run(session, claimed.run_id, report)
            logger.info(
                "run_succeeded run_id=%s stored=%s duration_seconds=%.2f",
                claimed.run_id,
                stored,
                time.monotonic() - started_at,
            )
        return True

    def _record_failure(self, run_id: str, code: str, message: str) -> None:
        with self._session_factory() as session:
            if code == "llm_quota_exhausted":
                # Keep the run queued and pause the worker until the cooldown ends.
                self._blocked_until = time.monotonic() + self._cooldown
                repository.requeue_run(session, run_id)
            else:
                repository.fail_run(session, run_id, code, message)