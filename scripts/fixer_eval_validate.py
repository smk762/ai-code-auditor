"""A1's offline stand-in for validate_patch: the same evidence bar, run inside the fixer's container (#167)."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/src")
os.environ.pop("ANTHROPIC_API_KEY", None)
from auditor import evidence
from auditor.fixer_eval import _snapshot

base, tree, venvs = Path("/base"), Path("/work/repo"), Path("/out/venvs")
before, after = _snapshot(base), _snapshot(tree)
before.pop("src/argus_mask/_version.py", None)
after.pop("src/argus_mask/_version.py", None)  # a stub the checker itself writes
changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
with tempfile.TemporaryDirectory() as tmp:
    def fresh() -> Path:
        d = Path(tmp) / "base"
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(base, d, symlinks=True)
        return d

    res = evidence.python_repro(tree, fresh, [c for c in changed if evidence.is_test_file(c)], cache_dir=venvs)
    d = evidence.decide({"kind": "nightly", "narrative": {"finding_type": "bug"}}, tool="pytest", changed=changed,
                        repro=res)
    failing = [k for k, v in res.patched.items() if v not in ("passed", "skipped")]
    print(f"changed: {changed}\nstatus: {d.status}\nevidence: {d.kind}\nreason: {d.reason}")
    print(f"failing on the patched tree: {failing}\nnotes: {res.notes}")
