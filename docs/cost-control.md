# Cost control

How paid model calls are priced, capped and recorded. Run any paid command with `--dry-run` (or `--estimate`) first.

- **Ledger.** Each Anthropic call, each conductor call, and each scan review by an outside provider (OpenAI, xAI, or an
  OpenAI-compatible server off the local network) is recorded with its token counts and priced from a table in
  `config/models.yaml`. A model missing from the table is charged at the dearest known rate. `ai-audit budget` shows it.
- **Lanes and caps.** Spend is split into lanes, each with a monthly cap, under an overall Anthropic cap and a cap per
  outside provider (xAI, Gemini, OpenAI). Your own caps go in `~/.config/ai-code-auditor/limits/limits.yaml`, outside
  git: the layout of `config/limits.yaml`, with only the `spend` keys you change (create the directory before
  `docker compose up`, which mounts it). An edit applies on the next read, with no rebuild. A standing
  agent's cap over its whole term goes in `agent_caps.yaml` beside that file, one `<agent id>: <USD>` a line; without one it
  is the $10 in `config/agents.yaml`, and an agent at 0 there can't be raised. `config/limits.yaml`
  documents every cap at its default and holds every other limit and threshold; the code defaults are in `auditor/limits.py` (the total $190, `audit` 15, `audit_batch` 100,
  `conductor` 80, `wiki` 30, `classes` 5, each provider 10; the lane caps add up to more than the total, which
  wins). `null` means no cap. No environment variable sets a limit; the one exception is `AI_AUDIT_FREE_TIER_PROVIDERS`, below, which exempts a provider from its cap.
- **Credit left.** No provider has a balance API we trust, so you record a reading of an account's prepaid balance
  (`ai-audit credit set xai 42.50`, or the form on the usage page). Credit left is that reading minus the spend
  recorded after it; a provider with no reading shows "unknown". `ai-audit budget` and the usage page show it per
  provider with the budget left and a warning when the 7-day burn would use it up before the month resets.
- **Caching.** A unit is reviewed again only when its code, the prompt, the model or the effort changes, or its entry
  expires. Batches run at half price, and Anthropic prompt caching covers the shared context.
- **Pricing first.** `ai-audit repo-run --batch --estimate` and `ai-audit wiki build --dry-run` price a run without calling
  a model.

When a cap is reached: a synchronous scan falls back to simple pattern rules and records those files as unreviewed; a batch
submits only what fits; a conductor task fails and says why; a wiki build stops. Nothing closes as a result.

Caps cover Anthropic everywhere, every cloud model in the conductor, and scan reviews by OpenAI, xAI or a compatible
endpoint off the local network (`auditor/llm_client.py`): each is checked against its lane and its provider's cap before
it is sent, and recorded after. Local models are free and not recorded; a provider in `AI_AUDIT_FREE_TIER_PROVIDERS` is
recorded at $0 and not capped. That variable is the only way around a cap, so list only providers whose free tier you have confirmed, and keep it out of shared shells and CI environments. A cap is checked before each call, so calls
already running can take a lane slightly over it. Set a limit in the provider's console too.

How far over depends on the call. Batches, scan reviews by an outside model and API-billed work-pack sessions reserve
their estimate first, in one step that every process sees, so parallel ones can't fit into the same money. Every other
call, the conductor's included, only checks that the cap isn't reached yet: calls sent at the same time can all pass, so
a lane can go over by up to the number of calls running at once times the cost of the dearest one.
