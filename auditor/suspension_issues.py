"""One P0 issue per automatic suspension (#273): what failed, how it lifts, and by when.

An automatic suspension stops every agent's PRs, so what caused it is P0: the work it holds waits on it. After the
nightly gates (``suspension.auto_suspend_quietly``) this step makes sure each active automatic suspension has an open
issue in this repo labelled P0, and closes the issue of each one that was lifted, saying how. The issue is found by its
suspension id in the title, so the step can run any number of times; one closed by hand while its suspension still
holds is reopened, since closing the issue doesn't lift anything.

The issue names gates, values and the way out, never a finding's detail: this repo is public. A suspension a person
made (``ai-audit autonomy suspend``) gets no issue: that person already knows why.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auditor import suspension

logger = logging.getLogger(__name__)

LABEL = "P0"
REPO = "ai-code-auditor"
TITLE_MARK = "Autonomy suspended"

Call = Callable[..., Any]  # (method, path, body=None) -> the decoded JSON reply


_SUS_ID_RE = re.compile(r"\((sus-[0-9a-f]+)\)")


def _title(sus: dict[str, Any]) -> str:
    gates = ", ".join(sus.get("gates") or []) or "a zero-tolerance gate"
    return f"{TITLE_MARK} ({sus['id']}): {gates} failed"


def _suspension_id(title: Any) -> str | None:
    """Extract the suspension id from an issue title built by :func:`_title`."""
    m = _SUS_ID_RE.search(str(title or ""))
    return m.group(1) if m else None


def _pct(v: Any) -> str:
    return f"{v:.1%}" if isinstance(v, (int, float)) else "—"


def body(sus: dict[str, Any], gates_report: dict[str, Any] | None) -> str:
    """The issue text: each gate that suspended it, the deadline and the way out."""
    from auditor import github_schema

    gates = {g.get("id"): g for g in (gates_report or {}).get("gates") or [] if isinstance(g, dict)}
    rows = []
    for gid in sus.get("gates") or []:
        g = gates.get(gid) or {}
        rows.append(f"| `{gid}` | {g.get('description', '')} | {_pct(g.get('value'))} (n={g.get('n', '—')}) | "
                    f"{g.get('op', '')} {_pct(g.get('threshold'))} | {g.get('status', 'unknown')} |")
    due = suspension.due(sus)
    problem = "\n\n".join([
        (f"Every agent's PRs are held at `report` since {sus.get('at')}: suspension `{sus['id']}`, scope "
         f"`{sus.get('repo')}/{sus.get('finding_class')}/{sus.get('agent')}`."),
        "\n".join(["| Gate | Measures | Value | Bar | Status |", "| --- | --- | --- | --- | --- |", *rows]),
        (f"**Due {due.date().isoformat() if due else 'unknown'}** ({suspension.DEADLINE.days} days). Past that, the "
         "watchdog fails `suspension:overdue`."),
    ])
    how_it_lifts = (
        "A zero-tolerance gate failing means a checker is broken or the eval measuring it is. Find "
        "which, and fix that: never the seed, so the miss can't simply be tuned away. The evals behind these gates "
        "re-run every night while the suspension holds. The first night every gate it names passes on a run measured "
        "after the suspension, it lifts by itself and this issue closes. By hand, after a fresh gate run: "
        f"`ai-audit autonomy resume --id {sus['id']} --reason \"...\"`."
    )
    return github_schema.render_issue_body(
        github_schema.IssueDocument(
            problem=problem,
            type="ops-incident",
            priority="P0",
            areas=("autonomy",),
            status="open",
            linked=(f"suspension:{sus['id']}",),
            extra_sections=(("How it lifts", how_it_lifts),),
            references=("Gates page: `/ui/trust/gates`", "Code: `auditor/suspension.py`"),
        )
    )


def _github() -> tuple[str, Call] | None:
    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token
    from auditor.merge_trust import github_slug

    token, slug = github_token(), github_slug(REPO)
    if not token or not slug:
        return None
    return slug, GitHubHub(token)._call


def _ours(call: Call, slug: str) -> list[dict[str, Any]]:
    """Every issue (open or closed) labelled P0 that this step made, newest first."""
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        got = call("GET", f"/repos/{slug}/issues?state=all&labels={LABEL}&per_page=100&page={page}") or []
        out += [i for i in got if not i.get("pull_request") and str(i.get("title", "")).startswith(TITLE_MARK)]
        # state=all only grows. A full page is not the end: stopping after a fixed count dropped older
        # issues this step made, and the next run opened duplicates. Stop only when a page comes back short.
        if len(got) < 100:
            return out
        page += 1
        # A reply that is always full is not a list we can finish. Refuse it rather than hang the night
        # or hand back a cut list as every issue.
        if page > 1000:
            raise RuntimeError(f"{slug}: more than 1000 pages of P0 issues; refusing a truncated list")


def sync(output_dir: str | Path, *, gates_report: dict[str, Any] | None = None,
         github: tuple[str, Call] | None = None) -> dict[str, list[str]]:
    """Open (or reopen) the P0 issue of each active automatic suspension; close the issue of each lifted one."""
    from auditor.profile import refuse

    refuse("suspension P0 issues on GitHub")  # public or suite-only (auditor/profile.py)
    gh = github or _github()
    done: dict[str, list[str]] = {"opened": [], "reopened": [], "closed": [], "errors": []}
    if gh is None:
        done["errors"].append("no GitHub token or no GitHub mirror for this repo")
        return done
    slug, call = gh
    issues = _ours(call, slug)

    def find(sus_id: str) -> dict[str, Any] | None:
        return next((i for i in issues if _suspension_id(i.get("title")) == sus_id), None)

    live = [s for s in suspension.active(output_dir)
            if s["id"] != suspension.UNREADABLE and str(s.get("by", "")).startswith("auto:")]
    for sus in live:
        try:
            issue = find(sus["id"])
            if issue is None:
                from auditor import secret_screen

                where = f"suspension issue {sus['id']}"  # leaves the host (#759 task 3)
                made = call("POST", f"/repos/{slug}/issues",
                            {"title": secret_screen.redact(_title(sus), where=where),
                             "body": secret_screen.redact(body(sus, gates_report), where=where), "labels": [LABEL]})
                done["opened"].append(f"#{made.get('number')}")
            elif issue.get("state") == "closed":
                n = issue["number"]
                call("PATCH", f"/repos/{slug}/issues/{n}", {"state": "open"})
                call("POST", f"/repos/{slug}/issues/{n}/comments",
                     {"body": f"Reopened: suspension `{sus['id']}` still holds. Closing the issue lifts nothing."})
                done["reopened"].append(f"#{n}")
        except Exception as exc:  # one issue failing never stops the others; reported and logged
            logger.exception("suspension issue for %s failed", sus["id"])
            done["errors"].append(f"{sus['id']}: {type(exc).__name__}: {str(exc)[:200]}")
    held = {s["id"] for s in suspension.active(output_dir)}
    lifted = suspension.resumed(output_dir)
    for issue in issues:
        sus_id = _suspension_id(issue.get("title"))
        if issue.get("state") != "open" or not sus_id or sus_id in held or sus_id not in lifted:
            continue
        r, n = lifted[sus_id], issue["number"]
        try:
            from auditor import secret_screen

            text = (f"Lifted {r.get('at')} by `{r.get('by')}`: {r.get('reason')} (gates evaluated "
                    f"{r.get('gates_at')}).")
            # Close first. A lift comment posted before a failed PATCH survives, the issue stays
            # open, and the next run posts the note again.
            call("PATCH", f"/repos/{slug}/issues/{n}", {"state": "closed", "state_reason": "completed"})
            call("POST", f"/repos/{slug}/issues/{n}/comments",  # leaves the host (#759 task 3), as the open path
                 {"body": secret_screen.redact(text, where=f"suspension issue {sus_id}")})
            done["closed"].append(f"#{n}")
        except Exception as exc:  # one issue failing never stops the others; reported and logged
            logger.exception("closing suspension issue #%s failed", n)
            done["errors"].append(f"#{n}: {type(exc).__name__}: {str(exc)[:200]}")
    return done


def sync_quietly(output_dir: str | Path) -> str:
    """The nightly step after the kill switch. Never raises."""
    import json

    from auditor.profile import ProfileRefused

    unread = ""
    try:
        why = ""
        try:
            rep = json.loads((Path(output_dir) / "trust_eval.json").read_text(encoding="utf-8"))
            if not isinstance(rep, dict):
                why = "not a JSON object"
        except FileNotFoundError:  # no gate run yet
            rep = None
        except (OSError, ValueError) as exc:
            why = f"{type(exc).__name__}: {exc}"
        if why:
            # The issues still open and close (that follows the suspension records, not this report), but a new
            # one names its gates without their values: say so, or the night reads as if the report were there.
            logger.warning("suspension issues: trust_eval.json could not be read: %s", why)
            rep, unread = None, "gates report unreadable (trust_eval.json): a new issue names its gates only"
        done = sync(output_dir, gates_report=rep)
    except ProfileRefused as exc:
        return f"skipped: {exc}"
    except Exception as exc:  # reported with its traceback, never fatal to the nightly run
        logger.exception("suspension issues failed")
        return f"failed: {exc}"
    return ", ".join([*(f"{k} {' '.join(v)}" for k, v in done.items() if v), *([unread] if unread else [])]) \
        or "nothing to do"
