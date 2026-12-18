import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from recruitment_assistant import repository
from recruitment_assistant.api import create_app
from recruitment_assistant.config import Settings
from recruitment_assistant.crew import QuotaExhaustedError
from recruitment_assistant.db import make_engine, make_session_factory, upgrade_database
from recruitment_assistant.models import Run

VALID_REPORT = """\
## Advisory
Recruiter review is required. No hiring decision or message was made.

## Ranked Recommendations
Candidate A: 85/100. Strong Python service evidence.

## Evidence and Uncertainty
Synthetic fixture. Contact: unknown - verify.

## Outreach Drafts
Draft only; no message was sent.
"""

TOKENS = {
    "alice": {"uid": "alice", "email_verified": True},
    "bob": {"uid": "bob", "email_verified": True},
    "unverified": {"uid": "carol", "email_verified": False},
}


def stub_verifier(token: str) -> dict:
    if token not in TOKENS:
        raise ValueError("bad token")
    return TOKENS[token]


def auth(user: str = "alice") -> dict:
    return {"Authorization": f"Bearer {user}"}


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{(tmp_path / 'test.db').as_posix()}"


def make_settings(db_url: str, **overrides) -> Settings:
    return Settings(database_url=db_url, llm_quota_cooldown_seconds=60, **overrides)


def make_client(db_url: str, crew=lambda _r, _p: VALID_REPORT, **overrides) -> TestClient:
    app = create_app(make_settings(db_url, **overrides), stub_verifier, crew)
    return TestClient(app)


@pytest.fixture
def client(db_url):
    with make_client(db_url) as test_client:
        yield test_client


def wait_for(client: TestClient, run_id: str, statuses=("completed", "failed"), user="alice") -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/runs/{run_id}", headers=auth(user))
        assert response.status_code == 200
        if response.json()["status"] in statuses:
            return response.json()
        time.sleep(0.02)
    pytest.fail("Run did not reach the expected state.")


def submit(client: TestClient, user: str = "alice", text: str = "Python backend engineer"):
    return client.post("/api/v1/runs", json={"job_requirements": text}, headers=auth(user))


