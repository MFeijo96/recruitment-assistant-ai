"""CrewAI crew construction and report validation."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
import time
from typing import TYPE_CHECKING

import yaml

from recruitment_assistant.fixtures import FIXTURE_CANDIDATES

if TYPE_CHECKING:
    from crewai import Crew

logger = logging.getLogger(__name__)
CONFIG_DIR = Path(__file__).parent / "config"
REQUIRED_REPORT_HEADINGS = (
    "## Advisory",
    "## Ranked Recommendations",
    "## Evidence and Uncertainty",
    "## Outreach Drafts",
)


class CrewConfigurationError(RuntimeError):
    """Raised when required runtime configuration is missing or invalid."""


class ReportValidationError(RuntimeError):
    """Raised when the final crew output violates its report contract."""


def _load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file)
    if not isinstance(config, dict):
        raise CrewConfigurationError("Crew configuration must be a YAML mapping.")
    return config


def web_research_enabled() -> bool:
    return (
        os.getenv("AAMAD_ENABLE_WEB_RESEARCH", "false").strip().lower() == "true"
        and bool(os.getenv("SERPER_API_KEY", "").strip())
    )


def _research_tools() -> list:
    if not web_research_enabled():
        return []
    try:
        from crewai_tools import SerperDevTool
    except ImportError as error:
        raise CrewConfigurationError(
            "Optional web research is enabled, but CrewAI Serper tools are unavailable."
        ) from error
    return [SerperDevTool()]


class QuotaExhaustedError(RuntimeError):
    """Every configured LLM provider reported an exhausted quota or rate limit."""


def configured_providers() -> list[str]:
    """Return configured providers in order, preferring Groq over Gemini."""
    providers = []
    if os.getenv("GROQ_API_KEY", "").strip():
        providers.append("groq")
    if os.getenv("GEMINI_API_KEY", "").strip():
        providers.append("gemini")
    return providers


def _build_llm(llm_class, provider: str | None):
    providers = configured_providers()
    provider = provider or (providers[0] if providers else None)
    common = {"temperature": 0, "max_tokens": 2048}
    if provider == "groq":
        model = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
        if not model.startswith("openai/"):
            model = f"openai/{model}"
        base_url = (
            os.getenv("GROQ_BASE_URL", "").strip() or "https://api.groq.com/openai/v1"
        )
        return llm_class(
            model=model,
            base_url=base_url,
            api_key=os.environ["GROQ_API_KEY"].strip(),
            **common,
        )
    if provider == "gemini":
        model = os.getenv("GEMINI_MODEL", "").strip() or "gemini/gemini-3.8-flash"
        if not model.startswith("gemini/"):
            model = f"gemini/{model}"
        return llm_class(model=model, api_key=os.environ["GEMINI_API_KEY"].strip(), **common)
    raise CrewConfigurationError(
        "No LLM provider is configured. Set GROQ_API_KEY to run the crew."
    )


_QUOTA_MARKERS = ("rate limit", "ratelimit", "quota", "resource_exhausted", "too many requests")


def is_quota_error(error: BaseException) -> bool:
    """True when the error (or its cause chain) looks like a provider quota/rate limit."""
    seen = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "status_code", None) == 429 or type(current).__name__ == "RateLimitError":
            return True
        message = str(current).lower()
        if any(marker in message for marker in _QUOTA_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_URL = re.compile(r"https?://\S+|www\.\S+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d")


def anonymize(text: str) -> str:
    """Strip common direct identifiers before fixture data goes to Gemini."""
    text = _EMAIL.sub("[email removed]", text)
    text = _URL.sub("[link removed]", text)
    return _PHONE.sub("[phone removed]", text)


def build_crew(provider: str | None = None) -> Crew:
    try:
        from crewai import Agent, Crew, LLM, Process, Task
    except ImportError as error:
        raise CrewConfigurationError("CrewAI dependencies are not installed.") from error

    if os.getenv("AAMAD_TARGET_RUNTIME", "crewai").strip().lower() != "crewai":
        raise CrewConfigurationError("This backend requires AAMAD_TARGET_RUNTIME=crewai.")

    agents_config = _load_yaml(CONFIG_DIR / "agents.yaml")
    tasks_config = _load_yaml(CONFIG_DIR / "tasks.yaml")
    llm = _build_llm(LLM, provider)

    researcher = Agent(
        config=agents_config["researcher"],
        llm=llm,
        tools=_research_tools(),
        memory=False,
    )
    evaluator = Agent(config=agents_config["evaluator"], llm=llm, memory=False)
    recommender = Agent(config=agents_config["recommender"], llm=llm, memory=False)

    research_task = Task(config=tasks_config["research_candidates_task"], agent=researcher)
    evaluate_task = Task(
        config=tasks_config["evaluate_candidates_task"],
        agent=evaluator,
        context=[research_task],
    )
    recommend_task = Task(
        config=tasks_config["recommend_candidates_task"],
        agent=recommender,
        context=[research_task, evaluate_task],
    )

    return Crew(
        agents=[researcher, evaluator, recommender],
        tasks=[research_task, evaluate_task, recommend_task],
        process=Process.sequential,
        memory=False,
        max_rpm=10,
        verbose=False,
        tracing=os.getenv("CREWAI_TRACING", "false").strip().lower() == "true",
    )


def run_crew(job_requirements: str, candidate_profiles: str = "") -> str:
    use_web_research = web_research_enabled()
    tracing_enabled = os.getenv("CREWAI_TRACING", "false").strip().lower() == "true"
    profiles = candidate_profiles.strip()
    fixture_only_run = not profiles and not use_web_research
    if fixture_only_run:
        profiles = FIXTURE_CANDIDATES

    providers = configured_providers()
    if not fixture_only_run:
        providers = [provider for provider in providers if provider == "groq"]
        if not providers:
            raise CrewConfigurationError(
                "Groq must be configured for user-supplied or researched candidate data; "
                "the free Gemini tier is only enabled for synthetic fixtures."
            )

    started_at = time.monotonic()
    logger.info("application_crew_execution_started tracing=%s", tracing_enabled)
    attempts: list[str | None] = [None, *providers[1:]]
    try:
        for index, provider in enumerate(attempts):
            if provider == "gemini":
                inputs = {
                    "job_requirements": anonymize(job_requirements),
                    "candidate_profiles": anonymize(profiles),
                }
            else:
                inputs = {"job_requirements": job_requirements, "candidate_profiles": profiles}
            try:
                crew = build_crew() if provider is None else build_crew(provider=provider)
                result = crew.kickoff(inputs=inputs)
                break
            except CrewConfigurationError:
                raise
            except Exception as error:
                if not is_quota_error(error):
                    raise
                logger.warning(
                    "llm_quota_exhausted provider=%s fallback_available=%s",
                    provider or "primary",
                    index + 1 < len(attempts),
                )
        else:
            raise QuotaExhaustedError("All configured LLM providers have exhausted their quota.")
        report = getattr(result, "raw", None) or str(result)
        validate_report(report)
    except Exception as error:
        logger.error(
            "application_crew_execution_failed error_type=%s duration_seconds=%.2f",
            type(error).__name__,
            time.monotonic() - started_at,
        )
        raise

    logger.info(
        "application_crew_execution_succeeded duration_seconds=%.2f",
        time.monotonic() - started_at,
    )
    return report


def validate_report(report: str) -> None:
    if not isinstance(report, str) or not report.strip():
        raise ReportValidationError("The crew returned an empty report.")
    if report.lstrip().startswith("```"):
        raise ReportValidationError("The report must not be wrapped in a code fence.")
    missing_headings = [heading for heading in REQUIRED_REPORT_HEADINGS if heading not in report]
    if missing_headings:
        raise ReportValidationError("The report is missing required sections.")