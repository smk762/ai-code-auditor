"""The price of the paired sample: the same units reviewed by every model of a mix (#1636). ``ai-audit mix paired
--dry-run``. It calls no model, and nothing here can run the sample: that needs a person's yes and a runner.

**The question it answers.** On the same code, which confirmed bugs does each model find that another misses? The
nightly split can't say: it gives each unit to one model, so it compares rates between different units and never sees a
miss. A pair on the same units also cancels how hard the units are, so it needs fewer of them.

**The design.** About one unit in 25 yields any finding, so 200 units drawn at random would hold a handful of bugs. So,
once the split has run:

* half are units where the mix confirmed a finding (a test proved it), as many from each finder as there are, at the code
  as it was reviewed. A model is never scored on a bug it found itself, which is what biased the scan-prompt eval;
* half are units the mix reviewed with no finding, to see false alarms. New findings there go through the normal packs;
* every model reviews all of them anew with the same prompt and effort. A match is judged blind to the model;
* a pair is compared on the units where exactly one of the two found the bug (McNemar), over all pairs together. The bugs
  either of the two found itself drop out, so with seven models a pair has about five sevenths of the known bugs.

**The price** is of a stand-in draw, since the confirmed units don't exist yet: units of the repos every model may see,
half of them security-relevant, taken in the order of a hash. A review's cost depends mostly on the shared briefing, so
the real draw should cost about the same. Grok's second ask is in it, at
the rate seen in the trial. Checking the matches is not in it.
"""
from __future__ import annotations

import math
import statistics
from typing import Any

from auditor import hash_deal, job_models, limits
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit

SALT = "finder-paired"
SECOND_ASK = 12 / 31  # of Grok's trial reviews ended early (2026-12-22, outside_models.py), so were asked twice
DISCORDANT = (0.2, 0.4, 0.6)  # the share of known bugs that exactly one of two models finds


def draw(repos: list[RepoConfig], models: tuple[str, ...], n: int) -> list[tuple[CodeUnit, RepoConfig]]:
    """*n* units, half of them security-relevant where there are enough, in the order of their hash."""
    from auditor.batch_review import RISKY
    from auditor.chunker import extract_code_units
    from auditor.llm_cache import unit_key
    from auditor.repo_resolver import resolve_scan_root
    from auditor.repo_scanner import scan_repo

    longest = limits.count("scan.max_unit_chars")
    pools: dict[bool, dict[str, tuple[CodeUnit, RepoConfig]]] = {True: {}, False: {}}
    for repo in repos:
        blocked = job_models.repo_block(repo.name)
        if not repo.enabled or any(blocked(m) for m in models):
            continue
        for f in scan_repo(repo):
            for unit in extract_code_units(repo.name, f):
                if len(unit.raw_text) <= longest:
                    pools[bool(RISKY.search(unit.raw_text))][unit_key(unit, resolve_scan_root(repo))] = unit, repo
    risky, plain = ([pool[k] for k in sorted(pool, key=lambda k: hash_deal.hash_int(SALT, k))]
                    for pool in (pools[True], pools[False]))
    some = plain[:n - min(n // 2, len(risky))]
    return [*risky[:n - len(some)], *some]


def price(repos: list[RepoConfig], *, mix: str = "finders", units: int = 200) -> dict[str, Any]:
    """What the sample would cost on each model of *mix*. KeyError on an unknown mix."""
    from auditor.batch_review import estimate_usd, output_tokens
    from auditor.ecosystem_briefing import build_repo_briefing
    from auditor.llm_client import LLMClient
    from auditor.model_registry import REGISTRY
    from auditor.providers import provider_of
    from auditor.repo_resolver import resolve_scan_root

    models = REGISTRY.mixes[mix].models
    if len(models) < 2:
        raise ValueError(f"paired price requires at least two models in mix {mix}, got {len(models)}")
    chosen = draw(repos, models, units)
    out_tokens = {m: output_tokens(m) for m in models}
    usd = dict.fromkeys(models, 0.0)
    clients: dict[str, tuple[LLMClient, str]] = {}
    for unit, repo in chosen:
        if repo.name not in clients:
            root = resolve_scan_root(repo)
            clients[repo.name] = LLMClient(repo_briefing=build_repo_briefing(repo.name, root)), str(root)
        client, where = clients[repo.name]
        prompt = "".join(b["text"] for b in client.build_prompt_blocks(unit, repo_path=where))
        for m in models:  # xAI is called one unit at a time, at the full price, as the batch review does
            usd[m] += estimate_usd(m, prompt, out_tokens[m]) * (2 * (1 + SECOND_ASK) if provider_of(m) == "xai" else 1)
    pairs = len(models) * (len(models) - 1) // 2
    z = statistics.NormalDist()
    reach = z.inv_cdf(1 - 0.025 / pairs) + z.inv_cdf(0.8) if pairs > 0 else 0.0
    bugs = len(chosen) // 2
    scored = (bugs * (len(models) - 2) // len(models)) if len(models) >= 2 else 0  # for one pair: neither of the two found it
    return {"mix": mix, "asked": units, "units": len(chosen), "repos": len(clients), "reviews": len(chosen) * len(models),
            "usd": {m: round(v, 4) for m, v in usd.items()}, "total_usd": round(sum(usd.values()), 4),
            "known_bugs": bugs, "known_bugs_per_pair": scored,
            "detectable": {str(d): round(min(1.0, reach * math.sqrt(d / scored)), 4) if scored else None
                           for d in DISCORDANT}}


def render(est: dict[str, Any]) -> str:
    lines = [f"Paired sample, {est['mix']} mix: {est['units']} units of {est['repos']} repos, each reviewed by "
             f"{len(est['usd'])} models ({est['reviews']} reviews). Dry run: no model was called.",
             *(f"  {m:<20} ${v:.2f}" for m, v in est["usd"].items()), f"  {'total':<20} ${est['total_usd']:.2f}"]
    if est["units"] < est["asked"]:
        lines.append(f"  only {est['units']} of the {est['asked']} units asked for exist in repos every model may see")
    lines.append(f"With {est['known_bugs']} known bugs in it, {est['known_bugs_per_pair']} of them found by neither model "
                 "of a pair, a pair shows a gap in bugs found of at least:")
    lines += [f"  {v * 100:.0f} points when exactly one of the two finds {float(d):.0%} of them"
              for d, v in est["detectable"].items() if v is not None]
    return "\n".join([*lines, "It answers which bugs a model misses that another finds, which the nightly split can't. "
                              "Checking the matches is not in the price."])
