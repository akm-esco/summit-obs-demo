# Sample run #08 — Lean skill + Claude+curl: KI access vs no KI

Same harness as run 06 (Claude+curl, no Agent Builder), same model, same hard-mode data — but with a **deliberately stripped-down skill**: 51 lines, flow-only, with a 7-item "schema footguns" appendix listing only durable structural facts (POS terminal generations, nginx `source.ip` is the LB, etc.). No incident-specific recipes, no hand-coded query templates, no "for payment incidents check firewall CONFIG events" guidance. The system prompt was matched: identity + pointer to skill + output-style rules. **No telemetry briefing, no schema, no field names, no reference-data hints in the system prompt.**

The change-events index was also expanded for realism: from 7 entries (just the rollout waves) to **35 entries** including 28 ambient distractors (deploys, infra, cert rotations, other firewall changes, feature flags). A naive `FROM change-events | SORT @timestamp DESC` no longer trivially reveals the answer — and one of the distractors is a cert rotation on the *same* `allow-payments-egress` rule.

The two runs differ only in whether the agent is allowed to call `/api/streams/{stream}/queries` (the KI HTTP endpoint).

## Headline numbers

| Metric | A: Lean + KI | B: Lean − KI | Δ |
|---|---|---|---|
| **Sum of tokens** (input + output + cache create + cache read) | 3,182,148 | 1,973,215 | **A pays +61%** |
| Output tokens | 22,464 | 18,630 | A is denser |
| Cache create | 169,537 | 70,191 | A pulls more KI context up front |
| Cache read | 2,990,079 | 1,884,334 | A re-reads more across rounds |
| **Approx model cost** (Sonnet 4.6 @ $3/$15 in/out, $3.75/$0.30 cache) | **$1.87** | **$1.11** | A is +69% |
| Tool uses | 38 | 36 | comparable |
| Distinct curl HTTP requests (self-reported) | 16 | 18 | comparable |
| Wall time (harness, end-to-end) | 358.9s (~6.0m) | 294.7s (~4.9m) | A is +22% |
| Wall time (self-reported, between `date -u` calls) | 4m 12s | 3m 43s | A is +13% |
| **KIs fetched** | 60 across 5 streams | 0 | — |
| **KI ES\|QL run verbatim** | 7 | 0 | — |
| **ES\|QL written from scratch** | 6 | 12 | A leaned on KIs for half its queries |
| **`_mapping` / `_field_caps` calls** | 0 | 1 | both used `_search?size=N` sampling |
| Confidence | high | high | identical |
| Root cause identified | ✅ sp-tls-strict | ✅ sp-tls-strict | identical |
| Workflow YAML drafted | ✅ | ✅ | identical |

Subagent task IDs:
- A (lean + KI): `a4f60cce0885380df`
- B (lean − KI): `a6c4da2ba5eca0453`

## What KI access bought

The KI agent paid more in tokens but produced a qualitatively richer investigation. Three distinguishable things happened:

### 1. KIs absorbed the inventory phase

08A's first 9 tool calls were 2 timestamps + 7 KI-related calls (catalog probe + 5 stream fetches + 1 retry). The agent jumped from KI fetches straight to running KI ES|QL verbatim with **zero upfront schema sampling**. One mid-investigation sample query happened later (call ~17), to confirm a specific field shape.

08B's first 12 tool calls included **3 explicit document samples** (POS transactions, assets-stores, change-events) **plus 1 wasted query from a wrong field guess** (`pos.outcome` → `event.outcome`). Roughly 4 inventory-tax calls before useful insight surfaced.

### 2. It expanded breadth rather than reducing depth

| | Lean + KI | Lean − KI |
|---|---|---|
| Total query shapes computed | **13** (6 from scratch + 7 KI verbatim/derived) | **12** (all from scratch) |
| Distinct dimensions analysed | 8 (failure rate, gateway latency, TLS handshake, error code, terminal-grouped, device-group join, change correlation, APM) | 7 |
| **Negative findings cited as evidence** | ✅ "TLS error KI returned 0 hits → it's latency, not handshake failure" / "PKIX cert KI returned 0 hits → not a cert problem" / "APM external-payment KI returned 0 failures → gateway is healthy" | ❌ |

