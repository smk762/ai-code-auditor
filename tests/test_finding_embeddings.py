"""Finding-pack embeddings in the audit DB (pgvector, #335).

The SQLite tests always run: the feature is off there, and nothing else changes. The Postgres tests run
against ``AI_AUDIT_TEST_PG_URL`` (a pgvector Postgres, e.g. ``timescale/timescaledb-ha:pg16``; CI's
migrations job sets it) and are skipped without it.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from auditor import finding_embeddings as fe
from auditor import gpu_lease
from auditor.agent_pack import AgentCodingPack, rebuild_index, write_pack
from auditor.settings import normalize_database_url

MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261204_0003_finding_embeddings.py"
PG_URL = os.getenv("AI_AUDIT_TEST_PG_URL", "")


# --- what is embedded -------------------------------------------------------------------------------------------

def test_the_embedded_text_keeps_the_issue_and_drops_where_it_was() -> None:
    pack = {
        "narrative": {
            "title": "Unbounded buffer in src/audio/stt.py:42",
            "finding_type": "security",
            "description": "In `voice/bridge/whisper_stt.py` lines 40-55 each chunk is appended to self._buffer "
                           "with no cap (see stt.py:88). A client can stream forever.",
        },
        "governance": {"finding_class": {"id": "unbounded_resource"}},
        "location": {"file_path": "voice/bridge/whisper_stt.py", "line": 42},
    }
    t = fe.finding_text(pack)
    assert "Unbounded buffer" in t and "security · unbounded_resource" in t and "self._buffer" in t
    for gone in ("stt.py", "src/audio", "whisper_stt", "42", "40-55", ":88"):
        assert gone not in t, gone
    assert fe.text_sha(t) == fe.text_sha(fe.finding_text(pack))


def test_the_summary_is_capped() -> None:
    t = fe.finding_text({"narrative": {"title": "t", "description": "word " * 1000}})
    assert len(t) < fe.SUMMARY_CHARS + 20


def test_only_finding_packs_are_embedded() -> None:
    assert fe.is_finding_entry({"kind": "nightly", "layer": "specialist"})
    assert fe.is_finding_entry({"kind": "diff_audit", "layer": "specialist"})
    for kind in ("architecture", "extraction", "class_guard", "module_cycle"):
        assert not fe.is_finding_entry({"kind": kind, "layer": "specialist"})
    assert not fe.is_finding_entry({"kind": "world_model", "layer": "world_model"})


# --- the embedder -----------------------------------------------------------------------------------------------

def test_hash_fallback_vectors_of_unrelated_findings_are_near_orthogonal() -> None:
    """pack-ai-code-auditor-adef00c85c: centred, non-repeating hash bytes, not an all-positive orthant.

    Backfill and any cosine consumer enter through ``embedding_session`` when the embedder is
    local-hash (the default with no Ollama endpoint). Repeated positive sha256 bytes scored
    unrelated findings at ~0.75.
    """
    texts = [
        "Unbounded buffer grows without a cap",
        "SQL injection in the login query",
        "Missing authentication on the admin route",
        "Race on the shared counter",
    ]
    emb = fe.Embedder("local-hash", "local-hash", fe.DIM)
    with fe.embedding_session(emb, caller="t") as embed:
        vecs = embed(texts)
        again = embed([texts[0]])
    assert len(vecs) == len(texts) and again[0] == vecs[0]
    assert fe.DIM > 64
    for vec in vecs:
        assert len(vec) == fe.DIM
        assert abs(sum(v * v for v in vec) - 1.0) < 1e-9
        assert any(v < 0 for v in vec) and any(v > 0 for v in vec)
        # one byte per dimension: a 32-byte digest repeated would make these slices equal
        assert vec[:32] != vec[32:64]
    for i, left in enumerate(vecs):
        for right in vecs[i + 1:]:
            cosine = sum(x * y for x, y in zip(left, right, strict=True))
            assert abs(cosine) < 0.2, cosine


def test_local_hash_is_the_default_and_is_never_matchable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_AUDIT_FINDING_EMBEDDER", raising=False)
    emb = fe.load_embedder()
    assert (emb.provider, emb.dim, emb.matchable) == ("local-hash", fe.DIM, False)
    monkeypatch.setenv("AI_AUDIT_FINDING_EMBEDDER", "ollama")
    monkeypatch.setenv("AI_AUDIT_FINDING_EMBEDDER_ENDPOINT", "http://gpu.invalid:11434/api/embed")
    emb = fe.load_embedder()
    assert emb.identity == "ollama/nomic-embed-text/768/clustering:" and emb.matchable
    assert emb.endpoint == "http://gpu.invalid:11434/api/embed" and emb.prefix == "clustering: "


def test_identity_separates_task_prefixes() -> None:
    """pack-ai-code-auditor-4eff043b96: the prefix picks the vector space, so rows under another prefix never match."""
    plain = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://x")
    clustering = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://x", "clustering: ")
    query = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://x", "search_query: ")
    assert len({plain.identity, clustering.identity, query.identity}) == 3
    assert plain.identity == "ollama/nomic-embed-text/768"


def test_an_embedder_with_another_dimension_is_refused() -> None:
    with pytest.raises(ValueError, match="vector\\(768\\)"):
        with fe.embedding_session(fe.Embedder("ollama", "m", 1024, "http://x"), caller="t"):
            pass


class _Resp:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self.payload


def test_ollama_embeds_under_an_embed_lease_with_the_task_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, posts = [], []

    @contextlib.contextmanager
    def lease(model, *, kind, caller, endpoint, **_kw):
        leases.append((model, kind))
        yield gpu_lease.LeaseGrant(state="granted", endpoint="http://node.invalid:11434/api/embed")

    def post(url, json, timeout):
        posts.append((url, json))
        return _Resp({"embeddings": [[0.1] * fe.DIM for _ in json["input"]]})

    monkeypatch.setattr(gpu_lease, "ollama_lease", lease)
    monkeypatch.setattr(fe.requests, "post", post)
    emb = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://cfg.invalid/api/embed", "clustering: ")
    with fe.embedding_session(emb, caller="t") as embed:
        vecs = embed(["a", "b"])
    assert len(vecs) == 2 and leases == [("nomic-embed-text", gpu_lease.KIND_EMBED)]
    assert posts[0][0] == "http://node.invalid:11434/api/embed"  # where the broker placed it
    assert posts[0][1]["input"] == ["clustering: a", "clustering: b"]


def test_a_refused_lease_or_a_down_node_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    emb = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://cfg.invalid/api/embed")

    @contextlib.contextmanager
    def refused(*_a, **_kw):
        raise gpu_lease.GpuLeaseUnavailable("GPU broker refused embed")
        yield  # pragma: no cover

    monkeypatch.setattr(gpu_lease, "ollama_lease", refused)
    with pytest.raises(fe.EmbedderUnavailable, match="refused"):
        with fe.embedding_session(emb, caller="t"):
            pass

    @contextlib.contextmanager
    def granted(*_a, **_kw):
        yield gpu_lease.LeaseGrant(state="off", endpoint="http://cfg.invalid/api/embed")

    def down(*_a, **_kw):
        raise fe.requests.ConnectionError("connection refused")

    monkeypatch.setattr(gpu_lease, "ollama_lease", granted)
    monkeypatch.setattr(fe.requests, "post", down)
    with pytest.raises(fe.EmbedderUnavailable, match="connection refused"):
        with fe.embedding_session(emb, caller="t") as embed:
            embed(["a"])


def test_a_lease_transport_error_fails_open_and_leaves_no_half_entered_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    emb = fe.Embedder("ollama", "nomic-embed-text", fe.DIM, "http://cfg.invalid/api/embed")

    def unreachable(*_a, **_kw):
        raise fe.requests.ConnectionError("broker down")

    monkeypatch.setattr(gpu_lease, "ollama_lease", unreachable)
    with pytest.raises(fe.EmbedderUnavailable, match="broker down"):
        with fe.embedding_session(emb, caller="t"):
            pass

    exited: list[tuple] = []

    class _Lease:
        def __enter__(self):
            raise fe.requests.Timeout("grant timed out")

        def __exit__(self, *exc_info):
            exited.append(exc_info)
            return False

    monkeypatch.setattr(gpu_lease, "ollama_lease", lambda *_a, **_kw: _Lease())
    with pytest.raises(fe.EmbedderUnavailable, match="grant timed out"):
        with fe.embedding_session(emb, caller="t"):
            pass
    assert exited and exited[0][0] is fe.requests.Timeout  # the lease we could not enter was exited


def test_the_refresh_after_a_scan_is_off_by_default_and_never_raises(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(fe.ENABLE_ENV, raising=False)
    assert fe.refresh_after_emit(tmp_path) is None
    monkeypatch.setenv(fe.ENABLE_ENV, "1")
    monkeypatch.setattr(fe, "backfill", lambda _out: 1 / 0)
    assert "ZeroDivisionError" in fe.refresh_after_emit(tmp_path)["error"]


# --- evidence, not a verdict ------------------------------------------------------------------------------------

# Modules that move a pack, a trust metric or an autonomy level. A semantic match is evidence, not a
# verdict: none of these may read finding embeddings. The #336 gate only annotates evidence; wiring a
# match into one of these paths (#337) edits this list in the same commit.
_VERDICT_MODULES = ("agent_pack", "finding_match", "trust_metrics", "autonomy", "pack_gc", "evidence", "suspension",
                    "revalidate", "class_packs")


def test_no_status_metric_or_autonomy_path_reads_a_semantic_match() -> None:
    root = Path(__file__).resolve().parents[1] / "auditor"
    for mod in _VERDICT_MODULES:
        src = (root / f"{mod}.py").read_text(encoding="utf-8")
        assert "finding_embeddings" not in src, f"auditor/{mod}.py reads finding embeddings; a match is not a verdict"


def test_the_verdict_module_ban_is_not_held_for_a_later_gate() -> None:
    """pack-ai-code-auditor-df0f9ec050: the ban is the design, so this file must not keep an until-an-issue comment."""
    from auditor import workaround

    hits = workaround.scan("ai-code-auditor", Path(__file__).resolve().parents[1],
                           ["tests/test_finding_embeddings.py"])
    assert hits == [], [(h.line, h.title) for h in hits]


# --- SQLite: the feature is off, and nothing else changes ---------------------------------------------------------

def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_0003", MIGRATION)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    return mig


def test_on_sqlite_the_migration_is_a_no_op_and_every_entry_point_says_unavailable(tmp_path: Path) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    mig = _load_migration()
    assert mig.down_revision == "20261118_0002"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
            mig.downgrade()
    assert sa.inspect(engine).get_table_names() == []
    with engine.begin() as conn:
        assert fe.ensure_schema(conn)["available"] is False
    assert fe.status(engine)["available"] is False
    assert fe.backfill(tmp_path, engine=engine)["available"] is False
    assert fe.similar("pack-x", engine=engine) == {"available": False, "dialect": "sqlite", "matches": []}


def test_the_similar_route_on_sqlite_is_unavailable_not_an_error() -> None:
    from auditor import audit_api

    r = TestClient(audit_api.app).get("/audit/packs/pack-nope/similar")
    assert r.status_code == 200 and r.json()["available"] is False and r.json()["matches"] == []
    assert TestClient(audit_api.app).get("/audit/packs/p/similar?before=yesterday").status_code == 422


def test_a_text_query_without_a_repo_searches_every_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """A text has no repo of its own: with repo="" the query used to filter on repo = NULL and match nothing."""
    sent: list[dict] = []

    class _Conn:
        def execute(self, sql, params=None):
            if params is not None:
                sent.append(dict(params))
            return type("R", (), {"all": lambda self: []})()

    class _Eng:
        @contextlib.contextmanager
        def connect(self):
            yield _Conn()

    @contextlib.contextmanager
    def session(emb, *, caller):
        yield lambda texts: [[0.1] * fe.DIM for _ in texts]

    monkeypatch.setattr(fe, "available", lambda conn: True)
    monkeypatch.setattr(fe, "embedding_session", session)
    emb = fe.Embedder("ollama", "fake", fe.DIM, "http://x")
    res = fe.similar(query_text="buffer overflow", engine=_Eng(), embedder=emb)
    assert sent[-1]["any_repo"] is True and res["query"]["repo"] == "*"
    fe.similar(query_text="buffer overflow", repo="r1", engine=_Eng(), embedder=emb)
    assert sent[-1]["any_repo"] is False and sent[-1]["repo"] == "r1"


# --- Postgres with pgvector ---------------------------------------------------------------------------------------

pg = pytest.mark.skipif(not PG_URL, reason="AI_AUDIT_TEST_PG_URL (a pgvector Postgres) is not set")

# Topic vectors: one axis per keyword, so two texts are close exactly when they share a topic.
_TOPICS = ("buffer", "injection", "timeout", "race")


def _topic_vec(t: str) -> list[float]:
    v = [0.0] * fe.DIM
    for i, w in enumerate(_TOPICS):
        if w in t.lower():
            v[i] = 1.0
    v[fe.DIM - 1] = 0.05  # never the zero vector
    return v


@pytest.fixture
def pg_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    engine = sa.create_engine(normalize_database_url(PG_URL))
    with engine.begin() as conn:
        assert fe.ensure_schema(conn)["available"], "AI_AUDIT_TEST_PG_URL needs the vector extension"
    profile = f"t-{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(fe, "_profile", lambda: profile)
    calls: list[list[str]] = []

    @contextlib.contextmanager
    def session(emb, *, caller):
        def embed(texts):
            calls.append(list(texts))
            return [_topic_vec(t) for t in texts]
        yield embed

    monkeypatch.setattr(fe, "embedding_session", session)
    yield engine, tmp_path, profile, calls
    with engine.begin() as conn:
        conn.execute(sa.text(f"DELETE FROM {fe.TABLE} WHERE profile = :p"), {"p": profile})
    engine.dispose()


FAKE = fe.Embedder("ollama", "fake", fe.DIM, "http://x")


def _pack(out: Path, pid: str, *, title: str, repo: str = "r1", path: str = "a.py", status: str = "resolved",
          detected: str = "2026-11-01T00:00:00+00:00", kind: str = "nightly") -> None:
    p = AgentCodingPack(
        work_item_id=pid, kind=kind, priority={"severity": "HIGH", "score": 0.8}, repo={"name": repo},
        location={"file_path": path, "line": 10}, narrative={"title": title, "finding_type": "bug"},
        provenance={"run_id": f"run-{pid}", "detected_at": detected}, status=status,
        status_updated_at=detected.replace("-01T", "-02T"))
    write_pack(p, out, preserve_status=False)


@pg
def test_backfill_embeds_each_finding_pack_once_and_then_only_refreshes_status(pg_env) -> None:
    engine, out, profile, calls = pg_env
    _pack(out, "p1", title="Unbounded buffer growth")
    _pack(out, "p2", title="SQL injection in query", status="open")
    _pack(out, "arch", title="r1: a.py:3", kind="architecture")
    rebuild_index(out)

    first = fe.backfill(out, engine=engine, embedder=FAKE)
    assert (first["finding_packs"], first["embedded"]) == (2, 2)
    again = fe.backfill(out, engine=engine, embedder=FAKE)
    assert (again["to_embed"], again["metadata_updates"]) == (0, 0) and len(calls) == 1

    _pack(out, "p2", title="SQL injection in query", status="resolved")  # a status change: no model call
    rebuild_index(out)
    third = fe.backfill(out, engine=engine, embedder=FAKE)
    assert (third["embedded"], third["metadata_updated"]) == (0, 1) and len(calls) == 1
    with engine.connect() as conn:
        st, resolved = conn.execute(sa.text(f"SELECT status, resolved_at FROM {fe.TABLE} "
                                            "WHERE pack_id = 'p2' AND profile = :p"), {"p": profile}).one()
    assert st == "resolved" and resolved is not None

    _pack(out, "p1", title="Unbounded buffer growth, reworded")  # the title is embedded: re-embed it
    rebuild_index(out)
    assert fe.backfill(out, engine=engine, embedder=FAKE)["embedded"] == 1
    other = fe.Embedder("ollama", "other-model", fe.DIM, "http://x")  # a new embedder re-embeds everything
    assert fe.backfill(out, engine=engine, embedder=other, dry_run=True)["to_embed"] == 2


@pg
def test_similar_finds_an_earlier_resolved_issue_in_another_file_and_filters_in_one_query(pg_env, monkeypatch) -> None:
    engine, out, profile, _ = pg_env
    _pack(out, "old-moved", title="Unbounded buffer in the bridge", path="old/stt.py",
          detected="2026-10-01T00:00:00+00:00")
    _pack(out, "old-same", title="Buffer grows without a cap", path="new/stt.py", detected="2026-10-05T00:00:00+00:00")
    _pack(out, "old-other-topic", title="SQL injection", path="new/stt.py", detected="2026-10-03T00:00:00+00:00")
    _pack(out, "old-open", title="Unbounded buffer again", status="open", detected="2026-10-04T00:00:00+00:00")
    _pack(out, "other-repo", title="Unbounded buffer", repo="r2", detected="2026-10-02T00:00:00+00:00")
    _pack(out, "later", title="Unbounded buffer later", detected="2026-12-01T00:00:00+00:00")
    _pack(out, "new", title="Audio buffer is unbounded", path="new/stt.py", status="open",
          detected="2026-11-15T00:00:00+00:00")
    rebuild_index(out)
    fe.backfill(out, engine=engine, embedder=FAKE)

    res = fe.similar("new", engine=engine)
    assert res["available"] and res["evidence_only"] and res["query"]["repo"] == "r1"
    got = {m["pack_id"]: m for m in res["matches"]}
    assert set(got) == {"old-moved", "old-same"}  # resolved, same repo, earlier, close
    assert got["old-moved"]["same_file"] is False and got["old-same"]["same_file"] is True
    assert got["old-moved"]["distance"] < 0.01

    assert {m["pack_id"] for m in fe.similar("new", engine=engine, statuses=("resolved", "open"))["matches"]} \
        == {"old-moved", "old-same", "old-open"}
    assert "other-repo" in {m["pack_id"] for m in fe.similar("new", engine=engine, repo="*")["matches"]}
    from datetime import datetime, timezone
    windowed = fe.similar("new", engine=engine, after=datetime(2026, 10, 4, tzinfo=timezone.utc))
    assert {m["pack_id"] for m in windowed["matches"]} == {"old-same"}
    # the distance cap: the other topic (distance ~1) is out at the default, in when the cap allows it
    assert "old-other-topic" in {m["pack_id"] for m in fe.similar("new", engine=engine, max_distance=1.5)["matches"]}

    # another profile's rows are invisible, and a pack with no row says so.
    # monkeypatch puts the callable back; a lambda of its value would stay patched
    orig = fe._profile
    with monkeypatch.context() as mp:
        mp.setattr(fe, "_profile", lambda: "someone-else")
        assert fe.similar("new", engine=engine)["embedded"] is False
    assert fe._profile is orig


@pg
def test_local_hash_rows_are_never_matched(pg_env) -> None:
    engine, out, _profile, _ = pg_env
    _pack(out, "h1", title="Unbounded buffer", detected="2026-10-01T00:00:00+00:00")
    _pack(out, "h2", title="Unbounded buffer", status="open", detected="2026-11-01T00:00:00+00:00")
    rebuild_index(out)
    fe.backfill(out, engine=engine, embedder=fe.Embedder("local-hash", "local-hash", fe.DIM))
    res = fe.similar("h2", engine=engine)
    assert res["matchable"] is False and res["matches"] == []


@pg
def test_the_334_queue_pairs_a_resolved_pack_with_a_later_one_the_matcher_misses(pg_env) -> None:
    from auditor import recurrence_labels as rl

    engine, out, _profile, _ = pg_env
    _pack(out, "old", title="Unbounded buffer in the bridge", path="old/stt.py", detected="2026-10-01T00:00:00+00:00")
    _pack(out, "during", title="Unbounded buffer again", path="x/y.py", status="open",
          detected="2026-10-01T12:00:00+00:00")  # before the resolution (10-02): a duplicate, not a return
    _pack(out, "moved", title="Audio buffer is unbounded", path="new/stt.py", status="open",
          detected="2026-11-15T00:00:00+00:00")
    _pack(out, "old2", title="SQL injection in the report query", path="db.py", detected="2026-10-01T00:00:00+00:00")
    _pack(out, "reworded", title="SQL injection in report query builder", path="db.py", status="open",
          detected="2026-11-15T00:00:00+00:00")  # same file, reworded: the matcher's case, never queued
    rebuild_index(out)
    fe.backfill(out, engine=engine, embedder=FAKE)
    q = rl.build_queue(out, engine=engine, embedder=FAKE, sample=10, write=False)
    assert [it["pair_id"] for it in q["items"]] == ["old>moved"]
    assert q["items"][0]["same_file"] is False and set(q["sampled"]) == {"old", "old2"}
    with pytest.raises(ValueError, match="no meaning"):
        rl.build_queue(out, engine=engine, embedder=fe.Embedder("local-hash", "local-hash", fe.DIM))


@pg
def test_the_table_is_a_hypertable_where_timescaledb_is_loaded(pg_env) -> None:
    engine, *_ = pg_env
    with engine.connect() as conn:
        if not fe._timescale_loadable(conn):
            pytest.skip("TimescaleDB is not loaded on this Postgres")
    assert fe.status(engine)["hypertable"] is True


class _NoSettingsConn:
    """A Postgres connection whose role may not read ``shared_preload_libraries`` (no pg_read_all_settings)."""

    class dialect:  # mimics Connection.dialect
        name = "postgresql"

    def __init__(self) -> None:
        self.sql: list[str] = []
        self.savepoints = 0

    @contextlib.contextmanager
    def begin_nested(self):
        self.savepoints += 1
        yield

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        if sql.startswith("SHOW shared_preload_libraries"):
            raise sa.exc.ProgrammingError(sql, {}, Exception('permission denied to examine "shared_preload_libraries"'))
        result = type("R", (), {"scalar": lambda self: 1})
        return result()


def test_ensure_schema_without_permission_to_read_preload_libraries_skips_timescale() -> None:
    """``SHOW shared_preload_libraries`` is refused to a non-superuser: the capability probe used to raise
    (and leave the transaction aborted) instead of answering "not loadable"."""
    conn = _NoSettingsConn()
    out = fe.ensure_schema(conn)
    assert out == {"available": True, "timescale": False}
    assert conn.savepoints >= 1  # the settings probe runs in one (creating an extension may take another)
    assert not any("timescaledb" in s and "CREATE EXTENSION" in s for s in conn.sql)


class _NoCreateConn(_NoSettingsConn):
    """A role that may read settings but not create an untrusted extension (no superuser)."""

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql.startswith("CREATE EXTENSION"):
            self.sql.append(sql)
            raise sa.exc.ProgrammingError(sql, {}, Exception("permission denied to create extension"))
        if sql.startswith("SHOW shared_preload_libraries"):
            self.sql.append(sql)
            return type("R", (), {"scalar": lambda self: "timescaledb"})()
        return super().execute(stmt, params)


def test_ensure_schema_without_permission_to_create_vector_reports_unavailable() -> None:
    """pack-ai-code-auditor-008c9f4147: pgvector listed but not creatable by this role raised (and could abort the
    migration) instead of answering "unavailable" as the contract says."""
    conn = _NoCreateConn()
    out = fe.ensure_schema(conn)
    assert out["available"] is False and "may not create it" in out["reason"]
    assert conn.savepoints == 1 and not any("CREATE TABLE" in s for s in conn.sql)


class _HypertableFailsConn(_NoSettingsConn):
    """TimescaleDB is loadable, but ``create_hypertable`` refuses the table (incompatible data/constraints)."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.depth_at: list[tuple[str, int]] = []

    @contextlib.contextmanager
    def begin_nested(self):
        self.savepoints += 1
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    def execute(self, stmt, params=None):
        sql = str(stmt)
        head = sql.strip()
        if head.startswith("SHOW shared_preload_libraries"):
            self.sql.append(sql)
            return type("R", (), {"scalar": lambda self: "timescaledb"})()
        if head.startswith("SELECT create_hypertable"):
            self.sql.append(sql)
            raise sa.exc.ProgrammingError(sql, {}, Exception("cannot create hypertable"))
        if head.startswith(("CREATE TABLE", "CREATE INDEX")):
            self.sql.append(sql)
            self.depth_at.append((head, self.depth))
            return type("R", (), {"scalar": lambda self: 1})()
        return super().execute(stmt, params)


