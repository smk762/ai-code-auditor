"""auditor/install_cause.py: what a failed install may say in public, and that the readers of it still understand."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from auditor import awaiting_evidence, outcome_causes, validate_node
from auditor.install_cause import public_cause, without_host_dirs, without_passed_retries
from auditor.validator import validate_patch_tree

HOST = "npm.private.example"


@pytest.mark.parametrize("err,cause", [
    ("Command '['npm', 'ci']' timed out after 600 seconds", ": the install timed out"),
    (f"npm error network timeout at: https://{HOST}/x", ": the install timed out"),
    (f"npm error code E401\nnpm error https://{HOST}/x", ": the package index refused access (401 or 403)"),
    (f"npm error code ETARGET\nnpm error No matching version at https://{HOST}", ": a package or version was not found"),
    (f"ERROR: No matching distribution found for x ({HOST})", ": a package or version was not found"),
    ("no package-lock.json (yarn and pnpm lockfiles aren't supported)",
     ": no package-lock.json (yarn and pnpm lockfiles aren't supported)"),
    (f"no package-lock.json at https://{HOST}", ""),  # only the validator's own words, whole
    (f"not installed: lockfile package 'x' resolves outside the allowed registries ('https://{HOST}')",
     ": the lockfile or package.json asks for something validate_patch doesn't install"),
    ("ERROR: No matching distribution found for pytest-timeout==99", ": a package or version was not found"),
    ("npm error notarget No matching version found for connect-timeout@99.0.0.", ": a package or version was not found"),
    ("npm error notarget No matching version found for aws-cdk@2.403.0.", ": a package or version was not found"),
    ("foo.c:401:12: error: unknown type name 'x'", ""),
    ("npm error sha512-ab-403/E401/404+timeout== integrity checksum failed", ""),
    ("ERROR: HTTP error 403 while getting x", ": the package index refused access (401 or 403)"),
    ("npm error 404 Not Found - GET x", ": a package or version was not found"),
    (f"NewConnectionError: {HOST}: Temporary failure in name resolution\nERROR: Could not find a version for x",
     ": the package index could not be reached"),
    (f"ReadTimeoutError({HOST})\nERROR: No matching distribution found for x", ": the install timed out"),
    ("ERROR: No matching distribution found for timeout==1", ": a package or version was not found"),
    ("ERROR: 401 Error, Credentials not correct for x\nERROR: No matching distribution found for x",
     ": the package index refused access (401 or 403)"),
    ("WARNING: Retrying (Retry(total=4, connect=None)) after connection broken by 'NewConnectionError(...)': /x\n"
     "ERROR: No matching distribution found for x", ": a package or version was not found"),
    ("WARNING: Retrying (Retry(total=0, connect=None)) after connection broken by 'NewConnectionError(...)': /x\n"
     "ERROR: No matching distribution found for x", ": the package index could not be reached"),
    ("x.c:3: error: implicit declaration of function 'getaddrinfo'", ""),
    (f"something else at https://{HOST}", ""),
    ("the cached test env svc-0123 could not be checked on this host just now, so it was neither used nor removed; try "
     "again", ": the cached test env could not be checked just now; validate again"),
])
def test_only_fixed_words_come_out(err: str, cause: str) -> None:
    assert public_cause(err) == cause


@pytest.mark.parametrize("text,out", [
    ("ImportError while importing test module '/tmp/ai-validate-x/repo/tests/test_a.py'.",
     "ImportError while importing test module 'test_a.py'."),
    ("cannot import name 'f' from 'app.calc' (/tmp/x/repo/app/calc.py)",
     "cannot import name 'f' from 'app.calc' (calc.py)"),
    ("svc/tests/test_a.py: no module", "svc/tests/test_a.py: no module"),
    ("rootdir:/home/someone/repo", "rootdir:repo"),
    ("No such file: '/home/some one/my repo/a.txt'", "No such file: 'a.txt'"),
    (f"bad url https://{HOST}/simple/x", "bad url <url>"),
])
def test_host_folders_are_cut(text: str, out: str) -> None:
    assert without_host_dirs(text) == out


def test_a_huge_forged_line_is_cut_before_it_is_cleaned() -> None:
    """A patch's test can print the sandbox's marker and any line after it; the cleaning runs in the API process."""
    for line in ("a." * 500_000, "'/" * 500_000, "/a" * 500_000, "(/a b" * 200_000):
        t0 = time.monotonic()
        assert len(without_host_dirs(line)) <= 1000
        assert time.monotonic() - t0 < 1


@pytest.mark.parametrize("text", ["timeout,", "timeout", "no package", "WARNING: Retrying (Retry(", "E_", "a 40"])
def test_a_huge_install_error_costs_next_to_nothing(text: str) -> None:
    """A refusal quotes the patch's package.json, and npm quotes names from it."""
    for err in (text * 100_000, "not installed: " + text * 100_000):
        t0 = time.monotonic()
        public_cause(err)
        assert time.monotonic() - t0 < 1


