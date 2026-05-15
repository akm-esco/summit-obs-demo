# Sample run #05 — Agent Builder vs Claude + raw ES (no MCP, no skill)

Approach **B** from the framing: a fresh Claude subagent given only **bash + curl** + the demo cluster's API key. No Agent Builder skill, no Streams Significant Events / KI APIs (explicitly forbidden in the prompt), no domain knowledge. Discovers everything from raw HTTP.

Same prompt as runs 01–04.

## Headline numbers

| Metric | Lean with-KI agent (run 03) | **Claude + raw ES (B)** | Δ |
|---|---|---|---|
| **Total tokens** | 541,581 | **87,128** | **−84%** |
| Tool calls | 11 (Agent Builder) | 42 attempts / 16 successful curl | comparable bash-vs-AB-tool unit |
| Distinct HTTP requests to cluster | ~13 (ki_search, esql, search…) | 16 | similar |
| **Wall time** | 92.9s TTFT (total ~3 min) | **7m 35s end-to-end** (subagent self-reports 5m 53s of pure investigation) | Agent is **2–4× faster** wall-clock |
| Final answer length | 10,272 chars | ~9,500 chars | comparable |
| Conversation persistence | yes (Kibana conversation history) | no | — |
| Workflow YAML persistence | inline markdown only | inline only | — |
| Visualizations created | 2 Lens charts persisted in Kibana | 5 ES|QL queries described, no charts | agent wins on artifacts |

## Why the token gap is so large

The Agent Builder run carries a fixed per-LLM-round overhead from the framework:
- Full tool registry of the agent's enabled toolset (52 tools × schemas)
- Skill content (~8.7 KB markdown)
- Conversation/session metadata
- All prior tool-result payloads re-injected each round

The subagent paid Claude Code's own system prompt overhead plus only the tools it actually invoked, with no skill content and a smaller tool registry surface for Bash/Read/etc.

That overhead is the cost of the framework's persistence + structure, not pure investigation work.

## Why wall-clock favors the agent

- Agent Builder calls run **server-side, colocated with ES** in GCP us-central1
- The Claude+raw-ES subagent runs from a local laptop in another network — every curl pays internet RTT
- An Agent-Builder-equivalent setup hosted next to ES would close most of this gap

## Quality: not what you'd expect

The Claude+raw-ES run was **at least as thorough** as the lean agent's, sometimes more so:

| Dimension | Lean Agent Builder | Claude + raw ES |
|---|---|---|
| Identifies sp-tls-strict on allow-payments-egress as root cause | ✅ | ✅ |
| Cites the two CONFIG commits with exact timestamps | ✅ | ✅ |
| Quantifies blast radius (current 22% → 100% by 5/11) | ✅ | ✅ |
| Per-device-group p95 latency table | implicit (chart) | ✅ explicit numerical table |
| Per-DG GATEWAY_TIMEOUT failure rate | mentioned | ✅ explicit (7.55% east, 6.84% NE, 0% others) |
| **Revenue exposure estimate** | not produced | ✅ ~$948K (avg failed-txn × txn count, with caveat) |
| Cites POS terminal stack trace by class + line | ✅ | ✅ |
| Cross-references runbooks by ID/title | ✅ (titles) | ✅ (RB-001, RB-002, RB-006, RB-009, RB-010) |
| Cross-stream confirmation (APM cart/inventory) | partial | ✅ (errors jumped 48 → 189 on 5/5) |
| Workflow YAML | persisted attachment | inline, more elaborate steps |
| Suggested follow-ups for postmortem | ✅ | ✅ (more specific) |
| **Self-reported confidence** | implicit | ✅ "high" with rationale |

The raw-ES Claude was **less constrained** by the skill's playbook structure — it ran more discovery queries (16 distinct curl HTTP requests), pulled cross-stream stats more freely, and made specific computations (revenue exposure, per-DG failure rates with absolute numbers) that the agent didn't volunteer.

## What the agent has that raw Claude doesn't

- **Persisted conversation history** in Kibana — the SRE can pick up the thread tomorrow
- **Persisted Lens visualizations** as Kibana saved objects — sharable, embeddable in dashboards
- **Persisted Workflow YAML** as a Kibana workflow attachment that can be triggered with one click
- **Audit log** of agent runs across the org
- **Multi-user reusability** — colleagues can rerun the same agent against the same dataset
- **Tool-result attachments** rendered in the Kibana UI alongside chat
- **No need to manage credentials** locally — the agent runs server-side
- **A skill that codifies "how to investigate"** for the team — version-controlled playbook

## What raw Claude has that the agent doesn't

- **6× lower token cost** for the same investigation
- **Freedom from skill structure** — sometimes finds extra dimensions (e.g. revenue exposure here)
- **Familiar local-dev ergonomics** — bash/curl/python in the user's terminal
- **No Kibana feature-flag gates** — works against any Elasticsearch you have an API key for

## What this means for the demo

The honest pitch:

| Use case | Choose |
|---|---|
| Repeated investigations with the same playbook, by multiple SREs | Agent Builder + skill |
| Need persisted artifacts (charts, workflows, conversation history) shared across the team | Agent Builder |
| Ad-hoc curiosity / one-off investigation by a power user | raw Claude + ES API key |
| Cost-sensitive deployment with high investigation volume | raw Claude (or build your own thin MCP server) |
| Auditable / compliant agent runs with a documented skill | Agent Builder |

For the **demo audience** (retail SREs evaluating Elastic Observability), the value prop isn't *"the LLM is dumb without our skill"* — Claude is plenty capable on raw ES. It's *"persistence, sharability, and a curated skill library that codifies your team's investigation playbook"*.

## Investigation telemetry from the subagent

- Bash tool calls: 42 attempts; 21 successful (initial denials due to settings.local.json allow-list before it was widened)
- Distinct curl HTTP requests: 16
- Wall-clock duration: 17:36:56 → 17:42:49 ≈ 5m 53s of investigation time
- Indices/streams discovered (from `_cat/indices` outward): `assets-stores`, `change-events`, `kb-runbooks`, `logs-pos.transactions-default`, `logs-pos.terminal-default`, `logs-network.firewall-default`, `logs-apm.summit.error-default`, `logs-webapp.access-default`, `traces-apm.summit-default`
- Hypothesis-revising restarts: **0**. The change-events index pointed at the firewall rollout immediately; every subsequent query confirmed.
- Confidence: **high** — three independent signals converge (config commit timestamps + per-DG p95 latency + POS-side stack traces).
