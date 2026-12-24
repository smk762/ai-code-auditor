"""Whether GitHub reports a repo public: the one lookup, apart from the wiki's public export (``wiki/public.py``,
which re-exports it) so ``auditor/model_scope.py`` can ask it without importing the export and through it most of
the app. Imports only the credential helper and the http(s)-only opener."""
from __future__ import annotations

import json

OWNER = "smk762"


def github_visibility(repo: str, token: str = "") -> str | None:
    """'public' / 'private' from the GitHub API; None if the lookup fails (treated as private)."""
    import http.client
    import urllib.error

    from auditor import http_credential, http_open

    req = http_credential.request(f"https://api.github.com/repos/{OWNER}/{repo}", bearer=token,
                                  headers={"Accept": "application/vnd.github+json", "User-Agent": "ai-code-auditor"})
    try:
        with http_open.urlopen(req, timeout=15) as resp:
            raw = resp.read(1 * 1024 * 1024 + 1)
        if len(raw) > 1 * 1024 * 1024:
            return None
        said = json.loads(raw.decode("utf-8"))
        return said.get("visibility") if isinstance(said, dict) else None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):  # HTTPException: a reply cut short
        return None
