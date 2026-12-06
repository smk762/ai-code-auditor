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


def test_the_final_stage_runs_as_a_non_root_user():
    user = _last_user(DOCKERFILE.read_text())
    assert user is not None, "the final stage has no USER: the container runs as root"
    assert user.split(":")[0] not in {"root", "0"}, f"the final stage runs as {user}"


def test_a_user_before_the_last_from_does_not_count():
    assert _last_user("FROM a\nUSER app\nFROM b\nCMD x\n") is None
    assert _last_user("FROM a\nUSER 0:0\n") == "0:0"
