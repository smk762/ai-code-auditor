from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import jwt
from jwt import InvalidTokenError

from auditor.persistence import audit_auth_event
from auditor.settings import get_settings


@dataclass(slots=True)
class AuthContext:
    subject: str
    roles: set[str]
    raw_claims: dict[str, Any]


def verify_jwt_token(token: str) -> AuthContext:
    settings = get_settings()
    claims = jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        options={"require": ["sub", "iss", "aud", "exp"]},
    )
    roles_raw = claims.get("roles", [])
    roles = set(roles_raw) if isinstance(roles_raw, list) else set()
    subject = str(claims.get("sub", "unknown"))
    return AuthContext(subject=subject, roles=roles, raw_claims=claims)


def enforce_role(token: str, required_role: str, action: str) -> AuthContext:
    try:
        context = verify_jwt_token(token)
    except InvalidTokenError as exc:
        audit_auth_event("unknown", action, "denied", f"invalid_token: {exc}")
        raise PermissionError("Invalid JWT token") from exc

    if required_role not in context.roles:
        audit_auth_event(context.subject, action, "denied", f"missing_role:{required_role}")
        raise PermissionError(f"Missing required role: {required_role}")
    audit_auth_event(context.subject, action, "allowed", f"role:{required_role}")
    return context


def enforce_cli_role(auth_mode: bool, token: str, required_role: str, action: str) -> AuthContext | None:
    """Role-check a locally run ``action`` (CLI command or pipeline) against the ai-audit JWT.

    With auth_mode off (the host default: timers and agents run these locally) the JWT is an
    optional narrowing check, so a missing one passes. With auth_mode on, a missing JWT is refused:
    it must not pass where a low-privilege one would be.
    """
    if token:
        return enforce_role(token, required_role, action)
    if auth_mode:
        raise PermissionError(f"{action} needs an {required_role} JWT (--auth-token or "
                              "AI_AUDIT_AUTH_TOKEN) when auth_mode is on")
    return None
