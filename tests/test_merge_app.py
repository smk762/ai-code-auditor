"""The merge route's GitHub App credential (auditor/merge_app.py): installation tokens minted from the App's key,
scoped to one repo and the route's permissions, cached until near expiry, re-minted once on a 401, never logged.
GitHub is faked throughout and the key is a throwaway made here: no network, no real App."""
from __future__ import annotations

import json
import logging
import urllib.error
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auditor import github_auth, merge_app, merge_enforcement, server_merge

NOW = 1_800_000_000.0
SLUG = "owner/demo"


@pytest.fixture(scope="module")
def keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return pem, pub


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class FakeApp:
    """GitHub's App endpoints. ``calls`` records (method, path, bearer, body); ``installed`` the repos it is on."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.calls: list[tuple[str, str, str, object]] = []
        self.installed = {SLUG: 4242, "owner/other": 4242}
        self.mint: tuple[int, dict] | None = None  # a forced answer to the mint
        self.jwt_status = 200
        self.server_date: datetime | None = None
        self.minted: list[str] = []

    def request(self, method, path, *, bearer, body=None):
        self.calls.append((method, path, bearer, body))
        date = self.server_date
        if self.jwt_status != 200:
            return self.jwt_status, {"message": "A JSON web token could not be decoded"}, date
        if path == "/app":
            return 200, {"id": 777, "slug": "audit-merge"}, date
        if path.startswith("/repos/") and path.endswith("/installation"):
            slug = path[len("/repos/"):-len("/installation")]
            return (200, {"id": self.installed[slug]}, date) if slug in self.installed else (404, {}, date)
        if path.startswith("/app/installations/"):
            if self.mint:
                return (*self.mint, date)
            # GitHub 422s the whole mint if any named repository is not on the installation, not only if none are.
            if not all(f"owner/{r}" in self.installed for r in body["repositories"]):
                return 422, {"message": "There is at least one repository that does not exist or is not accessible "
                                        "to the parent installation."}, date
            tok = f"ghs_minted{len(self.minted):02d}" + "t" * 30
            self.minted.append(tok)
            expires = datetime.fromtimestamp(self.clock() + 3600, UTC).isoformat().replace("+00:00", "Z")
            return 201, {"token": tok, "expires_at": expires}, date
        return 404, {}, date

    def mints(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture
def app(tmp_path: Path, keypair, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", "isolate")  # conftest's `allow` would refuse every key (exposed_reason)
    pem, _ = keypair
    key = tmp_path / "merge-app.pem"
    key.write_bytes(pem)
    key.chmod(0o600)
    clock = Clock()
    fake = FakeApp(clock)
    tokens = merge_app.AppTokens(merge_app.AppSettings("12345", str(key)), hub=fake, clock=clock)
    return {"tokens": tokens, "fake": fake, "clock": clock, "key": key, "pem": pem}


# ── minting, scope and reuse ─────────────────────────────────────────────────

def test_a_token_is_minted_scoped_to_the_one_repo_and_the_routes_permissions(app, keypair) -> None:
    tok = app["tokens"].token(SLUG)
    [(method, path, bearer, body)] = app["fake"].mints()
    assert tok == app["fake"].minted[0]
    assert (method, path) == ("POST", "/app/installations/4242/access_tokens")
    assert body == {"repositories": ["demo"], "permissions": merge_app.PERMISSIONS}
    assert merge_app.PERMISSIONS == {"contents": "write", "pull_requests": "read", "checks": "read",
                                     "statuses": "read", "metadata": "read"}
    claims = jwt.decode(bearer, keypair[1], algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iss": "12345", "iat": int(NOW) - 60, "exp": int(NOW) + 300}
    assert claims["exp"] - claims["iat"] < 600  # GitHub's 10 minute limit
    assert jwt.get_unverified_header(bearer)["alg"] == "RS256"


def test_a_token_is_reused_within_its_lifetime_and_minted_again_near_expiry(app) -> None:
    first = app["tokens"].token(SLUG)
    app["clock"].now += 3600 - merge_app.REFRESH_MARGIN_S - 1
    assert app["tokens"].token(SLUG) == first and len(app["fake"].mints()) == 1
    app["clock"].now += 2  # inside the safety margin
    second = app["tokens"].token(SLUG)
    assert second != first and len(app["fake"].mints()) == 2


def test_each_repo_gets_its_own_token_and_its_installation_is_looked_up_once(app) -> None:
    a, b = app["tokens"].token(SLUG), app["tokens"].token("owner/other")
    assert a != b
    assert [c[3]["repositories"] for c in app["fake"].mints()] == [["demo"], ["other"]]
    app["tokens"].token(SLUG)
    assert [c[1] for c in app["fake"].calls if c[1].endswith("/installation")] == [
        "/repos/owner/demo/installation", "/repos/owner/other/installation"]


def test_a_mixed_repository_list_is_refused_like_github(app) -> None:
    # One installed and one inaccessible repo is a 422 from GitHub, not a minted token.
    fake = app["fake"]
    for repos in (["demo", "missing"], ["missing", "other"]):
        status, body, _date = fake.request(
            "POST", "/app/installations/4242/access_tokens", bearer="jwt",
            body={"repositories": repos, "permissions": merge_app.PERMISSIONS})
        assert status == 422 and "not accessible" in body["message"]
    assert fake.minted == []
    status, body, _date = fake.request(
        "POST", "/app/installations/4242/access_tokens", bearer="jwt",
        body={"repositories": ["demo", "other"], "permissions": merge_app.PERMISSIONS})
    assert status == 201 and body["token"] == fake.minted[-1]


def test_a_set_installation_id_skips_the_lookup(app) -> None:
    t = merge_app.AppTokens(merge_app.AppSettings("12345", str(app["key"]), "99"), hub=app["fake"],
                            clock=app["clock"])
    t.token(SLUG)
    assert [c[1] for c in app["fake"].calls] == ["/app/installations/99/access_tokens"]


def test_the_cache_is_thread_safe(app) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        got = set(pool.map(lambda _: app["tokens"].token(SLUG), range(32)))
    assert len(got) == 1 and len(app["fake"].mints()) == 1


# ── failures: each its own reason, nothing secret in it ──────────────────────

@pytest.mark.parametrize(("setup", "reason"), [
    (lambda a: a["fake"].installed.clear(), "not_installed"),
    (lambda a: setattr(a["fake"], "mint", (422, {"message": "permissions not granted"})), "permissions"),
    (lambda a: setattr(a["fake"], "mint", (500, {"message": "boom"})), "github_error"),
    (lambda a: setattr(a["fake"], "jwt_status", 401), "jwt_refused"),
    (lambda a: (setattr(a["fake"], "jwt_status", 401),
                setattr(a["fake"], "server_date", datetime.fromtimestamp(NOW + 400, UTC))), "clock_skew"),
    (lambda a: a["key"].write_text("not a key"), "key_invalid"),
    (lambda a: a["key"].unlink(), "key_unreadable"),
])
def test_a_mint_that_fails_names_its_reason_and_no_secret(app, setup, reason) -> None:
    setup(app)
    with pytest.raises(merge_app.MintError) as err:
        app["tokens"].token(SLUG)
    assert err.value.reason == reason
    assert app["pem"].decode().splitlines()[1] not in str(err.value)
    assert "BEGIN" not in str(err.value)


def test_with_file_confinement_off_no_key_path_is_safe(app, monkeypatch) -> None:
    # pack-ai-code-auditor-313d1c7171: the key is mounted into the container that runs validate_patch. Landlock
    # keeps a confined run out of it, but AI_AUDIT_VALIDATE_FS=allow confines nothing, so then minting refuses.
    from auditor import netns

    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    assert "AI_AUDIT_VALIDATE_FS=allow" in merge_app.exposed_reason(app["key"])
    with pytest.raises(merge_app.MintError) as err:
        app["tokens"].token(SLUG)
    assert err.value.reason == "key_exposed" and app["fake"].calls == []


def test_a_key_where_a_confined_validate_run_can_read_it_is_refused_unread(app) -> None:
    assert merge_app.exposed_reason("/etc/argus/merge-app.pem")
    assert merge_app.exposed_reason("/opt/keys/app.pem")
    assert not merge_app.exposed_reason(app["key"])
    t = merge_app.AppTokens(merge_app.AppSettings("12345", "/etc/argus/merge-app.pem"), hub=app["fake"])
    with pytest.raises(merge_app.MintError) as err:
        t.token(SLUG)
    assert err.value.reason == "key_exposed" and app["fake"].calls == []


def test_a_key_under_the_target_of_a_symlinked_system_root_is_refused(app, tmp_path, monkeypatch) -> None:
    # pack-ai-code-auditor-4b104da0ba: Landlock opens SYSTEM_RO and follows the symlink. On merged-/usr,
    # /lib -> /usr/lib, so a key stored at the target (or named through the link) is readable by a confined
    # run. Comparing the resolved key with the unresolved root used to miss it, and minting went ahead.
    from auditor import netns

    target = tmp_path / "usr-lib"
    target.mkdir()
    link = tmp_path / "lib"
    link.symlink_to(target, target_is_directory=True)
    (target / "merge-app.pem").write_bytes(app["pem"])
    monkeypatch.setattr(netns, "SYSTEM_RO", (str(link),))
    monkeypatch.setattr(merge_app.sys, "prefix", str(tmp_path / "not-a-prefix"))
    monkeypatch.setattr(merge_app.sys, "base_prefix", str(tmp_path / "not-a-prefix"))

    reached = link / "merge-app.pem"
    assert str(target.resolve()) in merge_app.exposed_reason(target / "merge-app.pem")
    assert str(target.resolve()) in merge_app.exposed_reason(reached)
    assert not merge_app.exposed_reason(tmp_path / "safe.pem")
    t = merge_app.AppTokens(merge_app.AppSettings("12345", str(reached)), hub=app["fake"])
    with pytest.raises(merge_app.MintError) as err:
        t.token(SLUG)
    assert err.value.reason == "key_exposed" and app["fake"].calls == []


def test_the_clock_skew_message_is_put_by_a_server_date_in_the_header(app) -> None:
    app["fake"].jwt_status = 401
    app["fake"].server_date = datetime.fromtimestamp(NOW - 3600, UTC)
    with pytest.raises(merge_app.MintError, match="clock"):
        app["tokens"].token(SLUG)
    # the real hub reads that header from an RFC 7231 date
    assert merge_app._date(format_datetime(datetime.fromtimestamp(NOW, UTC), usegmt=True)).timestamp() == NOW


# ── a 401 on a cached token: one fresh mint, never more ──────────────────────

def _hub_on(app, monkeypatch, answers: list) -> tuple[server_merge.GitHubMergeHub, list[str]]:
    hub = server_merge.GitHubMergeHub(merge_app.AppTokenSource(app["tokens"], SLUG))
    used: list[str] = []

    def send(token, method, path, body, accept):
        used.append(token)
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(hub, "_send", send)
    return hub, used


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com/x", code, "nope", {}, None)


def test_a_401_on_a_cached_token_mints_once_more_and_retries_once(app, monkeypatch) -> None:
    hub, used = _hub_on(app, monkeypatch, [_http(401), {"state": "open"}])
    assert hub.pull_state(SLUG, 7)["state"] == "open"
    assert len(app["fake"].mints()) == 2 and used == app["fake"].minted


def test_a_second_401_is_final(app, monkeypatch) -> None:
    hub, used = _hub_on(app, monkeypatch, [_http(401), _http(401), {"state": "open"}])
    with pytest.raises(urllib.error.HTTPError):
        hub.pull_state(SLUG, 7)
    assert len(app["fake"].mints()) == 2 and len(used) == 2


def test_a_static_token_is_never_retried(monkeypatch) -> None:
    hub = server_merge.GitHubMergeHub("static-" + "s" * 30)
    used: list[str] = []

    def send(token, *a):
        used.append(token)
        raise _http(401)

    monkeypatch.setattr(hub, "_send", send)
    with pytest.raises(urllib.error.HTTPError):
        hub.pull_state(SLUG, 7)
    assert used == ["static-" + "s" * 30]


def test_the_ci_read_retries_a_401_the_same_way(app, monkeypatch) -> None:
    from auditor import pr_intel

    hub = server_merge.GitHubMergeHub(merge_app.AppTokenSource(app["tokens"], SLUG))
    used: list[str] = []

    def graphql(token):
        def call(q, v):
            used.append(token)
            if len(used) == 1:
                raise _http(401)
            return {"repository": {"object": {"statusCheckRollup": {"state": "SUCCESS"}}}}
        return call

    monkeypatch.setattr(pr_intel, "github_graphql", graphql)
    assert hub.rollup(SLUG, "a" * 40) == {"statusCheckRollup": {"state": "SUCCESS"}}
    assert used == app["fake"].minted and len(used) == 2


# ── the credential kind and the identity ─────────────────────────────────────

def _app_env(monkeypatch, key: Path, **extra: str) -> None:
    monkeypatch.setenv(merge_app.APP_ID_ENV, "12345")
    monkeypatch.setenv(merge_app.APP_KEY_FILE_ENV, str(key))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def test_the_credential_kind_is_read_from_the_settings_alone(app, monkeypatch) -> None:
    monkeypatch.delenv(github_auth.MERGE_TOKEN_ENV, raising=False)
    assert github_auth.merge_credential().kind == "none"
    monkeypatch.setenv(github_auth.MERGE_TOKEN_ENV, "static-" + "s" * 30)
    assert github_auth.merge_credential().kind == "static_token"
    _app_env(monkeypatch, app["key"])
    both = github_auth.merge_credential()
    assert both.kind == "misconfigured" and "both" in both.problem and "never a mix" in both.problem
    monkeypatch.delenv(github_auth.MERGE_TOKEN_ENV)
    assert github_auth.merge_credential().kind == "app"
    monkeypatch.delenv(merge_app.APP_KEY_FILE_ENV)
    half = github_auth.merge_credential()
    assert half.kind == "misconfigured" and merge_app.APP_KEY_FILE_ENV in half.problem


def test_in_app_mode_the_identity_is_the_apps_slug_read_once(app, monkeypatch) -> None:
    _app_env(monkeypatch, app["key"])
    monkeypatch.delenv(github_auth.MERGE_IDENTITY_ENV, raising=False)
    monkeypatch.setattr(merge_app, "GitHubAppHub", lambda: app["fake"])
    assert github_auth.merge_identity() == "audit-merge[bot]"
    assert github_auth.merge_identity() == "audit-merge[bot]"
    assert [c[1] for c in app["fake"].calls] == ["/app"]
    monkeypatch.setenv(github_auth.MERGE_IDENTITY_ENV, "explicit[bot]")
    assert github_auth.merge_identity() == "explicit[bot]"  # the setting wins


def test_an_identity_that_cant_be_read_is_empty_never_a_guess(app, monkeypatch) -> None:
    _app_env(monkeypatch, app["key"])
    monkeypatch.delenv(github_auth.MERGE_IDENTITY_ENV, raising=False)
    app["fake"].jwt_status = 401
    monkeypatch.setattr(merge_app, "GitHubAppHub", lambda: app["fake"])
    assert github_auth.merge_identity() == ""


def test_a_static_token_never_touches_the_app(monkeypatch) -> None:
    monkeypatch.setenv(github_auth.MERGE_TOKEN_ENV, "static-" + "s" * 30)
    monkeypatch.delenv(github_auth.MERGE_IDENTITY_ENV, raising=False)
    monkeypatch.setattr(merge_app, "GitHubAppHub", lambda: pytest.fail("the App was asked in static-token mode"))
    assert github_auth.merge_identity() == ""


# ── never logged ─────────────────────────────────────────────────────────────

def test_minting_logs_neither_the_token_nor_the_key(app, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    tok = app["tokens"].token(SLUG)
    app["fake"].mint = (500, {"message": "boom"})
    app["clock"].now += 4000
    with pytest.raises(merge_app.MintError):
        app["tokens"].token(SLUG)
    text = caplog.text
    assert tok not in text and "BEGIN" not in text and app["pem"].decode().splitlines()[1] not in text
    assert tok in merge_app.live_tokens()  # so the route can scrub it


# ── the forge check and the one-command verification ─────────────────────────

class ReadHub:
    def __init__(self, answers: dict) -> None:
        self.answers = answers

    def get(self, path: str):
        return self.answers.get(path, (404, {}))


def _rules(slug: str, actors: list[dict]) -> dict:
    return {f"/repos/{slug}/branches/dev": (200, {"protected": False}),
            f"/repos/{slug}/rules/branches/dev": (200, [{"type": "update", "ruleset_id": 3}]),
            f"/repos/{slug}/rulesets/3": (200, {"bypass_actors": actors})}


def test_the_check_says_per_repo_whether_the_app_is_installed_and_on_the_bypass_list(app, tmp_path) -> None:
    hub = ReadHub({**_rules(SLUG, [{"actor_type": "Integration", "actor_id": 777, "bypass_mode": "always"}]),
                   **_rules("owner/other", [{"actor_type": "RepositoryRole", "actor_id": 5}]),
                   "/repos/owner/gone/branches/dev": (200, {"protected": False}),
                   "/repos/owner/gone/rules/branches/dev": (403, {})})
    app["fake"].installed.pop("owner/other")
    rep = merge_enforcement.check(hub=hub, output_dir=tmp_path, app=app["tokens"],
                                  targets=[("demo", SLUG), ("other", "owner/other"), ("gone", "owner/gone")])
    rows = {r["repo"]: r for r in rep["repos"]}
    assert (rows["demo"]["app_installed"], rows["demo"]["app_bypass"]) == (True, True)
    assert (rows["other"]["app_installed"], rows["other"]["app_bypass"]) == (False, False)
    assert (rows["gone"]["app_installed"], rows["gone"]["app_bypass"]) == (False, None)  # rules unread: unknown
    assert rep["app"]["identity"] == "audit-merge[bot]" and app["fake"].mints() == []  # nothing minted


def _ruleset_world(slug: str, actors: list[dict], *, classic: tuple[int, object] = (403, {}),
                   ruleset: tuple[int, object] | None = None) -> dict:
    """dev as GitHub serves it under one "restrict updates" ruleset: protected (the ruleset makes it so), the rules
    on dev naming the ruleset, its bypass list, and classic protection behind admin read (403)."""
    return {f"/repos/{slug}/branches/dev": (200, {"protected": True}),
            f"/repos/{slug}/rules/branches/dev": (200, [
                {"type": t, "ruleset_source_type": "Repository", "ruleset_source": slug, "ruleset_id": 29078553}
                for t in ("deletion", "non_fast_forward", "update")]),
            f"/repos/{slug}/rulesets/29078553": ruleset or (200, {
                "id": 29078553, "target": "branch", "enforcement": "active",
                "conditions": {"ref_name": {"exclude": [], "include": ["refs/heads/dev"]}},
                "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "update"}],
                "bypass_actors": actors, "current_user_can_bypass": "never"}),
            f"/repos/{slug}/branches/dev/protection": classic}


def test_a_ruleset_naming_the_app_is_yes_though_classic_protection_is_unreadable(app, tmp_path) -> None:
    """The first real ruleset: bypass list = the App only, classic protection behind admin read. The 403 on classic
    protection used to make the whole answer unknown."""
    hub = ReadHub(_ruleset_world(SLUG, [{"actor_id": 777, "actor_type": "Integration", "bypass_mode": "always"}]))
    [row] = merge_enforcement.check(hub=hub, output_dir=tmp_path, app=app["tokens"], targets=[("demo", SLUG)])["repos"]
    assert row["status"] == "restricted" and row["app_bypass"] is True
    assert row["rulesets_read"] is True and row["classic_read"] is False and "classic branch protection" in row["detail"]
    assert [a["text"] for a in row["bypass"]] == ["the merge App (audit-merge[bot]) (always)"]
    assert row["person_can_merge"] is False and "only the merge route can merge" in row["warning"]
    assert "Dependabot" in row["warning"]


def test_rulesets_read_without_the_app_is_no_and_people_on_the_list_are_named(app, tmp_path) -> None:
    hub = ReadHub(_ruleset_world(SLUG, [{"actor_id": 999, "actor_type": "Integration", "bypass_mode": "always"},
                                        {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"},
                                        {"actor_id": 1, "actor_type": "OrganizationAdmin", "bypass_mode": "always"}]))
    [row] = merge_enforcement.check(hub=hub, output_dir=tmp_path, app=app["tokens"], targets=[("demo", SLUG)])["repos"]
    assert row["app_bypass"] is False and row["classic_read"] is False  # classic unread can't make it a yes
    assert [a["text"] for a in row["bypass"]] == ["GitHub App #999 (always)",
                                                  "Repository admin role (pull requests only)",
                                                  "Organization admins (always)"]
    assert row["warning"] is None and row["person_can_merge"] is not False


def test_the_app_answer_is_unknown_only_when_the_rulesets_cant_be_read(app, tmp_path) -> None:
    unread_list = ReadHub(_ruleset_world(SLUG, [], ruleset=(403, {})))
    unread_rules = ReadHub({f"/repos/{SLUG}/branches/dev": (200, {"protected": True}),
                            f"/repos/{SLUG}/rules/branches/dev": (500, {})})
    for hub in (unread_list, unread_rules):
        [row] = merge_enforcement.check(hub=hub, output_dir=tmp_path, app=app["tokens"],
                                        targets=[("demo", SLUG)])["repos"]
        assert row["app_bypass"] is None and row["rulesets_read"] is False


def test_the_apps_numeric_id_comes_from_get_app_and_a_numeric_setting_is_the_fallback(app) -> None:
    client_id = merge_app.AppTokens(merge_app.AppSettings("Iv1abcdef", str(app["key"])), hub=app["fake"],
                                    clock=app["clock"])
    assert client_id.app_id_number() == 777  # the client ID setting isn't the id a ruleset names
    before = len(app["fake"].calls)
    assert client_id.app_id_number() == 777 and len(app["fake"].calls) == before  # read once
    app["fake"].jwt_status = 401
    assert app["tokens"].app_id_number() == 12345  # GET /app refused: the numeric setting
    offline = merge_app.AppTokens(merge_app.AppSettings("Iv1abcdef", str(app["key"])), hub=app["fake"],
                                  clock=app["clock"])
    assert offline.app_id_number() is None


def test_the_check_reads_repos_concurrently(app, tmp_path) -> None:
    import threading
    import time

    seen, lock = set(), threading.Lock()

    class Slow(ReadHub):
        def get(self, path: str):
            with lock:
                seen.add(threading.get_ident())
            time.sleep(0.05)
            return super().get(path)

    targets = [(f"r{i}", f"owner/r{i}") for i in range(8)]
    hub = Slow({k: v for i in range(8) for k, v in _ruleset_world(f"owner/r{i}", []).items()})
    start = time.monotonic()
    rep = merge_enforcement.check(hub=hub, output_dir=tmp_path, targets=targets)
    took = time.monotonic() - start
    assert [r["repo"] for r in rep["repos"]] == [n for n, _ in targets]  # in order
    assert len(seen) > 1 and took < 8 * 4 * 0.05  # serial would be 8 repos x 4 reads x 50 ms


def test_the_credential_command_mints_once_per_repo_and_never_prints_a_token(app, monkeypatch) -> None:
    _app_env(monkeypatch, app["key"])
    monkeypatch.delenv(github_auth.MERGE_IDENTITY_ENV, raising=False)
    app["fake"].installed.pop("owner/other")
    rep = merge_enforcement.credential(app=app["tokens"], targets=[("demo", SLUG), ("other", "owner/other")])
    text = json.dumps(rep)
    assert rep["identity"] == "audit-merge[bot]" and rep["ok"] is False
    assert [(r["repo"], r["ok"], r["reason"]) for r in rep["repos"]] == [("demo", True, None),
                                                                        ("other", False, "not_installed")]
    assert len(app["fake"].minted) == 1  # the one installed repo, once
    assert all(t not in text for t in app["fake"].minted) and "BEGIN" not in text


def test_the_credential_command_flags_an_identity_setting_the_app_doesnt_merge_as(app, monkeypatch) -> None:
    _app_env(monkeypatch, app["key"], AI_AUDIT_MERGE_IDENTITY="someone-else[bot]")
    rep = merge_enforcement.credential(app=app["tokens"], targets=[("demo", SLUG)])
    assert rep["ok"] is False and "reconciliation" in rep["warning"]


def test_a_non_mint_failure_is_a_per_repo_row_not_an_aborted_credential_check(tmp_path, monkeypatch) -> None:
    import http.client

    class Stub:
        def identity(self) -> str:
            return "audit-merge[bot]"

        def token(self, slug: str) -> str:
            if slug == "owner/broken":
                raise http.client.IncompleteRead(b"partial")  # a body cut short: not a MintError, not an OSError
            return "tok"

    _app_env(monkeypatch, tmp_path / "app.pem")
    monkeypatch.delenv(github_auth.MERGE_IDENTITY_ENV, raising=False)
    rep = merge_enforcement.credential(app=Stub(), targets=[("ok", SLUG), ("broken", "owner/broken")])
    assert [(r["repo"], r["ok"]) for r in rep["repos"]] == [("ok", True), ("broken", False)]
    assert rep["ok"] is False and rep["identity"] == "audit-merge[bot]"
    assert "IncompleteRead" in rep["repos"][1]["detail"]


def test_a_non_mint_identity_failure_is_a_note_not_an_aborted_credential_check(tmp_path, monkeypatch) -> None:
    import http.client

    class Stub:
        def identity(self) -> str:
            raise http.client.IncompleteRead(b"partial")

        def token(self, slug: str) -> str:  # pragma: no cover — never reached
            raise AssertionError("minted after the identity failed")

    _app_env(monkeypatch, tmp_path / "app.pem")
    rep = merge_enforcement.credential(app=Stub(), targets=[("ok", SLUG)])
    assert rep["ok"] is False and rep["repos"] == [] and "IncompleteRead" in rep["note"]


def test_a_non_mint_failure_in_the_check_leaves_the_app_rows_unread_not_an_abort() -> None:
    import http.client

    class Stub:
        def identity(self) -> str:
            raise http.client.IncompleteRead(b"partial")

        def app_id_number(self) -> int | None:
            return None

        def installed_on(self, slug: str) -> bool | None:
            if slug == "owner/broken":
                raise http.client.IncompleteRead(b"partial")
            return True

    rows = [{"repo": "ok", "slug": SLUG}, {"repo": "broken", "slug": "owner/broken"}]
    info = merge_enforcement._app_rows(rows, Stub())
    assert [r["app_installed"] for r in rows] == [True, None]
    assert info["identity"] is None and "IncompleteRead" in info["problem"]


def test_the_credential_command_in_static_mode_mints_nothing(monkeypatch) -> None:
    monkeypatch.setenv(github_auth.MERGE_TOKEN_ENV, "static-" + "s" * 30)
    rep = merge_enforcement.credential(targets=[("demo", SLUG)])
    assert rep["credential"]["kind"] == "static_token" and rep["ok"] is True and rep["repos"] == []
    assert "static-" not in json.dumps(rep)


def test_the_jwt_lifetime_stays_under_githubs_limit() -> None:
    assert merge_app.JWT_BACKDATE_S + merge_app.JWT_LIFETIME_S < 600
    assert timedelta(seconds=merge_app.REFRESH_MARGIN_S) < timedelta(hours=1)


def test_a_reinstalled_app_is_looked_up_again_not_held_to_its_old_installation(app) -> None:
    """pack-ai-code-auditor-b03b72eb7a: the cached installation id was never dropped, so after a reinstall every mint
    went to the dead id and failed `not_installed` until the process restarted."""
    fake, tokens = app["fake"], app["tokens"]
    tokens.token(SLUG)
    real_request = fake.request

    def reinstalled(method, path, *, bearer, body=None):
        if path.startswith("/app/installations/") and int(path.split("/")[3]) not in fake.installed.values():
            fake.calls.append((method, path, bearer, body))
            return 404, {"message": "Not Found"}, None
        return real_request(method, path, bearer=bearer, body=body)

    fake.request = reinstalled
    fake.installed = {SLUG: 5151}
    app["clock"].now += 3600  # the first token has expired
    tok = tokens.token(SLUG)
    assert tok == fake.minted[-1]
    assert [c[1] for c in fake.mints()][-2:] == ["/app/installations/4242/access_tokens",
                                                 "/app/installations/5151/access_tokens"]
    fake.installed = {}  # really uninstalled: one fresh lookup, then the refusal stands
    app["clock"].now += 3600
    with pytest.raises(merge_app.MintError) as err:
        tokens.token(SLUG)
    assert err.value.reason == "not_installed"


def test_one_restricting_layer_omitting_the_app_is_not_a_bypass() -> None:
    listed_in_classic = {"rulesets_read": True, "ruleset_restricts": True, "ruleset_apps": [],
                         "classic_read": True, "classic_apps": ["audit-merge"]}
    listed_in_ruleset = {"rulesets_read": True, "ruleset_restricts": True, "ruleset_apps": [777],
                         "classic_read": True, "classic_apps": ["other-app"]}
    assert merge_enforcement.app_bypass(listed_in_classic, 777, "audit-merge") is False
    assert merge_enforcement.app_bypass(listed_in_ruleset, 777, "audit-merge") is False
    # a layer that can't be judged is unknown, never "omits it" nor "bypassed"
    assert merge_enforcement.app_bypass(listed_in_ruleset, 777, "") is None  # the App's slug unread
    rulesets_unread = {"rulesets_read": False, "ruleset_restricts": True, "ruleset_apps": None,
                       "classic_read": True, "classic_apps": ["audit-merge"]}
    assert merge_enforcement.app_bypass(rulesets_unread, 777, "audit-merge") is None


def test_classic_restrictions_do_not_bind_admins_unless_enforce_admins_is_on() -> None:
    def row(enabled):
        prot = {"restrictions": {"users": [], "teams": [], "apps": [{"slug": "only-app"}]},
                "enforce_admins": {"enabled": enabled}}
        hub = ReadHub({f"/repos/{SLUG}/branches/dev": (200, {"protected": True}),
                       f"/repos/{SLUG}/rules/branches/dev": (200, []),
                       f"/repos/{SLUG}/branches/dev/protection": (200, prot)})
        return merge_enforcement.check_repo("demo", SLUG, hub)

    off = row(False)
    assert off["person_can_merge"] is True
    assert any(a["type"] == "Admin" and a["person"] for a in off["bypass"])
    assert row(True)["person_can_merge"] is False


@pytest.mark.parametrize(
    "bad_path",
    [
        ".evil.example/app",
        "@evil.example/app",
        "//evil.example/app",
        "https://evil.example/app",
        "/repos\\@evil.example/installation",
        "/repos/%5c@evil.example/installation",
        "/app\r\nHost: evil.example",
        "/../app",
        "/%2e%2e/app",
        "/repos/owner/..//installation",
        "/repos/owner#%2f/installation",
        "/@evil.example/app",
    ],
)
def test_github_app_hub_pins_the_api_host_before_attaching_bearer(
    monkeypatch: pytest.MonkeyPatch, bad_path: str
) -> None:
    from auditor import http_open

    sent: list[tuple[str, str | None]] = []

    def spy_urlopen(req, *, timeout: float):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        auth = req.get_header("Authorization") if hasattr(req, "get_header") else None
        sent.append((url, auth))
        raise AssertionError(f"opened {url!r}")

    monkeypatch.setattr(http_open, "urlopen", spy_urlopen)
    hub = merge_app.GitHubAppHub("https://api.github.com")
    with pytest.raises(ValueError):
        hub.request("GET", bad_path, bearer="secret-app-jwt")
    assert sent == []


@pytest.mark.parametrize(
    "bad_api",
    [
        "ftp://api.github.com",
        "https://user:secret@api.github.com",
        "https://api.github.com?x=1",
        "https://api.github.com#frag",
        "https://[::1/api",
        "https://api.github.com/api/../v3",
    ],
)
def test_github_app_hub_refuses_invalid_api_base(bad_api: str) -> None:
    hub = merge_app.GitHubAppHub(bad_api)
    with pytest.raises(ValueError):
        hub.request("GET", "/app", bearer="secret-app-jwt")


def test_github_app_hub_joins_subpath_base_and_refuses_cross_origin_redirect() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    seen: list[tuple[str, str, str | None]] = []
    servers: list[HTTPServer] = []

    def make_handler(tag: str):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((tag, self.path, self.headers.get("Authorization")))
                if self.path == "/api/v3/redirect-foreign":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{servers[1].server_port}/forged")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/api/v3/redirect-escape-prefix":
                    self.send_response(302)
                    self.send_header("Location", "/outside-api")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/api/v3/redirect-same":
                    self.send_response(302)
                    self.send_header("Location", "/api/v3/app")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps({"id": 777 if tag == "primary" else 999, "slug": tag}).encode()
                self.send_response(200 if tag == "primary" else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        return Handler

    servers.append(HTTPServer(("127.0.0.1", 0), make_handler("primary")))
    servers.append(HTTPServer(("127.0.0.1", 0), make_handler("other")))
    for s in servers:
        Thread(target=s.serve_forever, daemon=True).start()
    try:
        hub = merge_app.GitHubAppHub(f"http://127.0.0.1:{servers[0].server_port}/api/v3")
        code, body, _ = hub.request("GET", "/app", bearer="secret-jwt")
        assert code == 200 and body["id"] == 777
        code_same, body_same, _ = hub.request("GET", "/redirect-same", bearer="secret-jwt")
        assert code_same == 200 and body_same["id"] == 777
        assert hub.request("GET", "/redirect-foreign", bearer="secret-jwt") == (0, {}, None)
        assert hub.request("GET", "/redirect-escape-prefix", bearer="secret-jwt") == (0, {}, None)
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
    assert seen[0] == ("primary", "/api/v3/app", "Bearer secret-jwt")
    assert seen[2] == ("primary", "/api/v3/app", "Bearer secret-jwt")
    assert [auth for tag, _p, auth in seen if tag == "other"] == [None]
    assert [auth for _tag, p, auth in seen if p == "/outside-api"] == [None]


def test_a_deeply_nested_json_body_is_unparsable_not_fatal() -> None:
    """A deeply nested reply (``json.loads`` raises RecursionError, not ValueError) is an unreadable body."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    body = b"[" * 100_000 + b"]" * 100_000

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        hub = merge_app.GitHubAppHub(f"http://127.0.0.1:{server.server_port}")
        code, parsed, _ = hub.request("GET", "/app", bearer="secret-jwt")
        assert code == 200 and parsed == {}
    finally:
        server.shutdown()
        server.server_close()


def test_an_installation_id_alone_is_not_configured_so_settings_are_none(monkeypatch) -> None:
    # settings_from_env's docstring: None when neither the ID nor the key file is set. An installation ID
    # alone is not an App configuration, so it must not come back as a populated AppSettings.
    for name in merge_app.APP_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(merge_app.APP_INSTALLATION_ENV, "12345")
    assert merge_app.settings_from_env() is None
