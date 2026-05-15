# Sample run #03 — lean skill (no workflow tools, KI-verbatim rule)

Same prompt, same agent (`summit-sre-agent`), but with two changes to the `summit-incident-investigation` skill:

1. **Removed workflow tooling entirely** — no more `platform.workflows.*` tool list, no `workflow_set_yaml` / `validate_workflow` calls. The RCA structure dropped from 4 sections to 3 (Hypothesis / Evidence / Next step). Agent can still produce YAML inline as plain markdown if the user asks for it.
2. **Added "use KI ES|QL verbatim when possible" rule** — Section 1a in the skill explicitly says: when a KI carries an `esql.query`, run it as-is via `execute_esql`. Only modify it for time bounds, store-narrowing, or finer buckets. Don't rewrite from scratch.

**Skill `tool_ids` after edits**: `ki_search`, `query_documents`, `execute_esql`, `core.search`, `create_visualization`.

## Three-way comparison

| Metric | v1 with-KI (workflow on) | v1 no-KI | **v2 lean with-KI** | v2 vs v1-with-KI |
|---|---|---|---|---|
| Tool calls | 29 | 33 | **11** | **−62%** |
| LLM calls | 20 | 20 | **16** | −20% |
| Input tokens | 742,873 | 766,876 | **533,360** | **−28.2%** |
| Output tokens | 13,468 | 16,008 | **8,221** | **−39.0%** |
| **Total tokens** | 756,341 | 782,884 | **541,581** | **−28.4%** |
| **TTFT** | 171.7s | 224.3s | **92.9s** | **−46%** |
| Final answer | 8,541 chars | 6,696 chars | **10,272 chars** | **+20%** |

## V2 tool-call breakdown

| count | tool | notes |
|---|---|---|
| 5 | `platform.core.execute_esql` | drill-ins after KI; many were KI ES|QL run nearly verbatim |
| 2 | `platform.core.search` | runbook semantic retrieval + 1 firewall config search |
| 2 | `platform.core.create_visualization` | error volume over time + rollout coverage curve |
| 1 | `platform.streams.sig_events.ki_search` | one broad search returning KIs across streams |
| 1 | `filestore.read` | the skill itself |
| **0** | `platform.workflows.*` | gone |
| **0** | `validate_workflow` | gone |

The agent **deduplicated KI searches** — instead of 6 calls (one per stream + variations), it issued one well-targeted search whose result already covered all relevant streams.

## Quality

- **Same root cause**, **same blast-radius table**, **same final recommendation** as both v1 runs
- Cites two KIs by title in evidence (*"TLS/SSL handshake failures to gateway"*, *"Payment gateway timeouts/declines"*)
- Names 22+ specific affected terminals
- **Still produced a remediation workflow YAML** — but as inline markdown text, not via the workflow tools. No validation/persistence cost. From the demo's point of view, the YAML is still on screen for the speaker to point at.
- Final answer is actually *longer* than v1 (10.3 KB vs 8.5 KB) and arguably richer — the executive summary, blast-radius table, and timeline are all crisper.

## Token-savings attribution

The 215k-token / 79s saving breaks down approximately:

| Source | Approx. tokens saved | Approx. seconds saved |
|---|---|---|
| Removed workflow tooling (8 `get_step_definitions` + `get_connectors` + `get_examples` + `validate_workflow` + `workflow_set_yaml` calls and their context replay) | ~120k | ~40s |
| KI-verbatim rule (3 fewer ES|QL queries; less context replay) | ~50k | ~20s |
| Deduplicated KI search (1 call vs 6) | ~30k | ~12s |
| Smaller output (no workflow YAML draft = fewer output tokens) | ~5k | ~6s |
| Misc (fewer LLM rounds) | ~10k | ~1s |

## Demo angle

The original 3.5%-tokens / 31%-TTFT win was *real but partial*. With the lean skill, the gap is **28% tokens / 46% TTFT** — and the no-KI control would presumably also benefit from dropping the workflow step, but it would still be slower because the discovery work is slower.

The lean skill is the right demo configuration:
- Cleaner trace (11 calls is easy to walk through on stage)
- Faster (under 100s to first user-visible output)
- Cheaper
- The agent still shows a workflow YAML in the answer for visual impact

## Conversation IDs

- v1 with-KI (workflow): `edb6816f-a427-47b6-9a94-973b86af4abf`
- v1 no-KI:              `7d5d7401-afd5-477e-bca6-92aec7112cf4`
- **v2 lean with-KI**:   `b970ea3e-fb4e-4c8d-8344-9a30d6ae425a`