def test_ensure_schema_runs_its_ddl_in_one_savepoint_so_a_failed_step_leaves_no_partial_schema() -> None:
    """pack-ai-code-auditor-04f860c404: the DDL ran statement by statement with no savepoint, so a failing
    ``create_hypertable`` left the table and indexes already created."""
    conn = _HypertableFailsConn()
    with pytest.raises(sa.exc.DBAPIError):
        fe.ensure_schema(conn)
    ddl = [(sql, depth) for sql, depth in conn.depth_at if sql.startswith(("CREATE TABLE", "CREATE INDEX"))]
    assert len(ddl) == 3, [sql for sql, _ in ddl]
    assert {depth for _, depth in ddl} == {1}  # every statement inside the one schema savepoint


def test_the_documented_similar_query_carries_the_repo_wildcard() -> None:
    """docs/finding-embeddings.md (doc-only check): sample `similar` SQL carries the :any_repo wildcard predicate."""
    doc = (Path(__file__).resolve().parents[1] / "docs" / "finding-embeddings.md").read_text(encoding="utf-8")
    blocks = [b for b in doc.split("```sql")[1:] if "WITH q AS" in b]
    assert len(blocks) == 1
    shown = blocks[0].split("```", 1)[0]
    assert "(:any_repo OR f.repo = :repo)" in shown
    assert "f.repo = :repo AND" not in shown


def test_finding_embeddings_and_locked_install_have_no_workaround_markers() -> None:
    """pack-ai-code-auditor-ee5eab03a4, -5f14d0f27e, -c57e878dba: no stale workaround comments remain."""
    from auditor import workaround

    root = Path(__file__).resolve().parents[1]
    targets = ["auditor/finding_embeddings.py", "scripts/install_locked.sh", "tests/test_image_tools.py"]
    assert workaround.scan("ai-code-auditor", root, targets) == []
