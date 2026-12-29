# AGENTS.md

Notes for AI / automation agents working on this repo. Pairs with [`README.md`](README.md) (human runbook) and [`docs/architecture.md`](docs/architecture.md) (operational view).

## Repo at a glance
- Pipeline: Discover → Citation chain → Quality gate → Harvest → Rescore → Classify → Publish → Pages deploy.
- Implementation: `alex/pipelines/<stage>.py`. Each stage is invocable via `python -m alex.cli <stage>`.
- Single weekly cron: `pipeline.yml` Mon 03:23 UTC runs dependent stage jobs.
- Weekly discovery protocol: read `docs/weekly_discovery_protocol.md` before
  changing discovery, provider access, checkpoints or retry behaviour. Free DOI
  singletons share the OpenAlex governor; partial discovery is not a successful
  weekly collection and must not release downstream publication.

## Environment setup and persistence
- In a managed cloud task, read the current cloud environment runtime skill and
  inspect the attached executor's status before changing packages, network
  settings or credentials. Ready bindings describe setup, not necessarily the
  identity or permissions received by a remote service.
- Before reinstalling Sites, check the retained credential-free bundle at
  `/workspace/.environment-tools/sites/1.1.6`: confirm
  `scripts/site-workflow.mjs` exists and passes `node --check`, and read its
  `skills/sites/SKILL.md`. Follow the currently applicable Sites workflow.
  Helper persistence does not imply authentication persistence; preserve usable
  credentials and sign in only when required and already authorized.
- If setup must change, use the supported environment setup flow, preserve
  existing configuration, retain the complete credential-free bundle in the
  published snapshot, and verify it in a newly attached executor. A successful
  install in a setup session alone does not establish persistence.
- GitHub CLI can be installed on macOS from the official GitHub CLI package if
  Homebrew is unavailable. Check `gh --version` and `gh auth status` in a fresh
  terminal without revealing tokens or device codes. GitHub App Actions access
  and repository Secrets access are separate permissions; an integration 403
  does not by itself prove a separately configured token lacks permission.
- The owner-private ChatGPT Page titled **ALEX GitHub and Sites setup and
  recovery runbook** records the verified setup, access workaround, security
  handling and current limits. Find and read it when available; a Page is not
  automatically loaded into every task. Keep secrets and signed URLs out of
  repository files, logs and chat.

## Non-obvious rules
- **Concurrency.** Parallelise *across* upstream sources, never *within* one. Free academic APIs (OpenAlex, Crossref, Zenodo, Semantic Scholar) keep serial pagination with `time.sleep(0.5)` between page fetches. Paid commercial APIs (OpenAI) are exempt from this rule.
- **OpenAI quota = fatal.** `call_openai()` must raise on `insufficient_quota` / billing / 401 / 403 rather than fall back. Silent fallback once corrupted 1,499 papers as `Category="Other"`. Token usage must be tracked and printed at end of run. See `feedback_openai_integration` memory.
- **Additive corpus.** `data/accepted_classified.csv` accumulates across runs. Don't overwrite it with an empty-input run; write empty placeholders only when the file doesn't yet exist.
- **Publish workflow's deploy job** must `actions/checkout@v4` with `ref: main` so it picks up the commits the pipeline pushed during the same run. Default checkout uses the trigger SHA, which is stale by the time deploy runs.
- **Pages concurrency.** `pages.yml` uses `cancel-in-progress: true`. Don't change to `false` — the queue wedges easily on stuck github-pages deployments.

## Common operational tasks

### Verify OpenAI quota before a big classify run
Trigger the `OpenAI smoketest` workflow. 200 → run pipeline. 429 with `insufficient_quota` → top up first.

