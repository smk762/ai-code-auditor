"""``auditor.change_kinds``: which of a patch's paths are tests, docs/config, or code."""
from __future__ import annotations

from auditor.change_kinds import classify_changes


def test_a_source_file_named_like_a_license_or_dockerfile_is_code() -> None:
    # pack-ai-code-auditor-3ede6dda44: the LICENSE/NOTICE/Dockerfile rule took any suffix, so these were
    # non_code, and a patch touching only them could resolve as a docs/config change with no test.
    code = ["auditor/license_check.py", "src/notice.ts", "notices/notice_service.py", "tools/dockerfile_lint.py"]
    non_code = ["LICENSE", "LICENSE.md", "NOTICE.txt", "Dockerfile", "Dockerfile.dev", "docs/CODEOWNERS",
                ".gitignore"]
    ch = classify_changes(code + non_code)
    assert ch["code"] == code
    assert ch["non_code"] == non_code
