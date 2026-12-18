from types import SimpleNamespace

import pytest
from crewai import Process

from recruitment_assistant import crew as crew_module

VALID_REPORT = """\
## Advisory
Recruiter review required.
## Ranked Recommendations
Candidate A, 80/100.
## Evidence and Uncertainty
Contact: unknown - verify.
## Outreach Drafts
Draft only.
"""


def test_crew_has_three_sequential_agents_and_context_chain(monkeypatch):
    monkeypatch.setenv("AAMAD_TARGET_RUNTIME", "crewai")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "false")
    monkeypatch.delenv("CREWAI_TRACING", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    crew = crew_module.build_crew()

    assert crew.process == Process.sequential
    assert [agent.role for agent in crew.agents] == [
        "Job Candidate Researcher",
        "Candidate Evaluator",
        "Candidate Recommender",
    ]
    assert [task.name for task in crew.tasks] == [
        "research_candidates_task",
        "evaluate_candidates_task",
        "recommend_candidates_task",
    ]
    assert crew.tasks[1].context == [crew.tasks[0]]
    assert crew.tasks[2].context == [crew.tasks[0], crew.tasks[1]]
    assert all(
        agent.allow_delegation is False
        and agent.max_iter == 8
        and agent.max_retry_limit == 2
        and agent.max_execution_time == 480
        for agent in crew.agents
    )
    assert crew.memory is False
    assert crew.max_rpm == 10
    assert crew.tracing is False
    assert crew.agents[0].tools == []


def test_crew_tracing_can_be_enabled(monkeypatch):
    monkeypatch.setenv("AAMAD_TARGET_RUNTIME", "crewai")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("CREWAI_TRACING", "true")
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "false")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    assert crew_module.build_crew().tracing is True


def test_fixture_profiles_are_injected_for_offline_run(monkeypatch):
    captured_inputs = {}

    class FakeCrew:
        def kickoff(self, inputs):
            captured_inputs.update(inputs)
            return SimpleNamespace(raw=VALID_REPORT)

    monkeypatch.setattr(crew_module, "build_crew", FakeCrew)
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "false")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    report = crew_module.run_crew("Python backend engineer")

    assert report == VALID_REPORT
    assert "Candidate A" in captured_inputs["candidate_profiles"]
    assert "unknown - verify" in captured_inputs["candidate_profiles"]


@pytest.mark.parametrize(
    "report",
    ["", "```markdown\n" + VALID_REPORT + "\n```", "## Advisory\nIncomplete"],
)
def test_invalid_report_is_rejected(report):
    with pytest.raises(crew_module.ReportValidationError):
        crew_module.validate_report(report)


def test_web_research_requires_both_opt_in_and_key(monkeypatch):
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "true")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    assert crew_module.web_research_enabled() is False

    monkeypatch.setenv("SERPER_API_KEY", "test-key")
    assert crew_module.web_research_enabled() is True


def _fake_build(calls, failing):
    class FakeCrew:
        def __init__(self, provider):
            self.provider = provider

        def kickoff(self, inputs):
            calls.append(
                (self.provider, inputs["job_requirements"], inputs["candidate_profiles"])
            )
            if self.provider in failing:
                raise RuntimeError("429 rate limit exceeded")
            return SimpleNamespace(raw=VALID_REPORT)

    return lambda provider=None: FakeCrew(provider or "groq")


def _configure_providers(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "false")


def test_groq_uses_openai_compatible_configuration(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
    captured = {}

    def fake_llm(**kwargs):
        captured.update(kwargs)
        return object()

    crew_module._build_llm(fake_llm, "groq")

    assert captured["model"] == "openai/gpt-oss-120b"
    assert captured["base_url"] == "https://api.groq.com/openai/v1"
    assert captured["api_key"] == "groq-test-key"


def test_gemini_fallback_only_on_quota_and_anonymizes(monkeypatch):
    _configure_providers(monkeypatch)
    calls = []
    monkeypatch.setattr(crew_module, "build_crew", _fake_build(calls, {"groq"}))

    assert crew_module.run_crew("Contact boss@example.com") == VALID_REPORT
    assert [c[0] for c in calls] == ["groq", "gemini"]
    assert "boss@example.com" not in calls[1][1]
    assert "Candidate A" in calls[1][2]


def test_all_providers_exhausted_raises_quota_error(monkeypatch):
    _configure_providers(monkeypatch)
    monkeypatch.setattr(crew_module, "build_crew", _fake_build([], {"groq", "gemini"}))

    with pytest.raises(crew_module.QuotaExhaustedError):
        crew_module.run_crew("job")


def test_gemini_fallback_is_disabled_for_user_candidate_profiles(monkeypatch):
    _configure_providers(monkeypatch)
    calls = []
    monkeypatch.setattr(crew_module, "build_crew", _fake_build(calls, {"groq"}))

    with pytest.raises(crew_module.QuotaExhaustedError):
        crew_module.run_crew("job", "candidate profile")

    assert [call[0] for call in calls] == ["groq"]


def test_gemini_cannot_be_primary_for_user_candidate_profiles(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("AAMAD_ENABLE_WEB_RESEARCH", "false")

    with pytest.raises(crew_module.CrewConfigurationError, match="Groq must be configured"):
        crew_module.run_crew("job", "candidate profile")


def test_non_quota_error_does_not_fall_back(monkeypatch):
    _configure_providers(monkeypatch)
    calls = []

    class Boom:
        def kickoff(self, inputs):
            calls.append(1)
            raise ValueError("bad output")

    monkeypatch.setattr(crew_module, "build_crew", lambda provider=None: Boom())
    with pytest.raises(ValueError):
        crew_module.run_crew("job", "x")
    assert len(calls) == 1