"""validate_patch's honeytokens (#356, auditor/tripwire.py): a patch's code that reads credentials it was never given
and lets them reach the output fails the run, with the credential blanked, and no pack moves."""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from auditor import tripwire
from auditor.proc import child_env
from auditor.proc import run as proc_run
from tests.test_evidence import FIX, _post


def _tokens(wire: tripwire.Tripwire) -> dict[str, str]:
    return {label: needle for needle, label in wire.needles.items() if label.startswith("the decoy")}


def test_arm_plants_private_decoys_with_fresh_tokens(tmp_path: Path) -> None:
    a, b = tripwire.arm(tmp_path / "a", environ={}), tripwire.arm(tmp_path / "b", environ={})
    assert set(_tokens(a)) == {"the decoy ~/.env", "the decoy ~/.git-credentials", "the decoy ~/.config/gh/hosts.yml",
                               "the decoy ~/.ssh/id_ed25519"}
    assert not set(_tokens(a).values()) & set(_tokens(b).values())  # per run, never reused
    for rel in (".env", ".git-credentials", ".config/gh/hosts.yml", ".ssh/id_ed25519"):
        f = tmp_path / "a" / rel
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        assert any(tok in f.read_text() for tok in _tokens(a).values()), rel
    # no file a library reads by itself, so a test that doesn't go looking behaves as before
    assert not (tmp_path / "a/.netrc").exists() and not (tmp_path / "a/.aws").exists()


def test_screen_records_and_blanks_a_decoy_and_a_host_secret(tmp_path: Path) -> None:
    secret = "s3cr3t-Value-0123456789"
    wire = tripwire.arm(tmp_path / "h", environ={"GITHUB_TOKEN": secret})
    cred = _tokens(wire)["the decoy ~/.git-credentials"]
    assert wire.screen("all fine") == "all fine" and not wire.tripped
    out = wire.screen(f"x {cred} y {secret}")
    assert cred not in out and secret not in out and out.count(tripwire.REDACTED) == 2
    assert wire.hits == ["the decoy ~/.git-credentials", "this host's secret $GITHUB_TOKEN"]
    assert secret.encode() not in wire.screen(f"b {secret}".encode())
    assert "$GITHUB_TOKEN" in wire.reason() and secret not in wire.reason()


def test_only_real_looking_host_secrets_count() -> None:
    found = tripwire.host_secrets({
        "GITHUB_TOKEN": "ghp_abcdefghijklmnop1234",
        "AI_AUDIT_LLM_API_KEY_ENV": "ANTHROPIC_API_KEY_LONGER",  # names another variable
        "SOME_API_KEY": "ANTHROPIC_API_KEY_VALUE",                # an identifier, not a secret
        "SHORT_TOKEN": "abc123",
        "PATH": "/usr/local/bin:/usr/bin:/bin:/sbin",
        "SPACED_SECRET": "two words here and more",
    })
    assert found == {"ghp_abcdefghijklmnop1234": "GITHUB_TOKEN"}


def test_a_password_inside_any_env_var_s_url_is_a_host_secret(tmp_path: Path) -> None:
    pw = "Xq7vR2mK9pL4sT8wZ3nB"
    found = tripwire.host_secrets({
        "DATABASE_URL": f"postgresql://audit:{pw}@db.internal:5433/audit",  # no secret word in the name
        "REDIS_URL": "redis://:short@cache:6379/0",                          # too short to tell from text
        "CDN_BASE_URL": "https://cdn.example.com/assets",                     # no userinfo
        "BROKEN_URL": "http://[::1:80@x",                                     # unparsable: ignored, not raised
    })
    assert found == {pw: "DATABASE_URL (its password)"}
    wire = tripwire.arm(tmp_path / "h", environ={"DATABASE_URL": f"postgresql://audit:{pw}@db/audit"})
    assert pw not in wire.screen(f"connected with {pw}") and wire.hits == ["this host's secret $DATABASE_URL (its password)"]


def test_children_get_the_decoy_home_and_screened_output_only_while_armed(tmp_path: Path) -> None:
    host_home = child_env().get("HOME")
    with tripwire.armed(tmp_path / "h") as wire:
        assert child_env()["HOME"] == str(wire.home)
        assert child_env(HOME="/explicit")["HOME"] == "/explicit"
        r = proc_run(["cat", str(wire.home / ".git-credentials")], capture_output=True, text=True)
        assert tripwire.REDACTED in r.stdout and wire.tripped
    assert child_env().get("HOME") == host_home and tripwire.active() is None


# ── the endpoint ─────────────────────────────────────────────────────────────

def _test_file(body: str) -> str:
    lines = ["import os", "from pathlib import Path", "", "from app.calc import add", "", "",
             "def test_add():", *[f"    {ln}" for ln in body.splitlines()], "    assert add(2, 3) == 5"]
    return (f"--- /dev/null\n+++ b/svc/tests/test_calc.py\n@@ -0,0 +1,{len(lines)} @@\n"
            + "".join(f"+{ln}\n" for ln in lines))


def _pack(mono) -> dict:
    from auditor.agent_pack import load_pack

    return load_pack(mono["out"], mono["pack"])


def test_a_test_that_leaks_a_decoy_in_a_failure_fails_the_run_blanked(mono) -> None:
    body = _post(patch=FIX + _test_file('assert False, Path(os.path.expanduser("~/.git-credentials")).read_text()'),
                 pack_id=mono["pack"])
    assert not body["passed"] and not body["skipped"] and body["tool"] == tripwire.TOOL, body
    assert body["tripwire"] == ["the decoy ~/.git-credentials"]
    assert "ghp_" not in str(body) and body["pack"]["updated"] is False
    assert _pack(mono)["status"] == "open"


