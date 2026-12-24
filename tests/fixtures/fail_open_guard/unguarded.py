# fail_open guard: each function lets a caller through when no token is set, in a function that checks one.
import hmac
import os
from hmac import compare_digest


def enforce_role(token: str, role: str) -> str:
    return role


def unset_token_lets_it_through(authorization: str) -> None:
    token = os.environ.get("ADMIN_TOKEN", "")
    if not token:  # expect: unset
        return
    if not hmac.compare_digest(authorization.encode(), token.encode()):
        raise PermissionError("bad token")


def unset_secret_answers_true(signature: str, body: bytes) -> bool:
    webhook_secret = os.environ.get("HOOK_SECRET", "")
    if not webhook_secret:  # expect: unset
        return True
    return compare_digest(signature, hmac.new(webhook_secret.encode(), body, "sha256").hexdigest())


def unset_key_passes_unless_strict(given: str, settings: object, strict: bool) -> None:
    if not settings.api_key:  # expect: unset
        if strict:
            raise PermissionError("no key configured")
        return None
    if not compare_digest(given, settings.api_key):
        raise PermissionError("bad key")


def checked_only_when_given(auth_token: str, role: str) -> str | None:
    if auth_token:  # expect: only-if
        return enforce_role(auth_token, role)
    return None


def checked_only_when_configured(given: str) -> None:
    api_token = os.environ.get("API_TOKEN", "")
    if api_token:  # expect: only-if
        if not compare_digest(given, api_token):
            raise PermissionError("bad token")
    print("served")


async def checked_only_when_configured_async(given: str, cfg: object) -> None:
    if cfg.admin_secret:  # expect: only-if
        if not hmac.compare_digest(given, cfg.admin_secret):
            raise PermissionError("bad token")


def checked_only_when_given_in_a_loop(tokens: list[str], role: str) -> None:
    for auth_token in tokens:
        if auth_token:  # expect: only-if
            enforce_role(auth_token, role)
    raise PermissionError("unreached when a token passed: the loop has served the others by then")


def env_flag_switches_the_check_off(authorization: str) -> None:
    if os.getenv("AUTH_DISABLED") == "1":  # expect: opt-out
        return
    token = os.environ.get("ADMIN_TOKEN", "")
    if not token or not hmac.compare_digest(authorization, token):
        raise PermissionError("bad token")


def settings_flag_switches_the_check_off(given: str, settings: object) -> bool:
    if settings.skip_auth:  # expect: opt-out
        return True
    return bool(settings.api_key) and compare_digest(given, settings.api_key)


def env_read_in_a_set_switches_the_check_off(given: str, token: str) -> None:
    if os.environ.get("APP_ENV", "") in {"dev", "local"}:  # expect: opt-out
        return None
    if not token or not compare_digest(given, token):
        raise PermissionError("bad token")
