"""An audit run started through the API stops at ``scan.api_run_max_hours`` (config/limits.yaml)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from auditor import api_app, audit_api, limits, locks, proc
from auditor.db import AuditRun, db_session
from tests.test_locks_packs import FakeRedis
from tests.test_proc import _alive

CAP_S = 0.3
KEY = "ai_audit_lock:ecosystem-audit"
# A pipeline that starts a child, says both pids, and waits: only the cap ends it.
HANGS = """import os, subprocess, sys, time
child = subprocess.Popen(["sleep", "120"])
print("scanning repo 3", file=sys.stderr, flush=True)
with open({pids!r} + ".tmp", "w") as f:
    f.write(f"{{os.getpid()}} {{child.pid}}")
os.rename({pids!r} + ".tmp", {pids!r})
time.sleep(120)
"""


def _wait(what, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.02)


class Api:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch):
        self.tmp, self.pids, self.redis = tmp, tmp / "pids", FakeRedis()
        self.client = TestClient(api_app.app)
        self.spawned: list[subprocess.Popen] = []
        self.records = ""  # a status written to the run's row while the pipeline still runs
        real = subprocess.Popen

        def popen(cmd, *a, **k):
            if not str(cmd[-1]).endswith("ecosystem_audit.py"):
                return real(cmd, *a, **k)
            p = real([cmd[0], str(tmp / "pipeline.py")], *a, **k)
            self.spawned.append(p)
            run_id = k["env"]["AI_AUDIT_RUN_ID"]
            assert k["env"]["AI_AUDIT_API_PID"] == str(os.getpid())  # what the pipeline ties itself to
            self.redis.set(KEY, run_id, nx=True)  # what the pipeline's own lock step does
            if self.hangs:  # the cap's clock starts once both processes are up, however loaded the machine
                _wait(self.pids.exists)
            if self.records:
                with db_session() as s:
                    s.execute(update(AuditRun).where(AuditRun.run_id == run_id).values(status=self.records))
            return p

        monkeypatch.setattr(audit_api.subprocess, "Popen", popen)
        monkeypatch.setattr(locks.redis, "from_url", lambda *a, **k: self.redis)
        monkeypatch.setattr(limits, "SHARED", tmp / "limits.yaml")
        self.cap(CAP_S / 3600)
        self.pipeline(HANGS.format(pids=str(self.pids)), hangs=True)

    def cap(self, value: object) -> None:
        (self.tmp / "limits.yaml").write_text(f"scan:\n  api_run_max_hours: {value}\n", encoding="utf-8")

    def pipeline(self, text: str, hangs: bool = False) -> None:
        self.hangs = hangs
        (self.tmp / "pipeline.py").write_text(text, encoding="utf-8")

    def start(self) -> str:
        r = self.client.post("/audit/run")
        assert r.is_success, r.text
        return r.json()["run_id"]

    def finished(self, run_id: str) -> dict:
        """The run as the API gives it once its thread is done with it."""
        for t in threading.enumerate():
            if t.name == f"audit-{run_id[-12:]}":
                t.join(20)
                assert not t.is_alive(), "the run was not stopped"
        return self.client.get(f"/audit/runs/{run_id}").json()


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    a = Api(tmp_path, monkeypatch)
    yield a
    for p in a.spawned:  # a failed test leaves nothing running
        if p.poll() is None:
            proc.kill_group(p)


def test_the_cap_stops_the_pipeline_and_its_child_and_says_timed_out(api: Api) -> None:
    run_id = api.start()
    run = api.finished(run_id)
    pids = [int(x) for x in api.pids.read_text().split()]
    assert len(pids) == 2
    _wait(lambda: not any(_alive(p) for p in pids), 5)
    assert run["status"] == "timed_out" and run["finished_at"]
    assert "h cap (scan.api_run_max_hours in config/limits.yaml)" in run["errors"][0]
    assert "scanning repo 3" in run["errors"][1]
    # and wherever else a run's status is read
    assert next(r for r in api.client.get("/audit/runs").json() if r["run_id"] == run_id)["status"] == "timed_out"
    assert "timed_out" in api.client.get(f"/audit/reports/{run_id}").json()["detail"]
    assert 'event: terminal\ndata: {"status": "timed_out"}' in api.client.get(f"/audit/runs/{run_id}/stream").text
    assert api.client.post(f"/audit/runs/{run_id}/cancel").status_code == 409
    assert api.client.delete(f"/audit/runs/{run_id}").status_code == 204
    assert api.client.get(f"/audit/runs/{run_id}").status_code == 404


def test_output_cut_inside_a_character_is_still_a_time_out(api: Api) -> None:
    cut = HANGS.replace("child = ", r"os.write(2, b'scanning \xe2\x80'); child = ", 1).replace("print(", "0 and print(")
    api.pipeline(cut.format(pids=str(api.pids)), hangs=True)
    run = api.finished(api.start())
    assert run["status"] == "timed_out" and "scanning" in run["errors"][1]


@pytest.mark.skipif(sys.platform != "linux", reason="prctl")
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGKILL])
def test_the_pipeline_ends_with_the_api_however_that_ends(tmp_path: Path, sig: signal.Signals) -> None:
    """The pipeline is in a session of its own, so no signal to the API or its terminal reaches it by itself."""
    pid = tmp_path / "pid"
    child = ("import os, sys, time; from auditor.proc import end_with_parent; end_with_parent(int(sys.argv[1])); "
             "open(sys.argv[2] + '.tmp', 'w').write(str(os.getpid())); os.rename(sys.argv[2] + '.tmp', sys.argv[2]); "
             "time.sleep(120)")
    parent = ("import os, signal, subprocess, sys, threading, time\n"
              "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"  # as under nohup: the child inherits it
              "run = lambda: subprocess.Popen([sys.executable, '-c', sys.argv[1], str(os.getpid()), sys.argv[2]],"
              " start_new_session=True).wait(timeout=120)\n"
              "threading.Thread(target=run, daemon=True).start()\n"
              "while not os.path.exists(sys.argv[2]): time.sleep(0.02)\n"
              "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
              "open(sys.argv[2] + '.ready', 'w').close()\n"
              "time.sleep(120)")
    api = subprocess.Popen([sys.executable, "-c", parent, child, str(pid)], stderr=subprocess.DEVNULL,
                           cwd=Path(__file__).resolve().parents[1])
    try:
        _wait((tmp_path / "pid.ready").exists)
        pipeline = int(pid.read_bytes())
        assert _alive(pipeline)
        api.send_signal(sig)
        _wait(lambda: not _alive(pipeline))
    finally:
        api.kill()
        proc.release(api)


def test_a_pipeline_whose_api_is_already_gone_does_not_start_work() -> None:
    r = subprocess.run([sys.executable, "-c", "from auditor.proc import end_with_parent; end_with_parent(1 << 30)"],
                       cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "has ended" in r.stderr


def test_the_next_run_starts_after_a_timed_out_one(api: Api) -> None:
    first = api.start()
    assert api.finished(first)["status"] == "timed_out"
    assert KEY not in api.redis.store  # the killed pipeline can't free its lock; the next would be refused for 2 h
    assert api.client.get("/audit/health").json()["active_run_id"] is None
    api.cap(8)
    api.pipeline("")
    second = api.start()
    run = api.finished(second)
    assert run["status"] == "completed" and run["errors"] == []


def test_a_cancelled_runs_lock_is_freed_too(api: Api) -> None:
    api.cap(8)
    api.pipeline("import time; time.sleep(120)")
    run_id = api.start()
    _wait(lambda: api.spawned)
    assert api.client.post(f"/audit/runs/{run_id}/cancel").json()["status"] == "cancelled"
    assert api.finished(run_id)["status"] == "cancelled"
    assert KEY not in api.redis.store


def test_a_pipeline_that_ended_is_judged_by_its_exit_code_not_by_a_child_it_left(api: Api) -> None:
    """The child holds the pipeline's stderr open, so the wait runs to the cap though the work was done."""
    # hangs=True: the clock starts once the child is up, so only the pipeline's own exit has to fit in the cap
    api.pipeline(f"import subprocess; subprocess.Popen(['sleep', '120']); open({str(api.pids)!r}, 'w').close()", hangs=True)
    api.cap(3 / 3600)
    assert api.finished(api.start())["status"] == "completed"


