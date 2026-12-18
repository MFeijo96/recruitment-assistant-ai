"""Runtime settings read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_DATABASE_URL = "sqlite:///./recruitment_assistant.db"


def _flag(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    database_url: str = DEFAULT_DATABASE_URL
    frontend_origin: str = "http://localhost:5173"
    daily_run_limit: int = 20
    user_daily_run_limit: int = 3
    auth_dev_bypass: bool = False
    dev_user_id: str = "dev-user"
    auto_migrate: bool = True
    llm_quota_cooldown_seconds: int = 900
    app_env: str = field(default="development")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.getenv("DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL,
            frontend_origin=os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").strip(),
            daily_run_limit=_int("DAILY_RUN_LIMIT", 20),
            user_daily_run_limit=_int("USER_DAILY_RUN_LIMIT", 3),
            auth_dev_bypass=_flag("AUTH_DEV_BYPASS", False),
            dev_user_id=os.getenv("DEV_USER_ID", "").strip() or "dev-user",
            auto_migrate=_flag("AUTO_MIGRATE", True),
            llm_quota_cooldown_seconds=_int("LLM_QUOTA_COOLDOWN_SECONDS", 900),
            app_env=os.getenv("APP_ENV", "development").strip().lower(),
        )

    @property
    def dev_bypass_allowed(self) -> bool:
        """The bypass is ignored in production even if the variable is set."""
        return self.auth_dev_bypass and self.app_env != "production"