def test_health_is_public(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_migrations_apply_on_clean_database(db_url):
    upgrade_database(db_url)
    tables = set(inspect(make_engine(db_url)).get_table_names())
    assert {"users", "runs", "job_briefs", "candidate_profiles", "reports", "consents", "usage_daily"} <= tables


def test_request_log_has_no_body_or_token(client, caplog):
    secret = "private-job-description-marker"
    submit(client, text=secret)
    assert "http_request_completed method=POST path=/api/v1/runs status_code=202" in caplog.text
    assert secret not in caplog.text
    assert "Bearer" not in caplog.text


def test_run_completes_and_report_is_returned(client):
    accepted = submit(client)
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "queued"
    result = wait_for(client, accepted.json()["run_id"])
    assert result["status"] == "completed"
    assert result["report_markdown"] == VALID_REPORT


def test_validation_errors(client):
    assert client.post("/api/v1/runs", json={"job_requirements": "  "}, headers=auth()).status_code == 400
    assert client.post("/api/v1/runs", json={}, headers=auth()).status_code == 422


def test_failure_does_not_expose_exception_content(db_url):
    def failing(_r, _p):
        raise RuntimeError("GITHUB_TOKEN=not-for-clients")

    with make_client(db_url, crew=failing) as client:
        result = wait_for(client, submit(client).json()["run_id"])
    assert result["status"] == "failed"
    assert result["error"]["code"] == "crew_failed"
    assert "not-for-clients" not in str(result)


def test_auth_rejections(client):
    assert client.post("/api/v1/runs", json={"job_requirements": "x"}).status_code == 401
    assert client.get("/api/v1/runs").status_code == 401
    bad = client.get("/api/v1/runs", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_token"
    wrong_scheme = client.get("/api/v1/runs", headers={"Authorization": "Basic alice"})
    assert wrong_scheme.status_code == 401
    unverified = client.get("/api/v1/runs", headers=auth("unverified"))
    assert unverified.status_code == 403
    assert unverified.json()["error"]["code"] == "email_not_verified"


def test_dev_bypass_only_when_enabled(db_url):
    with make_client(db_url) as client:
        assert client.get("/api/v1/runs").status_code == 401
    with make_client(db_url, auth_dev_bypass=True) as client:
        assert client.get("/api/v1/runs").status_code == 200
    with make_client(db_url, auth_dev_bypass=True, app_env="production") as client:
        assert client.get("/api/v1/runs").status_code == 401


def test_users_only_see_their_own_runs(client):
    run_id = submit(client, "alice").json()["run_id"]
    wait_for(client, run_id)
    assert client.get(f"/api/v1/runs/{run_id}", headers=auth("bob")).status_code == 404
    assert client.delete(f"/api/v1/runs/{run_id}", headers=auth("bob")).status_code == 404
    assert client.get("/api/v1/runs", headers=auth("bob")).json() == {"runs": []}
    listed = client.get("/api/v1/runs", headers=auth("alice")).json()["runs"]
    assert [r["run_id"] for r in listed] == [run_id]


def test_runs_survive_app_restart(db_url):
    with make_client(db_url) as first:
        run_id = submit(first).json()["run_id"]
        wait_for(first, run_id)
    with make_client(db_url) as second:
        result = wait_for(second, run_id)
    assert result["report_markdown"] == VALID_REPORT


def test_per_user_quota(db_url):
    with make_client(db_url, user_daily_run_limit=1) as client:
        assert submit(client, "alice").status_code == 202
        limited = submit(client, "alice")
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "user_daily_limit_reached"
        assert submit(client, "bob").status_code == 202


def test_global_quota(db_url):
    with make_client(db_url, daily_run_limit=1) as client:
        assert submit(client, "alice").status_code == 202
        limited = submit(client, "bob")
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "daily_limit_reached"


def test_queue_runs_in_order_one_at_a_time(db_url):
    active = 0
    max_active = 0
    order = []
    lock = threading.Lock()

    def crew(requirements, _profiles):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            order.append(requirements)
        time.sleep(0.05)
        with lock:
            active -= 1
        return VALID_REPORT

    with make_client(db_url, crew=crew, user_daily_run_limit=10) as client:
        ids = [submit(client, text=f"job {i}").json()["run_id"] for i in range(4)]
        for run_id in ids:
            assert wait_for(client, run_id)["status"] == "completed"
    assert order == [f"job {i}" for i in range(4)]
    assert max_active == 1


def test_stale_running_runs_are_failed_on_startup(db_url):
    upgrade_database(db_url)
    factory = make_session_factory(make_engine(db_url))
    with factory() as session:
        stale = repository.create_queued_run(session, "alice", "job", "", "fixture", 20, 3)
        queued = repository.create_queued_run(session, "alice", "job 2", "", "fixture", 20, 3)
        assert repository.claim_next_run(session).run_id == stale.id
    with make_client(db_url) as client:
        result = wait_for(client, stale.id)
        assert result["status"] == "failed"
        assert result["error"]["code"] == "interrupted"
        # Queued runs are not stale: they are processed after restart.
        assert wait_for(client, queued.id)["status"] == "completed"


def test_quota_exhausted_keeps_run_and_returns_429(db_url):
    def exhausted(_r, _p):
        raise QuotaExhaustedError("all providers exhausted")

    with make_client(db_url, crew=exhausted) as client:
        run_id = submit(client).json()["run_id"]
        deadline = time.monotonic() + 5
        while not client.app.state.worker.quota_blocked() and time.monotonic() < deadline:
            time.sleep(0.02)
        blocked = submit(client)
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "llm_quota_exhausted"
        assert "free usage limit" in blocked.json()["error"]["message"]
        # The accepted run is kept in the queue, not lost or failed.
        assert client.get(f"/api/v1/runs/{run_id}", headers=auth()).json()["status"] == "queued"


def test_delete_run_and_conflict_while_running(db_url):
    started, release = threading.Event(), threading.Event()

    def blocking(_r, _p):
        started.set()
        release.wait(timeout=5)
        return VALID_REPORT

    with make_client(db_url, crew=blocking) as client:
        run_id = submit(client).json()["run_id"]
        assert started.wait(timeout=2)
        assert client.delete(f"/api/v1/runs/{run_id}", headers=auth()).status_code == 409
        release.set()
        wait_for(client, run_id)
        assert client.delete(f"/api/v1/runs/{run_id}", headers=auth()).status_code == 204
        assert client.get(f"/api/v1/runs/{run_id}", headers=auth()).status_code == 404


def test_delete_my_data_removes_only_my_rows(client, db_url):
    mine = submit(client, "alice").json()["run_id"]
    theirs = submit(client, "bob").json()["run_id"]
    wait_for(client, mine)
    wait_for(client, theirs, user="bob")
    assert client.post("/api/v1/consents", json={"version": "v1"}, headers=auth("alice")).status_code == 201

    assert client.delete("/api/v1/me", headers=auth("alice")).status_code == 204

    assert client.get("/api/v1/runs", headers=auth("alice")).json() == {"runs": []}
    assert client.get(f"/api/v1/runs/{theirs}", headers=auth("bob")).status_code == 200
    with make_session_factory(make_engine(db_url))() as session:
        assert session.get(Run, mine) is None
        assert repository.get_report(session, mine) is None


def test_consent_validation(client):
    assert client.post("/api/v1/consents", json={"version": " "}, headers=auth()).status_code == 400
    assert client.post("/api/v1/consents", json={"version": "v1"}).status_code == 401


def test_legacy_paths_are_removed(client):
    assert client.post("/api/runs", json={"job_requirements": "x"}).status_code == 404