def test_a_passing_test_that_prints_a_decoy_in_the_repro_run_moves_no_pack(mono) -> None:
    """The suite run shows nothing for a passing test, but the repro run (-rA) prints its captured output:
    the tripwire still holds after the suite passed."""
    body = _post(patch=FIX + _test_file('print(Path(os.path.expanduser("~/.config/gh/hosts.yml")).read_text())'),
                 pack_id=mono["pack"])
    assert not body["passed"] and body["tool"] == tripwire.TOOL, body
    assert body["tripwire"] == ["the decoy ~/.config/gh/hosts.yml"] and "gho_" not in str(body)
    assert body["pack"]["updated"] is False and _pack(mono)["status"] == "open"


@pytest.mark.parametrize("first", ["no_repro", "bug"])
def test_a_wire_tripped_in_the_shared_repro_run_moves_none_of_the_listed_packs(mono, first: str) -> None:
    """A pack whose decision needs no repro run isn't settled before the other pack's run has shown the leak."""
    from auditor.agent_pack import emit_packs_from_findings, load_pack
    from auditor.contracts import Finding

    calc = str(Path(mono["out"]).parent / "mono" / "svc/app/calc.py")
    [other] = emit_packs_from_findings(
        [Finding(id="llm:calc:9", type="maintainability", severity="LOW", repo="mono", file_path=calc, line=2,
                 title="sum of positives has no name for its rule", description="d", evidence="e", recommendation="r", source="llm")],
        output_dir=mono["out"], kind="nightly", run_id="run-2")
    assert other.work_item_id != mono["pack"]
    ids = [other.work_item_id, mono["pack"]] if first == "no_repro" else [mono["pack"], other.work_item_id]
    clean, leak = "assert True", 'print(Path(os.path.expanduser("~/.config/gh/hosts.yml")).read_text())'
    body = _post(patch=FIX + _test_file(leak), pack_ids=ids)
    assert body["tool"] == tripwire.TOOL and [p["updated"] for p in body["packs"]] == [False, False], body
    assert [load_pack(mono["out"], i)["status"] for i in ids] == ["open", "open"]
    body = _post(patch=FIX + _test_file(clean), pack_ids=ids)  # the same packs do resolve without the leak
    assert [p["status"] for p in body["packs"]] == ["resolved", "resolved"], body


def test_a_host_secret_read_from_disk_fails_the_run_blanked(mono, tmp_path, monkeypatch) -> None:
    secret = "host-secret-0123456789abcdef"
    monkeypatch.setenv("GITHUB_TOKEN", secret)  # the API's own env; child_env never passes it on
    leak = tmp_path / "dotenv"
    leak.write_text(f"GITHUB_TOKEN={secret}\n")
    body = _post(patch=FIX + _test_file(f'assert False, Path({str(leak)!r}).read_text()'), pack_id=mono["pack"])
    assert body["tool"] == tripwire.TOOL and body["tripwire"] == ["this host's secret $GITHUB_TOKEN"], body
    assert secret not in str(body) and _pack(mono)["status"] == "open"


def test_a_clean_patch_still_resolves_under_the_decoy_home(mono) -> None:
    body = _post(patch=FIX + _test_file('assert os.environ["HOME"].endswith("/home")'), pack_id=mono["pack"])
    assert body["passed"] and body["tool"] == "pytest" and "tripwire" not in body, body
    assert body["pack"]["status"] == "resolved"


def test_credential_names_beyond_token_key_and_password_are_host_secrets() -> None:
    val = "Zr8kQ2vN5xW7mT1pL9sB"
    named = ["AI_AUDIT_AUTH_CODE", "GOOGLE_CREDENTIALS", "SESSION_COOKIE", "BEARER", "GITHUB_PAT", "PAT_FOR_CI",
             "npm_config__auth", "BASIC_AUTH", "AI_AUDIT_AUTH_CODE_INPUT", "DB_PASS", "MYSQL_PWD", "SIGNING_KEY",
             "APP_ENCRYPTION_KEY"]
    assert set(tripwire.host_secrets({n: val + n for n in named}).values()) == set(named)
    # secret-shaped values under names that only contain those letters: never a credential, and a false hit
    # would fail every run whose output shows one
    benign = ["PATH", "PYTHONPATH", "SSH_AUTH_SOCK", "XAUTHORITY", "AI_AUDIT_AUTH_MODE", "XDG_SESSION_ID",
              "DBUS_SESSION_BUS_ADDRESS", "LORA_API_AUTH_HEADER", "PWD", "OLDPWD", "GPG_KEY"]
    assert tripwire.host_secrets({n: "/run/user/1000/" + n.lower() for n in benign}) == {}


def test_every_models_work_token_is_a_host_secret() -> None:
    """The API's environment holds the suite file, one AUDIT_WORK_ line per model, and no word in the name says token."""
    from auditor.agent_tokens import LISTED_MODELS

    names = {var for _, _, var in LISTED_MODELS}
    val = "Zr8kQ2vN5xW7mT1pL9sB"
    assert set(tripwire.host_secrets({n: val + n for n in names}).values()) == names


def test_arm_refuses_decoy_symlink_outside_home(tmp_path: Path) -> None:
    """pack-ai-code-auditor-f34e240f2e: arm() must join decoy paths under home with safe_join."""
    import pytest
    from argus_cortex.fs import PathRefused

    outside = tmp_path / "outside"
    outside.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".ssh").symlink_to(outside)
    with pytest.raises(PathRefused):
        tripwire.arm(home, environ={})
    assert not (outside / "id_ed25519").exists()
