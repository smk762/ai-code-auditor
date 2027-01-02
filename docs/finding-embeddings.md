# Finding embeddings (pgvector)

Every finding pack gets an embedding in the audit DB, next to the facts a recurrence question filters by.
One SQL query can then ask: *resolved packs in this repo, detected before this one, within cosine distance
d of it.* Tracked in epic #333; this page covers #335 (the table, the embedder, the backfill, the query).

**Status: evidence, not a verdict.** Semantic matches are shown, not counted. They change no pack status,
no `recurrence_rate`, no dedupe and no autonomy level until a labelled precision gate (#336) passes.
`test_finding_embeddings::test_no_status_metric_or_autonomy_path_reads_a_semantic_match` holds that line.
One exception reaches agents, as advice only: [the brief trial](#the-brief-trial).

## Why

The trust metrics count an issue as a *recurrence* (a fix that didn't hold) only when it comes back in the
**same file** with a title that shares enough words (`auditor/finding_match.py`, Jaccard ≥ 0.3). If the code
moved, was split, or the model reworded the finding, it counts as new. That error runs in the unsafe
direction: an undercounted `recurrence_rate` can let an agent earn autonomy on fixes that didn't hold.

## How it works

```
pack YAML ──finding_text()──▶ "title\nfinding_type · class\nsummary without paths or line numbers"
          ──Ollama nomic-embed-text (768d, "clustering: " prefix), under a GPU lease──▶ vector
          ──upsert──▶ finding_embeddings (Postgres + pgvector; a TimescaleDB hypertable on detected_at)
```

| Column | |
|---|---|
| `pack_id`, `detected_at` | primary key; `detected_at` is the hypertable's time column (30-day chunks) |
| `profile`, `repo`, `file_path`, `kind`, `finding_class`, `title`, `status`, `severity`, `resolved_at` | the filters, refreshed from `INDEX.json` on every backfill |
| `embedder` | `provider/model/dim`: a query only compares rows from the same embedder |
| `text_sha` | the embedded text's hash, so `--recheck` re-embeds only what changed |
| `embedding` | `vector(768)` |

The query (`auditor/finding_embeddings.py::similar`) is a single statement. For a pack, `:embedder` is read first
from the same row the query vector comes from (the pack's latest), so the two can't be from different embedders; a
`local-hash` anchor returns no matches. Shown for one repo: the code's repo line is `(:any_repo OR f.repo = :repo)`,
and `--repo '*'` sets `:any_repo` rather than binding `*` as a repo name.

```sql
WITH q AS (SELECT embedding AS v FROM finding_embeddings
           WHERE pack_id = :id AND profile = :profile ORDER BY detected_at DESC LIMIT 1)
SELECT f.pack_id, f.title, f.file_path, f.status, f.embedding <=> q.v AS distance
FROM finding_embeddings f, q
WHERE f.profile = :profile AND f.embedder = :embedder AND f.pack_id <> :id
  AND (:any_repo OR f.repo = :repo) AND f.status = ANY(:statuses)
  AND f.detected_at < :before AND f.detected_at >= :after   -- TimescaleDB skips chunks outside the window
  AND f.embedding <=> q.v <= :max_distance
ORDER BY distance LIMIT :k;
```

It uses an exact scan, with no ANN index. At a few thousand rows the scope index (`profile, repo, status,
detected_at`) plus chunk exclusion answers in about 3 ms. HNSW or pgvectorscale's DiskANN pays off only at
far more rows.

### Design decisions

- **What is embedded.** The title, the finding type and class, and the description with paths, file names
  and line numbers stripped. A pack's brief carries paths and line numbers, which pull matches back toward
  the same file: the one case the current matcher already handles.
- **Postgres only, no second path.** On SQLite, or a Postgres without the `vector` extension, the migration
  is a no-op and every entry point returns `available: false`. CI runs the migration on stock `postgres:16`
  (no-op) and on `timescale/timescaledb-ha:pg16` (the real thing, plus the tests).
- **Hypertable where TimescaleDB is loaded.** Recurrence questions are time-bounded ("before this pack",
  "in the last 90 days"), so chunk exclusion prunes before any distance is computed. Plain pgvector works
  too, without the chunks.
- **Local embedder, leased.** `nomic-embed-text` (137M params, F16, 320 MiB VRAM) on local Ollama, under an
  argus-iris GPU lease (`kind: embed` in `gpu-tenant.yaml`). It is never a cloud call, so it costs no API
  spend. It fails open: a refused lease or a down node stops the backfill with a reason, and the next run
  resumes.
- **`local-hash` is the default** in tests and CI (sha256 bytes, no meaning). Its rows are written but never
  matched.
- **The DDL lives in one place.** `ensure_schema()` is called by the Alembic revision and by
  `ai-audit embeddings init`, for a Postgres that gains pgvector after the migration already ran without it.

## Using it

```bash
# A local pgvector + TimescaleDB to develop against
docker run -d --name aca-pgvector -p 127.0.0.1:55432:5432 \
  -e POSTGRES_PASSWORD=devonly -e POSTGRES_DB=ai_audit timescale/timescaledb-ha:pg16
export DATABASE_URL=postgresql://postgres:devonly@127.0.0.1:55432/ai_audit
alembic upgrade head                    # or: ai-audit embeddings init

export AI_AUDIT_FINDING_EMBEDDER=ollama
export AI_AUDIT_FINDING_EMBEDDER_ENDPOINT=http://<ollama-host>:11434/api/embed
ai-audit embeddings backfill --dry-run  # plan + price (local: $0, ~1.2M tokens for ~5.8k packs)
ai-audit embeddings backfill            # idempotent, resumable; commits per batch of 32
ai-audit embeddings status
ai-audit embeddings similar <pack-id>                      # earlier resolved packs, same repo
ai-audit embeddings similar <pack-id> --repo '*' --status resolved,wontfix --after 2026-09-01
ai-audit embeddings similar --text "subprocess without a timeout can hang the worker"
```

- API: `GET /audit/packs/{id}/similar?status=resolved&repo=&before=&after=&max_distance=0.35&k=10`
- UI: the pack page's **Similar past findings** card (hidden when the feature is off or nothing is close).
- Nightly: with `AI_AUDIT_FINDING_EMBEDDINGS=1`, the repo pass embeds new and reclassified packs and
  refreshes statuses after it emits packs. It never fails the run.

## First numbers (2026-12-04, about 5.8k finding packs)

| | |
|---|---|
| Backfill | 5,692 packs in 126 s on one consumer GPU (~45 packs/s) |
| Storage | ~3 KB a row: single-digit MB in all |
| Query | ~3 ms for the filtered top-k |
| Recall of the existing matcher's 760 links | the linked original is the top hit for 93%, in the top 5 for 99.5%; all within distance 0.30 |
| Unlinked cross-file candidates | 167 packs within distance 0.10 (140 distinct resolved packs, ~4% of resolved) |

The recall figure only shows that the embeddings agree with links we already trust. It says nothing about
precision on *new* links. A first look at a few cross-file candidates at 0.10 found roughly half to be the
same issue moved or reworded, and the rest the same pattern in another module, which is a different issue.
That is why the next step is hand labelling (#334, #336), not wiring the matches in.

## Measuring what the matcher misses (#334)

`auditor/recurrence_labels.py` turns the embeddings into a labelling task and a decision:

```bash
ai-audit embeddings pairs            # seeded sample of 200 resolved packs; each one's nearest later pack
                                     # (same repo, after the resolution, distance <= 0.30) that the
                                     # current matcher doesn't link -> reports/recurrence_pairs.json
# label at /ui/recurrence-labels: same issue / same area, other defect / unrelated / can't tell
ai-audit embeddings labels           # the report
ai-audit embeddings labels --what-if # ... and the same in the autonomy gate's terms
```

- **Blind labels.** The page never shows the distance, and the pairs are shuffled. Each label is saved
  with its time, outside git (`AI_AUDIT_EVAL_DIR/recurrence_labels.json`). The labelling time is reported,
  because it is the real cost.
- **The report** gives the share of sampled resolved packs with a missed recurrence and its 95% Wilson
  interval, split into other-file (moved or split) and same-file (reworded) misses. It also gives
  precision at each distance, and the loosest threshold that keeps ≥ 90% precision over at least 10 pairs.
  The verdict is `stop` when the interval lies wholly under 5%, `continue` when it lies wholly over, and
  `inconclusive` otherwise. Only the top candidate per pack is labelled, so the share is a lower bound.
- **The what-if** rebuilds the trust report twice, as it is and with every `same_issue` pair linked by
  `recurrence_of`. It compares each scope's `recurrence_rate` and its `autonomy.step`: which scopes cross
  the 0.05 threshold, and which verdicts would change. Scopes count only packs fixed through agent PRs,
  so a miss moves the gate only when it lands on one of them.

On the first queue, 186 of the 200 sampled resolved packs have a candidate within 0.30 (143 in another
file, 43 in the same file). None of the 46 scopes has a full 20-PR window yet, so no verdict can flip
today. But one scope sits at a rate of 0.047, so its headroom is a single regression.

All 186 pairs were labelled in 77.5 minutes: 16 same issue, 94 same area with another defect, 76 unrelated.
The missed share is 0.080 (95% interval 0.050 to 0.126), so the verdict is `inconclusive`. Fourteen of the
16 misses are rewordings in the same file and two moved to another file. Distance finds the misses (all 16
lie within 0.186) but can't judge them: no threshold reaches 90% precision, and the best is 50% over 10 pairs.
Title overlap doesn't separate them either. In the gate's terms, linking the 16 moves one scope from 0.05 to
0.10, and no verdict flips. That is from a 5.5% sample.

## A pairwise judge (#336)

Embeddings stay the candidate source. A model reads each candidate pair and gives the verdict
(`auditor/recurrence_judge.py`), and it is measured on the #334 labels before anything uses it:

```bash
ai-audit embeddings judge --dry-run --model claude-haiku-5-5 --model claude-sonnet-5-5   # price only
ai-audit embeddings judge --model claude-haiku-5-5                                       # judge and score
```

- The judge sees what the labeller saw: titles, kinds, paths and descriptions, wrapped as untrusted repo
  data. It never sees the distance or the label. It answers with one of the three labels.
- There is one request per pair, sent through the Message Batches API with stable request ids, so a rerun
  never pays twice. The run is priced before sending and charged to the `recurrence` spend lane
  (`spend.lanes.recurrence_usd`, a [spend cap](cost-control.md), $0 since #415 retired the lane: set it to run the judge).
- The score treats `same_issue` as positive. The judge passes at ≥ 90% precision over at least 10
  `same_issue` answers, the bar #334 set for a distance threshold. With several models, a consensus
  (`same_issue` only when every model says so) is scored too.
- The prompt is versioned. The 186 labels are its only measurement set, because 16 positives are too few to
  split. Tuning the prompt after reading its errors turns them into development data, and the next
  measurement then needs fresh labels.

### Results: prompt v1 fails, and strict recurrence turns out to be rare

Four models judged all 186 labelled pairs: Haiku 5.5, Sonnet 5.5 and Opus 5.5, plus Grok 4.7 as an outside
control (Grok saw the 178 pairs from public repos). The run cost $2.44.

| Model | Labelled recurrences found (of 16) | False alarms | Agreement with labels |
|---|---|---|---|
| Haiku 5.5 | 1 | 7 | 0.62 |
| Sonnet 5.5 | 1 | 7 | 0.66 |
| Opus 5.5 | 0 | 1 | 0.62 |
| Grok 4.7 | 0 | 1 | 0.60 |

The models agree with each other much more than with the labels. Cohen's kappa is 0.58–0.85 between models
and 0.31–0.40 between the labeller and any model. On `same_issue` against the rest, the labeller is at chance
against every model (kappa −0.01 to 0.03). Opus and Grok agree exactly, and say `same_issue` once in 186
pairs.

**The blind recheck.** `ai-audit embeddings recheck` builds a recheck round: the 22 pairs where the labels and
the models disagree, plus 10 pairs everyone agreed on as controls. The round is shuffled, and the page doesn't
say which pairs are which. The labeller re-labelled it at `/ui/recurrence-labels?round=recheck`, with the
judge's written definition on the page. The round's labels go to their own file, so round 1 stays as it was.
`ai-audit embeddings recheck --report` scores it:

- **Controls:** 2 of 10 calls changed, roughly an 80% repeat rate.
- **Labelled `same_issue`, models disagreed (16):** the labeller kept 10 and moved 6 to
  `same_area_other_issue`.
- **Haiku and Sonnet said `same_issue`, the labeller didn't (6):** the labeller held
  `same_area_other_issue` on all 6, agreeing with Opus and Grok. These are the same mistake at another site,
  and they account for most of Haiku's and Sonnet's false alarms.
- **After the recheck:** 11 pairs are `same_issue` against the models' 1. Every model still fails.
- **The 11 positives:** 10 are in the same file, all within distance 0.19. Opus's reasons name a concrete
  difference for most of them, such as another function, another mechanism or another code path. So the
  labeller's line reads as "this spot had the same kind of problem again after the fix". That is a broader
  idea than "fixing one would have fixed the other".

What this means:

1. **Strict recurrence:** the models agree on it, and under it the same-file matcher misses about one pair
   in 186. A semantic recurrence matcher (#337) has almost nothing to catch.
2. **Area recurrence:** a later finding in the same file within a small distance of a resolved one is
   measurable without any model. Among labelled pairs, 30 of 32 within distance 0.19 are `same_issue` or
   `same_area_other_issue`, and 14 of 14 within 0.14. That signal says a fix should have been a sweep, not a
   patch, and pgvector gives it for free.
3. **The paid judge:** not promoted. A v2 prompt tuned to these labels would be fitted to development data.

## Area recurrence

`auditor/area_recurrence.py` flags an active pack when a resolved pack in the same repo and file is close in
meaning (cosine distance ≤ 0.14) and was resolved before the new one was found. It needs no model, only one
pgvector self-join.

```bash
ai-audit embeddings area --gate      # the rule's precision on the hand labels, by threshold
ai-audit embeddings area             # the gate, then every flagged pack with the resolved one it echoes
```

- **The gate.** The labels are round 1 with the blind recheck laid over it. A hit is `same_issue` or
  `same_area_other_issue`. The bar is #334's: ≥ 90% precision over ≥ 10 labelled pairs. On 2026-12-05 it
  read 14/14 at 0.14 (95% CI 0.78–1.0), and the loosest passing threshold was 0.20 (31/34). The labelled
  pairs are ones the same-file matcher didn't link, so this is the precision of what the rule adds.
- **In-sample, not held out.** The 0.14 cutoff was chosen by reading these same labels, and the recheck
  round was picked where labels and models disagreed, so the labelled pairs are not a random sample of
  what the rule flags. 14/14 is a development figure, the same way a prompt tuned on its errors makes them
  development data. Precision on newly flagged packs is unknown until a fresh, blind set of flagged pairs is
  labelled and scored at the fixed 0.14, without moving it.
- **Where it shows.** `GET /audit/packs/{id}/similar` marks each match with `area_recurrence`, and the pack
  page tags it "area came back" with that in-sample precision. The flag is never set while the gate fails.
  `GET /audit/area-recurrence.json` gives the scan and the gate.
- **First scan (2026-12-05):** 79 of 1180 active packs flagged (7%). The current matcher already links 49
  of them as recurrences, so 30 are new.
- **Evidence only.** The flag moves no pack status, metric, dedupe or autonomy level (INVARIANTS row 43).

### The brief trial

From 2026-12-05, half of the flagged packs carry an extra section in the brief served by the API and MCP (not
the `.md` sidecar). The half is chosen by a hash of the pack id (`brief_arm`). The section says the file had a
close finding fixed before and lists it, with titles wrapped as untrusted repo data. It asks the agent to look
for the same pattern elsewhere in the file and its direct callers. The agent fixes other sites that are the same
defect, each with its own test, and reports the rest with pack_feedback (`other`, starting `related site:`).

The metric is `ai-audit embeddings area --outcome --since 2026-12-05`. It takes resolved packs that were area
recurrences, and counts the share where the same area came back within 14 days, by arm. Lower is better. The
baseline over all history before the trial is 24/210 (11.4%). The arms already differ by chance before
treatment (note 9/97, control 15/113), so each arm is judged on its change from its own baseline. At about a 10%
rate, detecting a halving needs roughly 400 resolved area recurrences per arm. Expect a direction after about a
month and a firm answer later. Recorded as a harness change.

**A deliberate exception to "evidence, not a verdict".** The flag's cutoff (0.14) was chosen on the same labels it was
scored on, so its precision on newly flagged packs isn't known yet. The trial still puts it in front of agents, so a
wrong flag can cost a fix session some searching or widen its patch. The owner accepted that on 2026-12-19, within
these limits:

- It is advice in a brief. It moves no status, metric, dedupe or autonomy level.
- It is judged on 2027-01-04 (`hc-20261205-835897`). Whether the section stays is decided then, on the trial's outcome
  and on the cutoff's precision on fresh, blind labels if there are any by then.
- Packs in the note arm count in the trust metrics like any other. If the section changes how well fixes hold, those
  metrics include the change, so don't read a shift in them during the trial as the agent's alone.

## Moving a Postgres onto pgvector

The stock `postgres:16` image has no `vector` extension. To turn the feature on for an existing database:

1. Stop everything that writes to it. A row written after the dump exists only in the old database.

   ```bash
   docker compose stop audit-api audit-web
   systemctl --user list-units --plain --no-legend 'ai-audit-*.timer' | awk '{print $1}' > ~/ai-audit-timers.txt
   xargs systemctl --user stop < ~/ai-audit-timers.txt
   systemctl --user list-units 'ai-audit-*.service'   # wait until none is running
   ```

2. `pg_dump -Fc` the database (keep the dump).
3. Start `timescale/timescaledb-ha:pg16` (same major version) on a new volume and `pg_restore` into it.
4. Compare row counts with the old database, table by table. Then point `DATABASE_URL` at the new one, run `alembic upgrade
   head` (or `ai-audit embeddings init` if already at head), then `ai-audit embeddings backfill --dry-run` and
   `backfill`.
5. Start the writers again: `docker compose up -d --build`, and
   `xargs systemctl --user start < ~/ai-audit-timers.txt` (a glob would miss stopped timers).
6. Keep the old volume until a nightly run has passed on the new one.

When the database shares its Postgres with other applications, don't change the shared image. Give the audit DB
its own `timescaledb-ha` container on another port, and follow the same steps for that database only. The old
database stays where it was as the rollback, but it gets no more writes. This is how production moved on 2026-12-05: 15,654 findings matched exactly, the
API was down about 5 minutes, and the backfill of 5,865 packs took 62 s on a local model.

To keep new packs embedded, set `AI_AUDIT_FINDING_EMBEDDER=ollama`, `AI_AUDIT_FINDING_EMBEDDINGS=1`, and an
`AI_AUDIT_FINDING_EMBEDDER_ENDPOINT` that the API container can reach (`localhost` inside it is not the host).

## Class review (#360)

`ai-audit embeddings class-review` shows what active packs' neighbourhoods say about the finding-class
taxonomy. It writes `reports/_class_review/report.json`, which `/ui/class-review` and `/audit/class-review.json`
show. It has four sections:

1. **Suggestions.** An unclassed pack whose classed neighbours agree on a class: at least 2 votes and at least
   two thirds of them.
2. **New class candidates.** A cluster of at least 3 unclassed packs that are close to each other and to no
   classed pack.
3. **Split candidates.** A class whose packs fall into two or more separate groups of at least 3.
4. **Boundary candidates.** Close pairs whose classes differ.

**The vectors are class-free.** `finding_text` puts the class in the embedded text, which pulls same-class packs
together and makes class agreement circular. The review embeds its own text (title, finding type and
description, without the class) with the finding embedder. It caches those vectors by text hash and runs one
self-join over a temporary pgvector table. Nothing is stored in the database.

**How far to trust a suggestion.** The report gives the same vote's leave-one-out accuracy on classed packs. On
2026-12-05 it was 49/49 at distance 0.12 (the default, covering 20% of classed packs), 39/39 at 0.10, and 73/77
(95%) at 0.15.

**The first run** at 0.12 covered 1,041 active packs, of which 243 were classed. It found:

- 12 suggestions;
- 11 new-class groups, the largest being agents following remote instructions (21 packs), undecodable UTF-8
  input (13 + 4), non-JSON responses left unhandled (5), and debug prints (6);
- 2 split candidates, `fail_open` and `secret_exposure`;
- 1 boundary pair.

It is evidence only. Nothing writes a class (INVARIANTS row 46). A taxonomy change that follows is a classifier
change: record it with `ai-audit harness-change add`, judged on `classes.precision` (hold) and `classes.coverage`
(better).

## Where the epic ended (#333)

- **#335 (finding embeddings): done.** It provides one filtered pgvector query, the pack page's similar
  findings, and a TimescaleDB hypertable.
- **#334 (labels): done.** 186 pairs were labelled, plus a 32-pair blind recheck.
- **#336: done, re-scoped.** The pairwise LLM judge failed, and strict recurrence turned out to be rare. Area
  recurrence was built and gated, and the brief trial runs until 2027-01-04 (`hc-20261205-835897`).
- **#337: not built.**
  - Semantic recurrence links and metrics have almost nothing to catch.
  - Cross-file dedupe would close real defects. Among active packs, close cross-file pairs are the same bug
    class at different sites, not duplicates. Up to distance 0.10, every such pair where both sides are classed
    shares a `finding_class` (33/33). Class packs already handle these. That count used vectors whose text
    names the class, so it overstated the agreement, and it hasn't been re-counted on class-free vectors. The
    nearest related figure is the class review's leave-one-out neighbour vote on class-free vectors, 39/39 at
    0.10: a different population (classed active packs, not cross-file pairs), so it supports the conclusion
    without re-measuring it.
  - Suggesting classes from neighbours was built as the class review (#360, above).
- **#338: not now.** The code-unit index runs on `local-hash`, so moving it to pgvector has no payoff unless
  semantic code search is turned on with a real embedder.