The KI agent ran roughly the same volume of investigation work, but with a different shape: fewer fresh queries, more pre-curated views, and crucially, **it used "no signal here" as evidence** because the platform had already named the patterns it was checking against. The no-KI agent spent its budget computing affirmative evidence; it didn't go look at TLS-error-specific or cert-validation-specific signals because nothing prompted it to.

### 3. It produced a richer evidence section

Side-by-side diff of the evidence cited:

| Evidence type | A (KI) | B (no KI) |
|---|---|---|
| Time-correlated CHG IDs | ✅ | ✅ |
| Per-device-group failure rate | ✅ (15.0% east, 14.4% NE) | ✅ (10.8% pooled) |
| TLS handshake P95 split | ✅ (6.6–6.9k ms vs 245 ms) | ✅ (6.5k ms vs ~245 ms) |
| Error-code shift over 24h vs 72h | ✅ (RETRY_EXHAUSTED 13×, GATEWAY_TIMEOUT 6×) | ❌ (top-codes only) |
| **Negative findings (TLS error / PKIX / APM all clean)** | ✅ | ❌ |
| **Pre-flight gate violation called out** ("east at 6.6k vs RB-001's 800ms requirement") | ✅ | ❌ |
| Runbook citation | RB-001, RB-002 | RB-001, RB-002 |
| Financial impact | $50K–$80K/day rough order | **$352K/24h declined sales (precise)** |
| Wave-3-fires-in-Xh urgency | ✅ ~33 hours | ✅ |
| Workflow YAML with TLS verification step | ✅ | ✅ |

Net: B was *more direct* and computed a precise dollar figure. A was *broader* and ruled out two adjacent hypotheses (TLS errors, cert problems) the way a careful incident commander would.

## Did the noisier change-events index matter?

Not really — both agents handled it cleanly:

- **A (KI)** filtered `change-events` directly to `security_profile == "sp-tls-strict"` after the KI named the relevant rule. One query, one lookup.
- **B (no KI)** filtered by topology — pulled all CHG IDs it had seen in the firewall CONFIG commits, then queried `change-events` for those specific IDs. Two queries, but tightly scoped.

Neither agent fell for the cert-rotation-on-allow-payments-egress distractor (`CERT-2026-0093`), the rolled-back `sp-monitoring-strict` trial, or the WAF rule update. The noise was real (35 docs returned for a 4-day window) but neither agent ever did a naive "list all changes" — both went directly to *topology-filtered* lookups, which is exactly the workflow a real SRE follows.

**Implication for the demo:** the change-events realism upgrade is good credibility insurance against a senior SRE in the audience saying "no real CMDB looks like that," but it doesn't widen or narrow the KI gap. KIs help upstream of change-events; they don't help with change-events lookup itself.

## Query inventory: what KIs actually absorbed

Classifying all 18 of 08A's ES|QL calls (one was a runbook semantic search):

| Category | Count | What it was |
|---|---|---|
| KI verbatim runs | 6 | Transaction Failure Rate Spike, External Payment Service Span Failures, TLS Handshake Failures, PKIX cert validation, Gateway Latency Degradation, Firewall TLS Handshake Latency Spike |
| KI derivative runs | 4 | Same STATS structure as a KI, narrower WHERE / different bucket / DG breakdown |
| Fresh cross-source queries | 6 | Error-code shift comparison (24h vs prior 72h), per-store rate, top failing terminals, failure by gateway host, terminal-id aggregation for DG join, runbook semantic search |
| Inventory sample | 1 | Mid-investigation `LIMIT 1` to confirm a field shape |
| Total | 18 | |

**The 6 fresh queries are not symptom-detection work.** They're **localization, blast-radius, and ruling-out** — joining stream symptoms to customer-specific topology (`assets-stores`, `change-events`). KIs cannot absorb these because:

