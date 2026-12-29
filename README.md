# Alex v2.1.1 Production-Ready Package

Alex is a production-oriented discovery, evaluation, enrichment, and publishing pipeline for building a **high-quality OSINT + cybercrime research corpus**.

## ALEX research data reuse and licensing

RISE-created editorial annotations, classifications and original corpus curation are licensed under **Creative Commons Attribution 4.0 International (CC BY 4.0)** to the extent RISE holds the relevant rights. Third-party research papers, abstracts, source-provided text, imagery and other materials **are not covered** by RISE's licence. ALEX does not claim exclusive rights over bibliographic facts.

Read the [ALEX Research Data Usage and Licensing policy (version 1.0)](https://alex.riseinfosec.org/data-license-v1.html) for the exact scope, excluded material and attribution guidance.

## What this package does

It implements a practical end-to-end system for:

1. **Discovery** across multiple source families
2. **Citation chaining** using OpenAlex and Semantic Scholar
3. **Quality scoring** before public inclusion
4. **Authoritative metadata harvesting**
5. **Post-harvest rescore** with preprint-aware thresholds (re-runs scoring after enrichment fills in abstracts)
6. **LLM taxonomy tagging**
7. **Governance outputs** for review and rejection
8. **Static-site publication** via GitHub Pages

## Source coverage

Connectors fall into three classes. The runtime gate is `connectors.<name>.enabled` in [`config/query_registry.json`](config/query_registry.json); the `source_registry.json` and `*_targets.json` files cover the broader spec universe.

### Active automated connectors (enabled by default)
- **OpenAlex** — primary academic index + forward citation graph
- **Crossref** — DOI-based discovery + metadata fallback
- **arXiv** — RSS feeds, `cs.CR/AI/CY/SI/IR/NI` (preprint source — routes through preprint scoring ladder)
- **Zenodo** — repository discovery
- **GitHub** — code/whitepaper repository discovery

### Available but disabled by default
- **Semantic Scholar** — needs `SEMANTIC_SCHOLAR_API_KEY`. When unset, S2 is skipped in both discovery and citation backward chaining (avoids a 429 storm).
- **CORE** — disabled in default config; has a 5xx circuit breaker (`circuit_break_5xx: 3`).

### Manual-assist only (no automated connector)
Listed in the source registries but routed through `discover_manual_assist.yml`'s human-curation reminder:
- **Academic:** Google Scholar, Dimensions, BASE
- **Conferences/archives:** IEEE, ACM, USENIX, DFRWS, FIRST, SANS, Black Hat
- **Think-tanks / investigative:** RAND, CSIS, Atlantic Council, NATO StratCom COE, Bellingcat

These are tracked in [`config/manual_assist_sources.json`](config/manual_assist_sources.json), [`config/conference_targets.json`](config/conference_targets.json), and [`config/thinktank_targets.json`](config/thinktank_targets.json) so candidates added by hand can be normalised against the same provenance schema as automated sources.

## Query families used

Configured in `config/query_registry.json` and intended for recurring execution:

- open source intelligence
- OSINT methodology
- OSINT investigation
- social media intelligence
- digital investigation techniques
- threat intelligence collection
- internet investigation methods
- dark web intelligence
- OSINT research
- open source investigation
- cybersecurity
- cybercrime research
- cybercrime
- online threats
- APT
- advanced persistent threats

## Quality model

Alex scores candidates on four normalised signals — venue trust, citation density, institution provenance, and topic relevance — combines them with the weights in `config/quality_weights.json`, and adds a +10 institution bonus when affiliations clear a trust threshold. Full formulas (and the routing tables below) are in [`docs/retrieval_gating_taxonomy.md`](docs/retrieval_gating_taxonomy.md).

### Routing policy
| Tier | Peer-reviewed | Preprint (arXiv etc.) |
|---|---|---|
| **Auto-include** | total ≥ **60.0** | total ≥ **35.0** |
| **Review queue** | 45.0 – 59.99 | 20.0 – 34.99 |
| **Reject** | < 45.0 | < 20.0 |

Preprints route on a separate ladder because they structurally lack venue/citation/institution signal. Detection rule: `discovery_source ∈ {arXiv, arXiv RSS}`.

Alex **prefers omission over contamination**. If quality cannot be verified, the record should not enter the public corpus.

## Citation chaining

Alex expands the corpus via:

- **forward chaining (OpenAlex):** title-search OpenAlex → for each hit, fetch its `cited_by_api_url` and add the citing works as new candidates.
- **backward chaining (Semantic Scholar, gated):** title-search S2 → for each hit, fetch up to N references and add them as new candidates. Skipped when `SEMANTIC_SCHOLAR_API_KEY` is unset to avoid a flood of 429s.

Defaults: top-100 seeds by citation count, 8-way concurrency across seeds, 3 search hits × 5 cited-by/refs each per seed. All limits are tunable via `connectors.openalex.citation_chain_*` and `connectors.semantic_scholar.citation_chain_*` in `config/query_registry.json`. Author chaining is in the v2.1 spec but not implemented today.

Primary graph sources: OpenAlex (forward) + Semantic Scholar (backward).

## Classification taxonomy

The LLM classifier (`gpt-4o-mini` by default) tags each accepted paper with `Category` (15-value closed enum), `Investigation_Type` (11-value closed enum), `OSINT_Source_Types` (14-value closed enum). Enforcement is via OpenAI structured outputs (`text.format = json_schema`, `strict=true`) — the model can't drift outside the enums. The full taxonomy lives in [`docs/retrieval_gating_taxonomy.md`](docs/retrieval_gating_taxonomy.md).

Keywords and Tags are retired: no new terms are generated. Existing values remain in the corpus and exports for full-text search, including when papers are reclassified. The interface uses research categories rather than tag/keyword chips or a Keywords dropdown.

Two derived fields are set deterministically rather than by the LLM:
- `Seminal_Flag` — code-set, `TRUE` iff `citation_count ≥ 500`
- `Quality_Tier` — derived at publish time from `total_quality_score` (≥75 High, ≥60 Standard, else Exploratory)

## Outputs

### Public corpus (deployed to GitHub Pages)
- `data/osint_cyber_papers.csv` — full classified corpus
- `data/papers.json` — same data, frontend-ready

### Pipeline working state (on the `pipeline-state` branch, not `main`)
These are rewritten every run and outgrew GitHub's 100 MiB file limit in
2026-07, so they are stored gzipped on the `pipeline-state` branch as a single
commit that each run replaces (previous state kept at `pipeline-state-prev`).
Fetch them with `scripts/state.sh pull`; see [Pipeline state](#pipeline-state).
- `data/discovery_candidates.csv` — raw + chained candidates (input to Quality gate)
- `data/accepted_candidates.csv` — Quality gate enrichment pool (auto-include + review)
- `data/rejected_candidates.csv` — Quality gate rejections (kept; not silently dropped)
- `data/quality_metrics.csv` — full per-candidate scoring trace (no abstracts)
- `data/rescore_metrics.csv` — post-harvest rescore audit (drives the additive-corpus prune contract)

### Intermediate stage outputs (committed to `main`, kept for audit)
- `data/accepted_harvested.csv` — accepted set with full bibliographic metadata
- `data/accepted_classified.csv` — internal corpus with LLM tags (additive across runs)

### Governance / audit
- `data/review_queue.csv` — Quality gate review-tier candidates, generated and committed to `main`; distinct from Content Review's human-decision queue

## How to run

### 1. Install
```bash
python -m pip install -r requirements.txt
```

### 2. Set environment variables
```bash
export HARVEST_MAILTO="you@example.org"
export OPENALEX_API_KEY="..."   # free key from https://openalex.org/rest-api
export OPENAI_API_KEY="sk-..."
export OPENAI_MODEL="gpt-4o-mini"
```

Fetch the current working state (candidates, metrics) before running stages:
```bash
scripts/state.sh pull
```

### 3. Discover
```bash
python -m alex.cli discover
```

### 4. Citation-chain discovered candidates
```bash
python -m alex.cli chain
```

### 5. Score and route candidates
```bash
python -m alex.cli score
```

### 6. Harvest accepted candidates
```bash
python -m alex.cli harvest
```

### 7. Rescore with full abstracts (post-harvest)
```bash
python -m alex.cli rescore
```
Re-runs relevance scoring after harvest enriches abstracts, and re-applies the auto-include gate. Preprints (currently arXiv-tagged rows) use the lower threshold ladder so relevance-heavy work isn't rejected for missing venue/citation signal.

> No standalone `rescore.yml` workflow exists — the stage runs as part of `pipeline.yml`. To re-run it ad-hoc, invoke the CLI directly or run the full pipeline workflow.

### 8. LLM classify accepted candidates
```bash
python -m alex.cli classify
```

### 9. Rebuild public assets
```bash
python -m alex.cli publish
```

## GitHub Actions included

### Automated
- **`pipeline.yml`** — scheduled **Mon 03:23 UTC**. A single workflow that runs all seven pipeline stages sequentially in one job, then deploys to GitHub Pages as a second job. Uses one runner for all data stages (faster than split workflows and sidesteps GitHub's 3-level `workflow_run` cascade cap). The deploy job pins `actions/checkout` to `ref: main` so it stages the commits the pipeline job just pushed (without this, deploy would silently re-publish the trigger-time SHA).
- `pages.yml` — GitHub Pages deploy on push to `main`. Covers non-pipeline pushes (e.g. human merges). Uses `cancel-in-progress: true` so a newer push supersedes any in-flight deploy rather than queueing behind it.
- `discover_manual_assist.yml` — scheduled Mon 04:05 UTC reminder for human-curated sources (Google Scholar / Dimensions / BASE).

### Manual (`workflow_dispatch` only)
Kept as ad-hoc debug tools that run a single stage:

- `discover.yml`, `citation_chain.yml`, `quality_gate.yml`, `harvest.yml`, `classify.yml`, `publish.yml`
- `tag_new_papers.yml` — re-tag already-harvested papers via LLM
- `rebuild_site.yml` — regenerate site assets from existing classified corpus
- `openai_smoketest.yml` — pre-flight canary that hits `/v1/responses` once and prints the response body + usage. Run it before kicking off the full pipeline whenever the OpenAI account state is uncertain (e.g. after a top-up).

None of these auto-trigger anything else. Use them when you want to re-run a single stage without walking the whole chain.

### Data flow

```mermaid
flowchart TB
    classDef cron fill:#fef3c7,stroke:#f59e0b,color:#78350f
    classDef step fill:#dbeafe,stroke:#3b82f6,color:#1e3a8a
    classDef data fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    classDef deploy fill:#d1fae5,stroke:#10b981,color:#064e3b

    cronMon["⏰ Mon 03:23 UTC"]:::cron

    subgraph pipeline_job["pipeline.yml — pipeline job (single runner)"]
        discover["Discover"]:::step
        citation["Citation chain"]:::step
        quality["Quality gate"]:::step
        harvest["Harvest"]:::step
        rescorestep["Rescore"]:::step
        classify["Classify (LLM)"]:::step
        publish["Publish assets"]:::step
    end

    subgraph deploy_job["pipeline.yml — deploy job"]
        pages["Pages deploy"]:::deploy
    end

    dc[("discovery_candidates.csv")]:::data
    ac[("accepted_candidates.csv")]:::data
    ah[("accepted_harvested.csv")]:::data
    acl[("accepted_classified.csv")]:::data
    site[("data/papers.json<br/>data/osint_cyber_papers.csv")]:::data

    cronMon --> discover
    discover --> citation --> quality --> harvest --> rescorestep --> classify --> publish
    publish -. pipeline job ends .-> pages

    discover -.writes.-> dc
    citation -.augments.-> dc
    dc -.reads.-> quality
    quality -.writes.-> ac
    ac -.reads.-> harvest
    harvest -.writes.-> ah
    ah -.reads.-> rescorestep
    rescorestep -.filters.-> ah
    ah -.reads.-> classify
    classify -.writes.-> acl
    acl -.reads.-> publish
    publish -.writes.-> site
    site -.fetched by frontend.-> pages
```

**Weekly cycle in practice:**

One cron tick kicks off the whole pipeline. `pipeline.yml` runs every stage sequentially in a single job — each stage commits its output to `main` with a clear message so git log still reads as a per-stage audit trail — then a second job deploys the refreshed site to GitHub Pages.

A full end-to-end run takes roughly 15–30 minutes, driven mostly by API-call volume in `Citation chain` (Semantic Scholar) and `Classify` (OpenAI). The site is refreshed at most once per week on Monday; manual re-runs via `workflow_dispatch` on any individual stage workflow are available for ad-hoc updates.

The parallel `Manual-assist discovery queue` reminder fires Monday 04:05 UTC for human curation of Google Scholar / Dimensions / BASE. Candidates added by hand before the following Monday are picked up on the next cycle.

## Library display and collection status

The landing page initially shows five latest additions, ordered by the preserved
`retrieved_at` date (first classification into the corpus, not publication year).
Same-day additions use reverse corpus order. Search and filters query the full
corpus; **Browse the full library** displays all papers, and **Clear filters**
returns to the five latest additions.

The full Pipeline calls `python -m alex.cli publish --record-collection` to write
`data/collection_status.json` with its UTC completion timestamp and the number of
papers newly published compared with the preceding public corpus. Paper identity
uses DOI, source URL, or title, never the sequential display ID. A retry with the
same `GITHUB_RUN_ID` preserves the original count. Manual publish and asset rebuilds
do not change collection status. Pages deploys copy the status file when present.
Until the first instrumented collection, the footer explicitly says the date and
count are not yet recorded. An empty classified input preserves an existing public
corpus and its collection status.

The footer shows the website release in `config/site_version.json`, starting at
v1.0, and the UTC time of the latest committed website implementation change.
The staging script identifies those implementation paths in `SITE_IMPLEMENTATION_PATHS`;
data-only commits and republishing the same website do not change that time.
Both deploy jobs fetch Git history so staging can determine the time reliably.
Increment the version with every website implementation change. Use a patch
increment for small fixes (for example, 1.1 to 1.1.1), a minor increment for
features, and a major increment for significant redesigns.
The website version and update time are independent of collection status.

## Operations runbook

The package is designed to be **production-oriented**, but actual performance depends on API keys, quotas, and data-source availability. Notes below cover the recurring operational tasks.

### Required GitHub repository secrets
- `HARVEST_MAILTO` — contact email sent in the User-Agent header to academic APIs (politeness contract).
- `OPEN_API_KEY` — OpenAI API key. Note the secret name is `OPEN_API_KEY` (not `OPENAI_API_KEY`); the workflows map it onto the `OPENAI_API_KEY` env var.
- `OPENALEX_API_KEY` — OpenAlex API key, sent as `api_key` on authorized OpenAlex requests. Current account allowance, provider deadlines and `config/openalex_request_policy.json` govern access; a key does not override a pause. Do not infer current quota from historical credit figures.

### Optional repository variables
- `OPENAI_MODEL` — overrides `gpt-4o-mini` for classification.
- `SEMANTIC_SCHOLAR_API_KEY` (env / secret) — if set and `connectors.semantic_scholar.enabled=true` in `config/query_registry.json`, S2 is consulted for both discovery and backward citation chaining.

See the [complete credential inventory and provisioning instructions](docs/github_actions_setup.md)
for optional CORE access, automatic `GITHUB_TOKEN`, and the currently disabled,
unmapped Semantic Scholar route. Optional provider keys are secrets, not Actions variables.

### Pipeline state
Working CSVs, provider/discovery JSON checkpoints, the harvest JSONL cache and the paid response ledger live gzipped on `pipeline-state` in one parentless commit; every push replaces it and moves the old one to `pipeline-state-prev`.
- `scripts/state.sh pull` — fetch into `data/`. Fails loudly if the branch is missing rather than starting from an empty corpus.
- `scripts/state.sh push "msg"` — publish `data/` state; a no-op when nothing changed. Uses `--force-with-lease`, so a concurrent writer is rejected, not overwritten.
- Rollback one step: `git push -f origin origin/pipeline-state-prev:refs/heads/pipeline-state`.

### Failure alerts and schedule keepalive
The Pipeline's final `report` job always runs. It re-enables the scheduled workflows through the API — GitHub disables a schedule after 60 days without repository activity, which silently stopped the pipeline in 2026-09 — and opens (or comments on) an issue labelled `pipeline-failure` when any stage fails or is cancelled. The next clean run closes it. Watch the repo (or that label) to be notified.

Every job has a `timeout-minutes` (30–90) so a stalled upstream fails one stage in about an hour instead of burning the 6-hour Actions ceiling. HTTP `Retry-After` waits are capped at 60s; beyond that the host is skipped for the rest of the window.

### OpenAI quota canary
LLM classification spends OpenAI credits, and `gpt-4o-mini` is cheap but not free. When the account runs out of credits OpenAI returns `429 insufficient_quota` per request. The pipeline now treats this as a **fatal** error and aborts (`OpenAIQuotaError` in `alex/pipelines/classify.py`) rather than silently stamping every paper as `Category="Other"`.

Before running the full pipeline after any uncertain account state (top-up, billing change, new key), trigger the **`OpenAI smoketest`** workflow:

- ✅ `status: 200` with a `usage` block printed → quota is good, run the Pipeline.
- ❌ `status: 429` with `"code":"insufficient_quota"` → top up the OpenAI account first.

Each successful classify run prints a token-usage summary (`OpenAI usage: N calls, X input + Y output = Z total tokens`) so you can track spend without scraping logs.

### Site deploy (GitHub Pages)
The published corpus lives at `https://riseinfosec.github.io/Alex/`. Deploys can wedge if the `github-pages` environment has a non-terminal deployment status:

```bash
# Find any deployment in waiting/queued/in_progress state
gh api 'repos/RISEInfoSec/Alex/deployments?environment=github-pages&per_page=100' --jq '.[].id' | \
  while read id; do
    state=$(gh api repos/RISEInfoSec/Alex/deployments/$id/statuses --jq '.[0].state')
    [ "$state" = "waiting" ] || [ "$state" = "queued" ] || [ "$state" = "in_progress" ] && \
      echo "STUCK: $id state=$state"
  done

# Clear a stuck one
gh api repos/RISEInfoSec/Alex/deployments/<id>/statuses -X POST -f state=inactive -f description="manual clear"
```

### Cost / runtime envelope (Apr 2026 baseline)
- Citation chain: **~28 min** for ~1k forward-chain candidates from OpenAlex
- Harvest: **~17 min** parallelised (was ~50 min serial)
- Classify: serial OpenAI calls; **~1 sec/paper** when quota is healthy. Full backfill of 1.5k papers ≈ 25 min.
- Quality gate, Rescore, Publish, Pages deploy: each well under 1 min

See `docs/gap_analysis.md` for remaining operational constraints and how to address them.

### Temporary OpenAlex recovery policy (28 October2026)
OpenAlex DOI resolution is temporarily one identifier per request. The shared HTTP client serializes OpenAlex calls across threads and clients, and uses a checkout-local locked checkpoint to keep at least60seconds between uncached requests across CLI stages. OpenAlex receives no automatic retries;429,5xx or timeout/network failures pause the provider, honoring the full Retry-After window with a minimum one-hour cooldown. Cached evidence remains usable and other hosts retain their existing retry behavior. The existing no-traffic deadline remains2026-10-29T00:00:36.339996+00:00. The review worker is more conservative: at most one OpenAlex lookup per hourly run. Independent runners must also honor that durable worker checkpoint.
No live OpenAlex test requests were issued while its backoff was active. This change controls traffic; it does not establish the cause of the rate limit or imply that changing batch size alone resolves it.
