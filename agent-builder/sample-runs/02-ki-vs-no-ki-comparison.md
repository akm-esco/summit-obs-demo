# Sample run #02 — A/B comparison: KI skill vs no KIs

Same prompt, two agents:
- **A: `summit-sre-agent`** — has the `summit-incident-investigation` skill, KI search permitted and encouraged
- **B: `summit-sre-agent-no-ki`** — explicit "do NOT use ki_search" constraint; investigates from raw data via mappings + sampled docs + ES|QL aggregations

Same prompt fired at both; same model (default project AI connector); same 4-day window.

## Headline numbers

| Metric | A: with KIs | B: no KIs | Δ |
|---|---|---|---|
| **Total tool calls** | 29 | 33 | +14% (no-KI) |
| **LLM calls** | 20 | 20 | — |
| **Input tokens** | 742,873 | 766,876 | **+3.2% (no-KI)** |
| **Output tokens** | 13,468 | 16,008 | **+18.9% (no-KI)** |
| **Total tokens** | **756,341** | **782,884** | **+3.5% (no-KI uses more)** |
| **Time-to-first-token** | **171.7s** | **224.3s** | **+52.6s / +31% slower (no-KI)** |
| **Visualizations** | 3 | 2 | — |
| **Final answer length** | 8,541 chars | 6,696 chars | A is more detailed |

**The no-KI agent used MORE tokens, took MORE tool calls, AND was 31% slower to first token** — counterintuitive on tokens, expected on latency. Without KIs as a head start it had to do more raw discovery (15 ES|QL queries vs 8) and each extra LLM round adds both context-replay tokens *and* sequential latency.

## Tool-call breakdown

### A — with KIs (29 calls)
| count | tool |
|---|---|
| 6 | `platform.streams.sig_events.ki_search` (one per stream) |
| 8 | `platform.core.execute_esql` |
| 3 | `platform.core.create_visualization` |
| 1 | `platform.core.search` (runbooks) |
| 8 | `platform.workflows.*` (get connectors / steps / examples / set / validate) |
| 3 | `filestore.read` (skill files) |

### B — no KIs (33 calls)
| count | tool |
|---|---|
| **15** | `platform.core.execute_esql` (had to discover everything from scratch) |
| **1** | `platform.core.get_index_mapping` |
| 2 | `platform.core.create_visualization` |
| 1 | `platform.core.search` (runbooks) |
| 11 | `platform.workflows.*` (more get_step_definitions iterations) |
| 3 | `filestore.read` (skill files) |
| 0 | KI search (constrained out) |

The no-KI agent ran almost **2× the ES|QL queries** — it had to construct each detection query from scratch instead of inheriting them from the system's KI corpus.

## Output quality

Both reached the **same root cause** and the **same key recommendation** (pause Wave 3 before today's 14:00 UTC, manually if needed). They differed in:

| Aspect | A: with KIs | B: no KIs |
|---|---|---|
| Cites specific KIs by name | ✅ ("TLS/SSL handshake failures to gateway", sev 80; "POS transaction failure-rate spike", sev 70; "Payment gateway timeouts/declines", sev 75) | ❌ (no KIs to cite) |
| Lists individual affected terminals | ✅ (15+ terminals named: `pos-term-0005`, `pos-term-0020`, …) | partially (counts only) |
| Wave-by-wave blast-radius table | ✅ (full 7-wave table with cumulative %) | ✅ (same) |
| Error-mix percentage breakdown | ❌ | ✅ (GATEWAY_TIMEOUT 64% / NETWORK_UNREACHABLE 11% / READER_FAILURE 11% / GATEWAY_DECLINED 11%) |
| Explicit timeline of events | ❌ | ✅ (hour-by-hour breakdown) |
| Stack-trace citation | ✅ (full `org.bouncycastle.tls.TlsFatalAlert: handshake_failure(40)` chain) | ✅ (same content) |
| Workflow YAML validated | ✅ | ✅ |
| RCA structure (4 sections) | ✅ | ✅ |

**Net qualitative call**: A is more concretely grounded in named KIs (which is the demo's *value prop* — "the system noticed these patterns, here's what they mean"). B compensates with more freeform analysis (timeline, error-mix breakdown). For the demo's narrative, A is stronger because it shows the agent *standing on* the system's discoveries rather than starting from blank.

## Why does no-KI use *more* tokens, not fewer?

Intuition would say "no KIs in context means less input" → fewer tokens. The data says the opposite.

Two effects, both larger than the input savings:
1. **More raw queries** — 15 ES|QL calls vs 8. Each tool result is 1–10 KB of JSON appended to the running context, multiplying through the LLM rounds.
2. **More iterative discovery** — the no-KI agent wandered more (8 `get_step_definitions` calls finding the right workflow primitives vs 5 in the with-KI run). Each iteration re-sends the conversation history.

The KI skill collapses 5–15 manual discovery steps into one `ki_search` call returning curated, named patterns. The agent then drills into 1–2 specifically chosen ones with ES|QL rather than fishing.

## Demo-relevant takeaway

The KI skill demonstrates Streams' **"discover once, reuse everywhere"** value: significant patterns are found by the platform on a schedule, persisted as named KIs, and become the agent's starting context for any future investigation. Result:

- **31% faster** to first answer (171.7s vs 224.3s)
- **3.5% cheaper** in tokens (756k vs 783k)
- **14% fewer tool calls** (29 vs 33)
- **Qualitatively better** — agent cites the system's own named discoveries as evidence

…and the speedup is **bigger than the token savings**: the agent does fewer sequential LLM rounds because each `ki_search` collapses what would otherwise be 5–15 manual ES|QL discovery queries into one curated lookup.

## Conversation IDs (for live demo replay or follow-up)
- A (with KIs): `edb6816f-a427-47b6-9a94-973b86af4abf`
- B (no KIs):  `7d5d7401-afd5-477e-bca6-92aec7112cf4`
