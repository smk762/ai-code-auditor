"""How a repro test reaches the code (#696): recorded with a repro resolution, read by nothing that decides."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from auditor import repro_reach
from tests.test_evidence import FIX, NEW_TEST, _post, mono  # noqa: F401  (mono is a fixture)

# The #696 oracle's shapes, cut down: forge's store called with a run id no caller sends (function), realms' URL
# opener standing in for a proxy's HTML 502 (seam), and a route reached through the app (entry).
FORGE = '''
import pytest
from argus_forge.server.jobs import RunStore, RunState

@pytest.mark.parametrize("run_id", ["../escaped", ""])
def test_store_confines_every_path(tmp_path, run_id):
    store = RunStore(tmp_path / "a")
    store.save(RunState(run_id=run_id))
'''
REALMS = '''
import k8s

class _Opener:
    def __init__(self, f):
        self.open = f

def test_a_non_json_error_body_still_returns_the_status(monkeypatch):
    def refuse(url, timeout):
        raise OSError(url)
    monkeypatch.setattr(k8s, "_OPENER", _Opener(refuse))
    assert k8s.http_json("http://127.0.0.1:1/health")[0] == 502
'''
ROUTE = '''
from fastapi.testclient import TestClient
from app import create_app

def _client():
    return TestClient(create_app())

def test_a_bad_id_is_404():
    assert _client().get("/run/..").status_code == 404

def test_through_a_fixture(client):
    assert client.post("/x").status_code == 400

def test_the_cli(capsys):
    from app.cli import main
    main(["--bad"])

def test_a_fake_service(tmp_path):
    fake = FakePuppet()
    assert score(fake.client(), -0.3)

def test_env(monkeypatch):
    monkeypatch.setenv("LIMIT", "-1")
    assert limit() == 0
'''


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for rel, text in {"tests/test_forge.py": FORGE, "tests/test_k8s.py": REALMS, "tests/test_routes.py": ROUTE,
                      "web/a.test.ts": "it('x', () => {})\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    return tmp_path


def test_each_test_gets_its_shape(tree: Path) -> None:
    assert repro_reach.shapes_of(tree, [
        "tests/test_forge.py::test_store_confines_every_path[../escaped]",
        "tests/test_k8s.py::test_a_non_json_error_body_still_returns_the_status",
        "tests/test_routes.py::test_a_bad_id_is_404", "tests/test_routes.py::test_through_a_fixture",
        "tests/test_routes.py::test_the_cli", "tests/test_routes.py::test_a_fake_service",
        "tests/test_routes.py::test_env",
    ]) == {
        "tests/test_forge.py::test_store_confines_every_path[../escaped]": "function",
        "tests/test_k8s.py::test_a_non_json_error_body_still_returns_the_status": "seam",
        "tests/test_routes.py::test_a_bad_id_is_404": "entry",      # through a module helper
        "tests/test_routes.py::test_through_a_fixture": "entry",
        "tests/test_routes.py::test_the_cli": "entry",
        "tests/test_routes.py::test_a_fake_service": "seam",
        "tests/test_routes.py::test_env": "seam",
    }


def test_what_cannot_be_read_is_unknown_and_nothing_outside_the_tree_is_read(tree: Path, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("outside") / "test_x.py"
    outside.write_text("def test_x():\n    main()\n")
    (tree / "tests" / "test_link.py").symlink_to(outside)
    assert set(repro_reach.shapes_of(tree, [
        "web/a.test.ts::x", "tests/test_gone.py::test_a", "tests/test_forge.py::test_missing",
        "../outside/test_x.py::test_x", "/etc/test_x.py::test_x", "tests/test_link.py::test_x",
    ]).values()) == {"unknown"}


def test_a_resolution_takes_its_strongest_shape_and_keeps_the_claim(tree: Path) -> None:
    rec = repro_reach.record(tree, ["tests/test_forge.py::test_store_confines_every_path[]",
                                    "tests/test_k8s.py::test_a_non_json_error_body_still_returns_the_status"],
                             "  POST /run/{id} passes the id straight to save()  " + "x" * 2000)
    assert rec["test"] == "seam" and len(rec["tests"]) == 2
    assert rec["claim"].startswith("POST /run/{id}") and len(rec["claim"]) == repro_reach.MAX_CLAIM_CHARS
    assert repro_reach.record(tree, [], "")["test"] == "unknown"


def test_endpoint_records_the_reach_of_a_repro_resolution(mono) -> None:  # noqa: F811
    from auditor.agent_pack import load_pack

    claim = "add() is called by the /sum route with the two query values"
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], way_in=claim)  # bare: the one pack's
    assert body["pack"]["evidence"] == "repro", body["pack"]
    reach = load_pack(mono["out"], mono["pack"])["verification"]["evidence"]["reach"]
    assert reach == {"test": "function", "tests": {"svc/tests/test_calc.py::test_add": "function"}, "claim": claim}


def test_endpoint_refuses_a_way_in_for_a_pack_not_in_the_request(mono) -> None:  # noqa: F811
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    resp = TestClient(app).post("/audit/validate_patch", json={
        "repo": "mono", "patch": FIX, "pack_id": mono["pack"], "way_in": {"pack-other": "a route"}})
    assert resp.status_code == 422 and "way_in names packs not in this request" in resp.text


def test_nothing_that_decides_reads_the_reach() -> None:
    """Record only: on #696's oracle the shape didn't separate reachable from latent, so no status, evidence kind,
    gate, trust metric, retention set or merge decision may read it."""
    root = Path(repro_reach.__file__).resolve().parent
    reads = re.compile(r"""repro_reach|\[\s*["']reach["']\s*\]|\.get\(\s*["']reach["']""")
    writers = {"audit_api.py": {"from auditor import repro_reach", "repro_reach.record(",
                                "d.evidence[\"reach\"] ="}}
    for f in sorted([*root.glob("*.py"), *(root.parent / "scripts").glob("*.py")]):
        if f.name == "repro_reach.py":
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if reads.search(line) and not line.lstrip().startswith("#") and "``repro_reach``" not in line:
                assert any(w in line for w in writers.get(f.name, ())), f"{f.name} reads reach: {line.strip()}"