def test_a_refused_dependency_is_quoted_short() -> None:
    pkg = json.dumps({"dependencies": {"timeout," * 10_000: "file:x"}}).encode()
    why = validate_node.install_refusal(pkg, b"{}")
    assert "is not a registry version" in why and len(why) < 300


def test_retries_pip_recovered_from_do_not_survive_the_cut_tail() -> None:
    retry = "WARNING: Retrying (Retry(total={}, connect=None)) after connection broken by 'NewConnectionError(" + "x" * 300
    out = "\n".join([*(retry.format(n) for n in (4, 3, 2)), "ERROR: No matching distribution found for x"])
    assert public_cause(without_passed_retries(out).strip()[-800:]) == ": a package or version was not found"
    out = "\n".join([*(retry.format(n) for n in (1, 0)), "ERROR: No matching distribution found for x"])
    assert public_cause(without_passed_retries(out).strip()[-800:]) == ": the package index could not be reached"


class _Repo:
    name = "repo"


@pytest.mark.parametrize("err,result", [
    ("npm error network timeout at: https://x", "env"), ("ETARGET", "unrunnable"),
    # every timeout of npm's own agent (@npmcli/agent/lib/errors.js), by message and by code
    ("npm error Idle timeout reached for host `x:443`", "env"), ("npm error code EIDLETIMEOUT", "env"),
    ("npm error Response timeout connecting to host `x:443`", "env"), ("npm error code ERESPONSETIMEOUT", "env"),
    ("npm error Transfer timeout for `x:443`", "env"), ("npm error code ETRANSFERTIMEOUT", "env"),
    ("npm error Timeout connecting to host `x:443`", "env"), ("npm error code ECONNECTIONTIMEOUT", "env"),
    ("npm error code ERR_SOCKET_TIMEOUT", "env"), ("npm error code ETIMEDOUT", "env"),
    ("504 Gateway Time-out", "env"), ("connect timeout=15", "unrunnable"),
])
def test_an_install_that_timed_out_is_tried_again_another_night(tmp_path: Path, monkeypatch, err, result) -> None:
    """The needs-human comment says retrying won't help: never for a timeout, whose words the skip reason must keep."""
    (tmp_path / "web").mkdir()
    (tmp_path / "web/package.json").write_text('{"scripts": {"typecheck": "tsc"}}')
    (tmp_path / "web/a.ts").write_text("export {}\n")
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(validate_node, "ensure_node_modules", lambda root, cache: (None, err))
    r = validate_patch_tree(_Repo(), tmp_path, ["web/a.ts"], cache_dir=tmp_path / "c")
    body = {"passed": r.passed, "skipped": True, "skipped_reason": r.skipped_reason, "errors": r.errors}
    assert awaiting_evidence.classify(body, ["p"])[0] == result


@pytest.mark.parametrize("err,cause", [("timed out after 900 seconds", "validator"), ("403 Forbidden", "credentials"),
                                       ("boom", "environment")])
def test_the_trust_report_still_files_a_failed_install_by_its_cause(err: str, cause: str) -> None:
    reason = f"couldn't run the patch's tests on both trees: svc: test env did not build{public_cause(err)}"
    assert outcome_causes.classify("unverified", {"reason": reason})[0] == cause
