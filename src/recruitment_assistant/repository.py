"""Persistence operations. Every function commits its own unit of work."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from recruitment_assistant.models import (
    CandidateProfile,
    Consent,
    JobBrief,
    Report,
    Run,
    UsageDaily,
    User,
    UserUsageDaily,
    new_id,
    utcnow,
)

# Serializes quota check + increment. The API runs as a single process.
_quota_lock = threading.Lock()


class QuotaExceeded(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ClaimedRun:
    run_id: str
    requirements: str
    profiles: str


def today() -> date:
    return datetime.now(timezone.utc).date()


def ensure_user(session: Session, user_id: str) -> None:
    if session.get(User, user_id) is None:
        session.add(User(id=user_id))
        session.commit()


def create_queued_run(
    session: Session,
    user_id: str,
    requirements: str,
    profiles: str,
    source: str,
    daily_limit: int,
    user_daily_limit: int,
) -> Run:
    """Enforce daily quotas, count the run and enqueue it in one transaction."""
    with _quota_lock:
        ensure_user(session, user_id)
        day = today()
        global_row = session.get(UsageDaily, day)
        user_row = session.get(UserUsageDaily, (user_id, day))
        if global_row is not None and global_row.runs_count >= daily_limit:
            raise QuotaExceeded(
                "daily_limit_reached",
                "The service reached its daily run limit. Please try again tomorrow.",
            )
        if user_row is not None and user_row.runs_count >= user_daily_limit:
            raise QuotaExceeded(
                "user_daily_limit_reached",
                f"You reached your limit of {user_daily_limit} runs per day. Please try again tomorrow.",
            )
        if daily_limit <= 0:
            raise QuotaExceeded(
                "daily_limit_reached",
                "The service reached its daily run limit. Please try again tomorrow.",
            )
        if user_daily_limit <= 0:
            raise QuotaExceeded(
                "user_daily_limit_reached",
                "Runs are disabled for your account. Please try again later.",
            )
        if global_row is None:
            session.add(UsageDaily(day=day, runs_count=1))
        else:
            global_row.runs_count += 1
        if user_row is None:
            session.add(UserUsageDaily(user_id=user_id, day=day, runs_count=1))
        else:
            user_row.runs_count += 1

        run = Run(id=new_id(), user_id=user_id, status="queued", created_at=utcnow())
        session.add(run)
        session.flush()
        session.add(JobBrief(run_id=run.id, requirements=requirements))
        session.add(CandidateProfile(run_id=run.id, source=source, content=profiles))
        session.commit()
        return run


def requeue_run(session: Session, run_id: str) -> bool:
    """Put a running run back in the queue (provider quota exhausted); nothing is lost."""
    result = session.execute(
        update(Run)
        .where(Run.id == run_id, Run.status == "running")
        .values(status="queued", started_at=None)
    )
    session.commit()
    return result.rowcount == 1


def claim_next_run(session: Session) -> ClaimedRun | None:
    """Move the oldest queued run to running. Returns None when the queue is empty."""
    while True:
        run_id = session.scalar(
            select(Run.id).where(Run.status == "queued").order_by(Run.created_at, Run.id).limit(1)
        )
        if run_id is None:
            session.rollback()
            return None
        claimed = session.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "queued")
            .values(status="running", started_at=utcnow(), error_code=None, error_message=None)
        )
        session.commit()
        if claimed.rowcount != 1:
            continue
        brief = session.scalar(select(JobBrief).where(JobBrief.run_id == run_id))
        profile = session.scalar(select(CandidateProfile).where(CandidateProfile.run_id == run_id))
        return ClaimedRun(
            run_id=run_id,
            requirements=brief.requirements if brief else "",
            profiles=profile.content if profile else "",
        )


def complete_run(session: Session, run_id: str, markdown: str) -> bool:
    run = session.get(Run, run_id)
    if run is None or run.status != "running":
        session.rollback()
        return False
    run.status = "completed"
    run.finished_at = utcnow()
    session.add(Report(run_id=run_id, markdown=markdown))
    session.commit()
    return True


def fail_run(session: Session, run_id: str, code: str, message: str) -> bool:
    run = session.get(Run, run_id)
    if run is None or run.status not in ("queued", "running"):
        session.rollback()
        return False
    run.status = "failed"
    run.finished_at = utcnow()
    run.error_code = code
    run.error_message = message
    session.commit()
    return True


def fail_stale_running(session: Session) -> int:
    """Runs left 'running' by a previous process can never finish; fail them."""
    result = session.execute(
        update(Run)
        .where(Run.status == "running")
        .values(
            status="failed",
            finished_at=utcnow(),
            error_code="interrupted",
            error_message="The server restarted while this run was in progress. Please submit it again.",
        )
    )
    session.commit()
    return result.rowcount or 0


def get_user_run(session: Session, user_id: str, run_id: str) -> Run | None:
    return session.scalar(select(Run).where(Run.id == run_id, Run.user_id == user_id))


def get_report(session: Session, run_id: str) -> str | None:
    return session.scalar(select(Report.markdown).where(Report.run_id == run_id))


def list_user_runs(session: Session, user_id: str, limit: int = 50) -> list[Run]:
    return list(
        session.scalars(
            select(Run).where(Run.user_id == user_id).order_by(Run.created_at.desc(), Run.id).limit(limit)
        )
    )


def _delete_run_rows(session: Session, run_ids: list[str]) -> None:
    if not run_ids:
        return
    for model in (Report, CandidateProfile, JobBrief):
        session.execute(delete(model).where(model.run_id.in_(run_ids)))
    session.execute(delete(Run).where(Run.id.in_(run_ids)))


def delete_run(session: Session, run: Run) -> None:
    _delete_run_rows(session, [run.id])
    session.commit()


def delete_user_data(session: Session, user_id: str) -> None:
    """Remove everything tied to the user. The anonymous global counter is kept."""
    run_ids = list(session.scalars(select(Run.id).where(Run.user_id == user_id)))
    _delete_run_rows(session, run_ids)
    session.execute(delete(Consent).where(Consent.user_id == user_id))
    session.execute(delete(UserUsageDaily).where(UserUsageDaily.user_id == user_id))
    session.execute(delete(User).where(User.id == user_id))
    session.commit()


def add_consent(session: Session, user_id: str, version: str) -> Consent:
    ensure_user(session, user_id)
    consent = Consent(user_id=user_id, version=version)
    session.add(consent)
    session.commit()
    return consent
