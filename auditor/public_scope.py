"""Which text of which repo an outside model may judge: public, opted in and past the opsec gate (the rules are in
``auditor/outside_models.py``). Apart from the client, because it reads the wiki's gate and through it most of the app.
"""
from __future__ import annotations

from collections.abc import Callable

from auditor import model_scope

PUBLIC = "public"


class PublicScope:
    """Whether a piece of text from a repo may be sent to an outside model."""

    def __init__(self, *, visibility: Callable[[str], str | None] | None = None,
                 denylist: list[str] | None = None, repos: list[str] | None = None,
                 opted_in: Callable[[str], bool] | None = None):
        from wiki import public

        # allow_outside_models in config/ecosystem.yaml (auditor/model_scope.py): off for every repo by default.
        self._opted_in = opted_in or model_scope.opted_in
        self._opt: dict[str, bool] = {}
        if visibility is None:
            from auditor.github_auth import github_token

            token = github_token()
            visibility = lambda r: public.github_visibility(r, token)
        if repos is None:
            from auditor.config import load_ecosystem_config

            repos = [r.name for r in load_ecosystem_config().repos]
        self._lookup = visibility
        self._vis: dict[str, str | None] = {}
        # Raises without a deny-list: fail closed, as the public export does.
        self.denylist = public.load_denylist() if denylist is None else denylist
        if not any(t.strip() for t in self.denylist):  # the gate skips blank entries: they filter nothing
            raise ValueError("outside models need a non-empty opsec deny-list")
        self.private_names = public.private_repo_names({r: self.visibility(r) for r in repos})

    def visibility(self, repo: str) -> str | None:
        if repo not in self._vis:
            self._vis[repo] = self._lookup(repo)
        return self._vis[repo]

    def refusal(self, repo: str, text: str) -> str | None:
        """Why *text* from *repo* may not be sent, or None. The reason never quotes the match."""
        from wiki.public import gate

        if not repo or self.visibility(repo) != PUBLIC:
            return "repo not public"
        if repo not in self._opt:
            self._opt[repo] = bool(self._opted_in(repo))
        if not self._opt[repo]:
            return "repo not opted in"
        hit = gate(text, self.denylist, self.private_names)
        return f"opsec gate: {hit[0]}" if hit else None
