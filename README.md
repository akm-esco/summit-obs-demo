# Summit Athletics — Observability + Agent Builder demo

End-to-end Elastic Observability demo built around a fictional retailer ("Summit Athletics"). It generates a realistic cross-source telemetry corpus (POS, web, APM, edge-firewall, plus reference data), ingests into Elasticsearch / Streams, exercises Streams Significant Events / Knowledge-Indicator (KI) extraction, and runs Agent Builder agents through an incident-investigation playbook.

The headline storyline: a phased firewall security-profile rollout (`sp-tls-strict` on the `allow-payments-egress` rule) is breaking TLS handshakes on a subset of stores. Two of seven waves have shipped. The agent's job is to find the root cause, quantify the blast radius (22% today → 100% in 5 days if unchecked), and draft a remediation workflow.

## What's in here

| Path | What it is |
|---|---|
| `generator/` | Synthetic data generators for POS transactions, POS terminal logs, webapp access, APM traces, firewall logs (gzipped syslog), CMDB, change-events, runbooks, and provider-side GCS audit logs |
| `ingest/index-templates/` | Index templates for the five classic streams + APM error stream |
| `ingest/regular-indices/` | Settings + mappings for `assets-stores`, `change-events`, `kb-runbooks` (with `semantic_text` on runbook bodies) |
| `ingest/ingest-pipelines/` | Custom syslog-parsing ingest pipeline for the firewall stream |
| `ingest/deploy/` | Bulk-index scripts (`apply.py` for templates, `bulk_index.py` for NDJSON, `upload_gcs.sh` for the federated audit logs) |
| `agent-builder/` | Agent + skill definitions for Agent Builder: `summit-sre-agent` (heavy skill), `summit-sre-agent-lean` (flow-only skill), and the no-KI variant |
| `agent-builder/skills/` | Skill markdown for full / lean variants of the `summit-incident-investigation` playbook |
| `agent-builder/sample-runs/` | Markdown writeups of each comparison run (Agent Builder vs Claude+curl, with-KI vs no-KI, Sonnet vs Haiku, before/after skill changes) |
| `docs/` | Narrative, data model, deployment notes |
| `scripts/validate.py` | Post-generation sanity checks on the local NDJSON files (counts, time-window shape, drift signature) |

The generated NDJSON output lives under `data/` and is `.gitignore`'d (~700 MB).

## Quick start

Requires Python 3.10+ and an Elasticsearch / Kibana serverless project (Observability).

```bash
# 1. Set up
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. Generate (~20 sec at default SCALE=0.5)
python -m generator.main

# 3. Validate (10 sanity checks)
python -m scripts.validate

# 4. Deploy index templates + ingest pipelines
ES_URL="https://<your>.es.<region>.gcp.elastic.cloud" \
ES_API_KEY="<your-api-key>" \
python -m ingest.deploy.apply

# 5. Bulk-index NDJSON to data streams + regular indices
ES_URL="..." ES_API_KEY="..." python -m ingest.deploy.bulk_index

# 6. (Optional) Upload provider-side audit data to a GCS bucket for federation
gsutil mb -l us-central1 gs://<your-bucket>-demo/
gsutil -m cp -r data/gcs-staging/acme-pay-audits/* gs://<your-bucket>-demo/

# 7. Trigger KI extraction on the five streams via Kibana
#    (use the `ki-identification-management` Agent Builder skill, or hit
#     /api/agent_builder/converse with an agent that has the skill attached)
```

## The story arc — design intent

The demo deliberately ramps in difficulty across three dimensions:

1. **Stats-based anomalies, not labeled errors.** POS failures don't surface as one obvious `error.code`; they're a diversified mix (`GATEWAY_TIMEOUT`, `RETRY_EXHAUSTED`, `UNKNOWN_ERROR`, `CONNECTION_RESET`, plus vendor codes). The agent has to aggregate `event.outcome == "failure"` to see the spike.
2. **Gradual drift, not a step change.** TLS handshake latency on affected device groups creeps up from a ~180ms baseline over ~36 hours. There's no single moment where it "breaks" — only sustained drift past the POS client's 5-second timeout.
3. **Vendor-cryptic change trail.** Firewall CONFIG commits reference internal config-revs (`spv2.a1c4`) and change tickets (`CHG-2026-0401`) but don't say "sp-tls-strict" in the commit text. To decode them, the agent has to cross-reference into `change-events`.

Plus ~28 ambient distractor changes (HR portal deploys, analytics k8s upgrades, marketing experiments, etc.) so `change-events` doesn't trivially reveal the answer.

## Comparison surface

The `agent-builder/sample-runs/` writeups compare:

- **Agent Builder with KI access vs without** — the platform's discovered Knowledge Indicators as starting context
- **Lean skill vs heavy skill** — flow-only playbook vs detailed-recipe playbook
- **Agent Builder vs Claude+curl harness** — first-party framework vs DIY MCP-style approach
- **Sonnet vs Haiku** — model capability vs token cost trade-offs
- **Before/after schema-footguns additions** — quantifying how much one paragraph of structural guidance saves

The runs measure tokens, TTFT/TTLT, tool-call counts, and answer correctness — and the writeups draw out concrete platform-feedback bullets (relevance-search for KIs, schema discoverability, GCS connector ergonomics).

## Known platform-feedback observations

Captured in the sample-runs writeups and summarized here:

- **KI catalog payload dominates cost.** A single `ki_search` call returns ~95 KB (60+ KIs across 5 streams) and is re-read on every subsequent LLM round. ~67% of investigation cost is the catalog's carry tax.
- **`ki_search` ranking blends features, entities, and query-type KIs**, with broad-text searches surfacing entities/features over high-severity anomaly queries. Particularly bad for smaller models that lack the judgment to re-query.
- **KIs only extract over streams**, not over reference data (`change-events`, `assets-stores`) or external sources reached via connectors.
- **The GCS connector returns raw NDJSON** rather than allowing server-side aggregation — agents end up spawning subagents to parse files. A `gcs.read_ndjson(file, jq_filter)` primitive would obviate that.

## Disclaimers

- All data is synthetic. "Summit Athletics" and "Acme Pay" are fictional.
- The credentials in any examples are placeholders. Set `ES_URL` / `ES_API_KEY` as environment variables; never commit secrets.
- The demo targets the Elastic serverless Observability tier and the Agent Builder + Streams Significant Events feature set as of 2026Q2.
