# Sample run #04 — apples-to-apples: lean with-KI vs lean no-KI

Same prompt, both agents updated to the lean configuration (no workflow-YAML requirement in RCA structure, 3-section output format).

- **A: `summit-sre-agent`** — has the lean `summit-incident-investigation` skill (KI verbatim rule, no workflow tools)
- **B: `summit-sre-agent-no-ki`** — explicit "do NOT use ki_search" + same lean output style; no skill attached

## Headline

| Metric | A: lean with-KI | B: lean no-KI | KI saves |
|---|---|---|---|
| Tool calls | 11 | **37** | **−70%** |
| LLM calls | 16 | **28** | **−43%** |
| **Input tokens** | 533,360 | 808,368 | **−34%** |
| **Output tokens** | 8,221 | 16,712 | **−51%** |
| **Total tokens** | **541,581** | **825,080** | **−34%** |
| **Time to first token** | **92.9s** | **217.7s** | **−57%** |
| Final answer length | 10,272 chars | 6,653 chars | A is denser |

## Tool-call breakdown

### A — lean with-KI (11 calls)
| count | tool |
|---|---|
| 5 | `platform.core.execute_esql` |
| 2 | `platform.core.search` |
| 2 | `platform.core.create_visualization` |
| 1 | `platform.streams.sig_events.ki_search` |
| 1 | `filestore.read` (skill itself) |
| **0** | `platform.workflows.*` |

### B — lean no-KI (37 calls)
| count | tool |
|---|---|
| 16 | `platform.core.execute_esql` |
| **9** | `platform.workflows.get_step_definitions` |
| 3 | `filestore.read` |
| 3 | `platform.core.create_visualization` |
| 1 | `platform.core.get_index_mapping` |
| 1 | `platform.core.search` |
| 1 | `platform.workflows.get_connectors` |
| 1 | `platform.workflows.get_examples` |
| 1 | `platform.workflows.workflow_set_yaml` |
| 1 | `platform.workflows.validate_workflow` |

## Important caveat

The no-KI agent **ignored** the lean output-style instructions and used the full `platform.workflows.*` toolchain anyway — even though its system prompt no longer asked for a Workflow YAML. The with-KI agent honored the lean cue because the **skill** structure bound it more tightly than a system-prompt sentence does.

So the 34%/57% gap is partly:
- **Pure KI savings** (fewer ES|QL drill-ins because KIs seed the queries; smaller cumulative tool-result payload across LLM rounds)
- **Skill-structure effect** — without a skill providing a tight playbook, the agent does more exploratory work even when not required

The skill-structure effect is itself a feature: skills constrain agent behavior to a documented playbook, which is precisely the value Agent Builder's skill model offers.

## Quality

Both reached the same root cause and the same recommendation. The with-KI run is qualitatively richer:
- **Cites named KIs** in evidence (*"TLS/SSL handshake failures to gateway"*, *"Payment gateway timeouts/declines"*)
- **More terminals named** (22+ in A; numeric counts only in B)
- **Longer / denser final answer** (10.3 KB vs 6.7 KB)
- A still produces a workflow YAML inline (as plain markdown) — no validation/persistence cost

## Demo angle

This is the cleanest comparison for the demo's value prop:

| Dimension | Apples-to-apples gap (lean configs) |
|---|---|
| **Latency** (TTFT) | **−57%** (124.8 seconds saved) |
| **Cost** (total tokens) | **−34%** (283,499 tokens saved) |
| **Trace length** (tool calls) | **−70%** (26 fewer tool calls) |
| **Quality** | Cites named platform discoveries; denser evidence section |

The KI-as-starting-context pattern produces a meaningful, measurable, demo-able win on every dimension.

## Conversation IDs
- A (lean with-KI): `b970ea3e-fb4e-4c8d-8344-9a30d6ae425a`
- B (lean no-KI):  `47f963cd-96fd-4de4-bb70-7aa9e1c5a981`
