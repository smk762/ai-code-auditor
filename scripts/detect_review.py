"""Detection test, reviewer half (#167): the diff audit as configured, on one merged PR, in an offline container."""
import dataclasses
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "/src")
from auditor.config import RepoConfig
from auditor.diff_auditor import run_diff_audit
from auditor.llm_client import LLMClient

repo, diff = Path("/work/repo"), Path("/work/pr.diff").read_text()
subprocess.run(["git", "init", "-q", str(repo)], check=False)
llm = LLMClient()
res = run_diff_audit(RepoConfig(name="argus-mask", path=str(repo)), diff, llm=llm)
units = [f"{u.file_path}:{u.start_line}-{u.end_line}" if hasattr(u, "start_line") else str(u.file_path)
         for u in res.units_analyzed]
print("@@" + json.dumps({"model": llm.model, "units": units,
                         "findings": [dataclasses.asdict(f) if dataclasses.is_dataclass(f) else f.model_dump()
                                      for f in res.findings]}, default=str))