- KIs are scoped to one stream; the joins span streams + reference indices
- KIs are pre-computed *general* patterns, not customer-specific topology lookups
- Cross-references into `assets-stores` and `change-events` are intrinsically agent-driven — those indices aren't in the KI corpus

So even with perfect KIs, the agent still has work to do. The realistic split:

| Investigation phase | KI-absorbable? |
|---|---|
| Symptom discovery ("what's anomalous?") | ✅ Fully — this is exactly KI's job |
| Schema/inventory sampling | ✅ Mostly (if KI corpus carries representative samples) |
| Cross-source localization (terminal → store → DG) | ❌ Customer CMDB; not a stream property |
| Blast-radius % calc | ❌ Depends on `assets-stores` + `change-events` joins |
| Pre-incident baseline comparison | 🟡 Partial (if KI metadata includes "expected normal range") |
| Ruling out adjacent hypotheses | 🟡 Partial — KI's *absence* of signal is evidence, but the agent still calls the relevant KIs |
| Change-correlation lookup | ❌ Depends on `change-events` (no KI extraction there today) |
| Workflow YAML drafting | ❌ Output formatting, not KI's domain |

**Realistic upper bound:** KIs absorb roughly **a third** of the agent's tool calls (symptom-detection + most inventory). The remaining two-thirds are customer-specific synthesis the agent has to do regardless.

## Cost-architecture analysis: the breakeven equation

Per-round "carry tax" = total prior tool-result payload × remaining rounds. To compare A vs B honestly, model each tool-result type's typical payload size:

| Tool result type | Typical payload | Why |
|---|---|---|
| KI catalog fetch (one stream, ~12 KIs) | **~12 KB** | Full ES\|QL bodies + metadata per KI |
| Sample doc (`_search?size=2`) | ~3 KB | Two `_source` blobs |
| ES\|QL aggregation result | ~3 KB | Typically 10–30 STATS rows |
| Runbook semantic search | ~5 KB | One full body |

### What each run actually carried

| Source | 08A (KI) | 08B (no-KI) |
|---|---|---|
| KI catalog fetches | 5 × 12 KB = **~60 KB** | 0 |
| Inventory samples | 1 × 3 KB = ~3 KB | 3 × 3 KB = ~9 KB |
| Wasted-field retry | 0 | 1 × 3 KB = ~3 KB |
| Investigation ES\|QL | 16 × 3 KB = ~48 KB | 12 × 3 KB = ~36 KB |
| Runbook search | 1 × 5 KB = ~5 KB | 1 × 5 KB = ~5 KB |
| **Total tool-result payload** | **~116 KB** | **~53 KB** |

A carries ~2.2× B's payload. That payload gets re-read (cache_read) on every subsequent round, which lines up with the measured cache_read ratio (3.0M / 1.9M ≈ 1.58×, weighted because newer turns dominate).

### The breakeven equation

For KIs to be net-token-positive, this has to hold:

```
KI_payload  <  (queries_KI_replaces × per_query_size) + inventory_savings
```

Plugging in this run's averages (per-query ~3 KB, inventory savings ~9 KB):

| Queries KI cleanly replaces | Token budget for KI catalog |
|---|---|
| 3 | `3×3 + 9 = 18 KB` |
| 5 | `5×3 + 9 = 24 KB` |
| 10 | `10×3 + 9 = 39 KB` |

**Today's 60 KB catalog exceeds the budget at every realistic replacement rate.** That's the structural reason KIs lose tokens in the curl harness even when they save inventory + replace queries.

### Why Agent Builder flips the equation

The Agent Builder framework adds a per-round overhead the curl harness doesn't have:

| Per-round Agent Builder overhead | Approx |
|---|---|
| Tool registry (52 tools × schemas) | ~50 KB |
| Skill content re-injected each round | 4–10 KB |
| Conversation/audit metadata | non-trivial |
| **Baseline framework tax** | **~60 KB** |

