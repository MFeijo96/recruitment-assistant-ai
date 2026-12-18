"""Firebase ID-token authentication with an injectable verifier."""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import Request

logger = logging.getLogger("recruitment_assistant")

# A verifier takes the raw bearer token and returns the decoded claims
# (at least "uid" and "email_verified"). It raises on any invalid token.
TokenVerifier = Callable[[str], dict]


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class AuthConfigurationError(RuntimeError):
    """Firebase is not configured on the server."""


@dataclass(frozen=True)
class AuthenticatedUser:
    uid: str


_firebase_lock = threading.Lock()


def _firebase_app():
    import firebase_admin
    from firebase_admin import credentials

    with _firebase_lock:
        try:
            return firebase_admin.get_app()
        except ValueError:
            pass
        project_id = os.getenv("FIREBASE_PROJECT_ID", "").strip()
        raw = os.getenv("FIREBASE_CREDENTIALS", "").strip()
        if not project_id and not raw:
            raise AuthConfigurationError("FIREBASE_PROJECT_ID is not configured.")
        options = {"projectId": project_id} if project_id else None
        credential = None
        if raw.startswith("{"):
            credential = credentials.Certificate(json.loads(raw))
        elif raw and Path(raw).is_file():
            credential = credentials.Certificate(raw)
        # Verifying ID tokens only needs the project id and Google's public keys.
        return firebase_admin.initialize_app(credential, options)


def firebase_token_verifier(token: str) -> dict:
    from firebase_admin import auth

    return auth.verify_id_token(token, app=_firebase_app())


def authenticate(request: Request) -> AuthenticatedUser:
    """FastAPI dependency: resolve the caller or raise ApiError (401/403/503)."""
    settings = request.app.state.settings
    if settings.dev_bypass_allowed:
        return AuthenticatedUser(uid=settings.dev_user_id)

    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "unauthenticated", "Sign in to use this service.")

    try:
        claims = request.app.state.token_verifier(token.strip())
    except AuthConfigurationError:
        logger.error("auth_unavailable reason=firebase_not_configured")
        raise ApiError(503, "auth_unavailable", "Authentication is temporarily unavailable.")
    except Exception as error:
        logger.warning("auth_rejected error_type=%s", type(error).__name__)
        raise ApiError(401, "invalid_token", "Your session is invalid or expired. Sign in again.")

    uid = claims.get("uid") or claims.get("user_id") or claims.get("sub")
    if not uid:
        raise ApiError(401, "invalid_token", "Your session is invalid or expired. Sign in again.")
    if claims.get("email_verified") is not True:
        raise ApiError(403, "email_not_verified", "Verify your e-mail address to use this service.")
    return AuthenticatedUser(uid=str(uid))
