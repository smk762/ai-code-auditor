# fail_open guard: the closed forms, and shapes that are no access check.
import hmac
import os
from hmac import compare_digest


def enforce_role(token: str, role: str) -> str:
    return role


def unset_token_refuses(authorization: str) -> None:
    token = os.environ.get("ADMIN_TOKEN", "")
    if not token:
        raise PermissionError("ADMIN_TOKEN is not set")
    if not hmac.compare_digest(authorization.encode(), token.encode()):
        raise PermissionError("bad token")


def unset_secret_verifies_nothing(signature: str, body: bytes) -> bool:
    webhook_secret = os.environ.get("HOOK_SECRET", "")
    if not webhook_secret:
        return False
    return compare_digest(signature, hmac.new(webhook_secret.encode(), body, "sha256").hexdigest())


def checked_when_given_and_refused_otherwise(auth_token: str, role: str) -> str:
    if auth_token:
        return enforce_role(auth_token, role)
    raise PermissionError("a token is required")


def checked_when_given_else_refused(auth_token: str, role: str) -> str:
    if auth_token:
        return enforce_role(auth_token, role)
    else:
        raise PermissionError("a token is required")


def checked_when_given_else_false(given: str, api_token: str) -> bool:
    if api_token:
        return compare_digest(given, api_token)
    return False


def a_branch_on_something_else(given: str, token: str, verbose: bool) -> None:
    if not verbose:
        return
    if not compare_digest(given, token):
        raise PermissionError("bad token")


def no_credential_is_checked_here(token: str) -> str:
    if not token:
        return ""
    return token.strip()


def an_inner_function_is_its_own(given: str, token: str) -> bool:
    def label() -> str:
        if not token:
            return "unset"
        return "set"

    print(label())
    if not token:
        return False
    return compare_digest(given, token)


def checked_when_given_then_refused_further_down(authorization: str, role: str) -> str:
    bearer = authorization.strip()
    if bearer.lower().startswith("bearer "):
        token = bearer[7:].strip()
        if token:
            return enforce_role(token, role)
    print("refused: no credentials")
    raise PermissionError("no credentials")


def a_flag_that_refuses(given: str, token: str, settings: object) -> bool:
    if settings.auth_disabled:
        return False
    return bool(token) and compare_digest(given, token)


def an_env_flag_that_only_logs(given: str, token: str) -> None:
    if os.getenv("AUTH_DEBUG") == "1":
        print("checking a token")
    if not token or not compare_digest(given, token):
        raise PermissionError("bad token")


def an_env_flag_after_the_check(given: str, token: str) -> str:
    if not token or not compare_digest(given, token):
        raise PermissionError("bad token")
    if os.getenv("APP_ENV") == "dev":
        return "dev"
    return "prod"