The Agent Builder no-KI agent already carries ~60 KB/round of pure framework tax on top of its tool results. Adding a 60 KB KI catalog is *relatively* small marginal cost there — and the KI savings (fewer LLM rounds because the agent picks the right query faster) overwhelm it. That's exactly why run 04 measured −34% tokens / −57% TTFT in the Agent Builder framework with the same KIs that cost +69% in the curl harness here.

The two findings aren't contradictory. They're the same equation evaluated under different baseline overheads.

## Platform feedback: relevance-search KIs

The breakeven analysis points at a concrete platform optimization: **index KIs as a searchable corpus and return top-K by relevance, instead of returning the full per-stream catalog.**

### What it is

- Index KIs into ES (e.g. `.streams-ki-catalog`) with `description` and `esql.query` as `semantic_text` (the same primitive `kb-runbooks` already uses).
- Replace `GET /api/streams/{stream}/queries` (returns full catalog per stream) with a single search call:
  ```
  POST /api/streams/knowledge_indicators/search
  { "problem": "intermittent payment authorization timeouts", "top_k": 5 }
  ```
- Cross-stream by default; rank by semantic similarity weighted by severity.

### Projected impact on this run

| | Today (catalog) | With relevance search (5 KIs × ~1 KB each) |
|---|---|---|
| KI fetch tool calls | 5 | **1** |
| KI fetch payload | ~60 KB | **~5 KB** |
| Net carry tax vs no-KI | **+60 − 24 = +36 KB worse** | **+5 − 24 = −19 KB better** |
| Estimated 08A redo cost | $1.87 | **~$0.95** |
| vs. no-KI baseline ($1.11) | +69% | **−15%** |

KIs would flip from a token-tax to a token-savings — in the curl harness, where the framework overhead is near zero. In Agent Builder, the savings would be even larger because the framework absorbs the small remaining overhead trivially.

### Why this is the cleanest piece of platform feedback from the demo

1. **The pattern already exists in the platform.** `semantic_text` ships today; runbooks use it. Extending to KIs is small lift.
2. **It eliminates the "KIs win in some harnesses, lose in others" caveat.** With relevance search, KIs are net-positive in any harness — only the magnitude varies.
3. **It's measurable in this exact demo.** Stand up a prototype index, point the agent at it, re-run 08A, quantify the cost drop. Tight feedback loop for the platform team.
4. **It cleans up the conceptual story.** Today the agent has to know "there are streams; each has a KI catalog; fetch and browse." With relevance search the contract collapses to "tell me your problem; I'll return the platform's most relevant insights." Same shape as runbook semantic search.

### The honest demo positioning

Putting it all together, the value claim that's defensible against any seasoned SRE:

> **Knowledge Indicators absorb roughly a third of the investigation cost — specifically the symptom-detection and pattern-recognition work the platform can do uniquely well — and they make the rest of the investigation faster and better-cited. The remaining two-thirds (cross-source joins, blast-radius calc, change correlation, output synthesis) is the agent's job, no matter how good the KIs get. Today the catalog-fetch payload exceeds the agent-work it eliminates in low-overhead harnesses, so KIs are net-cost in raw curl; with relevance-search KIs (a small platform change), KIs are net-positive in every harness.**

That's three sentences a customer can verify against the data, and it points at one concrete platform improvement.

## Implication for the lean-skill experiment

Recall the original purpose: **strip the skill of all situational insights so we test whether the platform's KIs absorb the cold-start cost.** Two findings:

### Finding 1 — The lean skill works fine. The agent doesn't need pre-loaded insights to solve this.

Both runs, with no schema briefing in the system prompt and only structural footguns in the skill, reached high confidence in 4–5 minutes. Neither got lost. Neither needed to be told "for payment incidents check firewall CONFIG events first." Both correctly:
- Pulled `change-events` early and saw the topology
- Identified the affected device groups via `assets-stores`
- Computed TLS handshake P95 by device_group as the smoking-gun query
- Cross-referenced runbooks for the remediation plan

The "process" half of the skill (KIs first, then streams + reference data, then summarize-with-viz-and-workflow) is enough scaffolding for a competent model. The "insights" the original detailed skill embedded were redundant.