@pytest.mark.parametrize("status", ["cancelled", "success"])
def test_a_result_recorded_before_the_stop_is_kept(api: Api, status: str) -> None:
    api.records = status
    assert api.finished(api.start())["status"] == status


def test_a_started_run_answers_202(api: Api) -> None:
    api.pipeline("raise SystemExit(0)\n")
    r = api.client.post("/audit/run")
    assert r.status_code == 202, r.text
    api.finished(r.json()["run_id"])


@pytest.mark.parametrize("value", ["0", "-1", "8h", "null", ".inf"])
def test_a_bad_cap_starts_no_run(api: Api, value: str) -> None:
    api.cap(value)
    r = api.client.post("/audit/run")
    assert r.status_code == 500 and "scan.api_run_max_hours" in r.json()["detail"]
    assert api.spawned == []
    assert api.client.get("/audit/health").json()["active_run_id"] is None


def test_the_default_is_eight_hours() -> None:
    assert limits.SPEC["scan.api_run_max_hours"][1] == 8.0


def test_a_failed_runs_output_keeps_its_end_without_host_folders(api: Api) -> None:
    api.pipeline("import sys\nsys.exit('File \"/srv/somewhere/private/step.py\", line 3\\nValueError: bad row at '\n"
                 "         'https://u:pw@db.internal/x')\n")
    run = api.finished(api.start())
    said = run["errors"][0]
    assert run["status"] == "failed" and said.startswith("Pipeline exit 1: ")
    assert 'File "step.py", line 3' in said and "ValueError: bad row" in said
    assert "/srv/" not in said and "db.internal" not in said and "pw" not in said


def test_a_failed_runs_whole_output_is_in_the_log(api: Api, caplog) -> None:
    """The record keeps the last 2000 characters; the first cause of a long traceback is before them."""
    api.pipeline("import sys\nsys.exit('KeyError: first cause\\n' + 'frame at https://u:s3cret@h/x\\n' * 300 + 'last line')\n")
    run_id = api.start()
    said = api.finished(run_id)["errors"][0]
    assert said.endswith("last line") and 1500 < len(said) < 2100 and "first cause" not in said
    record = next(r.getMessage() for r in caplog.records if run_id in r.getMessage() and "its output" in r.getMessage())
    assert "KeyError: first cause" in record and "last line" in record and "s3cret" not in record