### Find a stuck github-pages deployment
```bash
gh api 'repos/RISEInfoSec/Alex/deployments?environment=github-pages&per_page=100' --jq '.[].id' | \
  while read id; do
    state=$(gh api repos/RISEInfoSec/Alex/deployments/$id/statuses --jq '.[0].state')
    case "$state" in waiting|queued|in_progress) echo "stuck: $id state=$state";; esac
  done
```
Clear with: `gh api repos/RISEInfoSec/Alex/deployments/<id>/statuses -X POST -f state=inactive`.

### Re-run a single stage
Each stage has a `<stage>.yml` workflow with `workflow_dispatch` only. None auto-trigger downstream stages.

## Tests
- `pytest` from repo root (use `.venv/bin/pytest` if the system python doesn't pick up the project deps).
- ~200 tests cover connectors, scoring, pipelines. Touch `tests/test_pipelines.py` when changing stage behavior.

## Website releases
- Increment `config/site_version.json` with every website implementation change. Use a patch increment for fixes and small adjustments, a minor increment for features, or a major increment for significant redesigns.

## Required secrets
- `HARVEST_MAILTO` — User-Agent contact for academic APIs
- `OPEN_API_KEY` — OpenAI key (note: secret name is `OPEN_API_KEY`, mapped onto `OPENAI_API_KEY` env var by workflows)

## Human editorial decisions
- Respect config/corpus_exclusions.json during intake, classification and publication. It contains content-bound human rejections/removals; do not restore these entries through a fresh discovery or rescore. DOI and source identities are strong; title fallback is scoped by recorded year to preserve distinct, valid versions.
- config/editorial_relevance_feedback.json preserves both keep and remove labels. Consult those examples during substantive relevance assessment; audit recommendations are not user-supplied reasons. Do not infer provider bans or change global score thresholds from this release.
- Corpus-audit keeps retain existing publications and never authorize duplicate imports. A reversal of an exclusion requires a new explicit human decision and receipt.

## Standing responsibility for recovery

The owner gives standing permission to investigate and close stale operational records, including heartbeat write guards and expired worker leases, once the original operation’s outcome is verified. When you spot one, follow [the record reconciliation procedure](docs/weekly_discovery_protocol.md#closing-stale-operational-records), close the verified record, and continue authorized work without asking for repeat approval. This authority applies to operational bookkeeping across ALEX. Editorial decisions, publications and provider restrictions retain their existing controls.

The owner authorizes routine reversible repairs to ALEX tools and processes. On an error, identify the actual cause, make the bounded repair within existing authority, rerun the failing check, verify the intended downstream effect, and continue retained work. Do not stop at the first command failure, repeat unchanged failed actions, or ask again for the same already-authorized repair. Report remaining restrictions precisely.

Preserve source/paid artifacts and inspect independently verified matching results before sending more provider requests. Install declared dependencies in a workspace-local environment when missing; use the same interpreter and verify imports. Refresh expired credentials only through supported credential tools. An auth, quota, robots or permission denial remains binding. An ambiguous write/paid outcome requires reconciliation before retry. Never fabricate missing evidence, relax quality rules or change editorial decisions to obtain a green result.

Repository conflicts require rereading and reconciling the current head; never force over another writer. After fetching multiple refs, use an explicit branch or verified commit, not ambiguous FETCH_HEAD. Review-branch checkpoints require the bounded transport and exact blob/tree verification in docs/content_review_checkpoint_transport.md on codex/soups-corpus-review. The detailed worker recovery contract is docs/content_review_proactive_maintenance.md on that same branch.

A successful dispatch, test, maintenance run or zero-work scheduled pass does not establish unattended recovery. Distinguish implemented, tested, live-verified and scheduled-verified results. Keep immutable historical failure evidence and record the concrete repair and verification. Honor temporary owner pauses, retain/renew the shared maintenance lease during work, and release it before restoring the existing hourly schedules upon completion.

Technical metadata holds in config/corpus_metadata_holds.json are separate from editorial exclusions. Preserve the accepted source rows and original type evidence. Do not automatically release a held book by changing its title or presenting it as a paper; supported-type/content reassessment is required.