### Finding 2 — KI access is net cost in the Claude+curl harness *with today's catalog API*. Relevance-search KIs would flip it.

The cost-architecture analysis above shows the structural reason: today's catalog payload (~60 KB) exceeds the agent-work it eliminates in a low-overhead harness like Claude+curl. KIs are net-cost there for the same reason they're net-savings in Agent Builder — the equation depends on what *else* is being carried per round. **Relevance-search KIs would shrink the payload to ~5 KB and flip the equation in any harness** (projected: $1.87 → ~$0.95 in this run).

But — and this is the demo-relevant nuance — **even with the catalog approach, the value pattern shifts under the lean skill**. With the heavy skill, KIs and the skill conveyed largely overlapping insights (the skill literally pre-named the queries the KIs surface). Under the lean skill, the KI corpus is the **only** source of pre-discovered insight — which is why run 08A's evidence section is qualitatively richer than run 08B's, why it absorbed the inventory phase entirely, and why it ruled out adjacent hypotheses that 08B silently ignored.

## Cross-run summary (running)

| Run | Skill | Mode | Tokens (sum) | Wall | $ | Quality notes |
|---|---|---|---|---|---|---|
| 06A | heavy | curl + KI | 70.7k* | ~3m 15s | — | KI-cited |
| 06B | heavy | curl no-KI | 54.2k* | ~2m 57s | — | direct |
| 07C | heavy | curl + KI (hard-mode) | 2.29M | 265.9s | $1.52 | KI-cited |
| 07D | heavy | curl no-KI (hard-mode) | 1.88M | 301.1s | $1.00 | financial impact |
| **08A** | **lean** | **curl + KI** | **3.18M** | **358.9s** | **$1.87** | **negative-findings, pre-flight gate** |
| **08B** | **lean** | **curl no-KI** | **1.97M** | **294.7s** | **$1.11** | **precise $352K/24h impact** |

*06A/B reported `total_tokens` only; 07/08 break out cache.

The lean-skill runs are slightly *more* expensive than the heavy-skill runs (08A vs 07C: +39%; 08B vs 07D: +5%) because less prior context means more exploration. The relative gap between with-KI and no-KI within the lean tier is the same shape as the heavy tier.

## Demo angle: "skills hold process; KIs hold insights"

This run validates the framing directly:

1. **The lean skill is what a real team would actually maintain.** Process + structural footguns. No hand-coded recipes that rot when the data changes. A senior SRE in the audience reads the lean skill and thinks "yes, this is what our playbook should look like."

2. **KIs supply the situational insights at run-time.** Things that are *specific to what's happening right now* — the TLS handshake spike, the gateway latency degradation, the absence of TLS errors — the platform discovered automatically, named, scored, and made queryable. The agent didn't have to encode "look for TLS handshake spikes" because the platform already did.

3. **In the Agent Builder framework, this division of labor pays off in tokens AND TTFT** (run 04: −34% tokens, −57% TTFT). In the Claude+curl harness, it pays off in **breadth and provenance** (this run: +61% cost, but ruled out two hypotheses and cited the platform's named patterns in evidence). Both are real value, just paid for differently.

4. **The "lean skill + KI" combination is the only configuration where a customer can plausibly say "I haven't pre-encoded the answer."** The heavy-skill runs implicitly knew the answer was about TLS handshake on the payments egress rule. The lean-skill runs had to discover that on their own. That makes 08A the cleanest "platform did the discovery work" demonstration in the matrix.

## What still needs an Agent Builder run

This sample run only covers the Claude+curl harness. To complete the four-corner story for the lean-skill experiment, also fire:

- `summit-sre-agent-lean` (Agent Builder, lean skill + lean prompt + KI access)
- `summit-sre-agent-lean` with prompt suffix "do NOT call ki_search" for the no-KI variant

Pairing those against 08A/B would let us measure the same "lean skill + KIs" division of labor inside the Agent Builder framework, where the per-round overhead is large enough that KIs flip from net-cost to net-savings.
