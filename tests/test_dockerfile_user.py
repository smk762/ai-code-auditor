"""The image never runs as root by default: its last USER names a non-root user (semgrep's missing-user rule)."""
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"


def _last_user(text: str) -> str | None:
    user = None
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].upper() == "FROM":
            user = None  # each stage starts as root again
        elif len(parts) == 2 and parts[0].upper() == "USER":
            user = parts[1].strip()
    return user


def _may_be_root(user: str) -> bool:
    """True unless *user* is a literal non-root name or uid: ``$UID`` defaults to whatever the build says, maybe 0."""
    name = user.split(":")[0]
    return "$" in name or name == "root" or (name.isdigit() and int(name) == 0)


def test_the_final_stage_runs_as_a_non_root_user():
    user = _last_user(DOCKERFILE.read_text())
    assert user is not None, "the final stage has no USER: the container runs as root"
    assert not _may_be_root(user), f"the final stage runs as {user}: name a literal non-root user"


def test_a_variable_or_zero_padded_user_may_be_root():
    assert all(_may_be_root(u) for u in ("root", "0", "00:0", "$UID", "${APP_UID}:1000"))
    assert not any(_may_be_root(u) for u in ("1000:1000", "app", "10"))


def test_a_user_before_the_last_from_does_not_count():
    assert _last_user("FROM a\nUSER app\nFROM b\nCMD x\n") is None
    assert _last_user("FROM a\nUSER 0:0\n") == "0:0"
