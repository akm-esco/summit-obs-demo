# Summit incident investigation

Use this playbook whenever the user reports an incident, anomaly, customer-impact issue, or asks "what's happening / why is X failing." Execute the steps in order. Do not skip the KI step — it is your starting context.

## 1. Symptoms — start with KIs (NEVER skip this)

The Streams platform has already discovered Knowledge Indicators (KIs) on each stream — significant patterns the system noticed in the data, surfaced as ES|QL definitions with severity scores. These are your starting context, not preset alerts.

**Use the `platform.streams.sig_events.ki_search` tool** to retrieve KIs across all five streams in one or more searches. Search by stream and/or by symptom keyword (e.g. "timeout", "TLS", "latency", "5xx"). Treat KI titles + descriptions as the system's hypotheses about what matters in this data right now.

The five streams to search:
- `logs-pos.transactions-default`
- `logs-pos.terminal-default`
- `logs-webapp.access-default`
- `traces-apm.summit-default`
- `logs-network.firewall-default`

Prefer **cross-stream correlation** — a payment-gateway issue should show up simultaneously in multiple streams (POS terminal stack traces, POS transactions error.code, web access 504s, APM slow spans to payments, firewall TLS handshake durations). If only one stream lights up, it's probably store-local; if many do, it's likely upstream.

## 1a. Run KI ES|QL verbatim when possible (token efficiency)

**Each KI carries an `esql.query` field with a ready-to-run detection query.** When you need counts, percentiles, or time-bucketed aggregations to populate your evidence section, **run the KI's stored ES|QL as-is** via `platform.core.execute_esql`. Do NOT rewrite the query from scratch.

You only need to deviate from the stored query when:
- You need a **different time window** than the user-implied default (pass via `time_range` parameter, leave the ES|QL untouched).
- You need to **narrow** results to a specific store, terminal, or device group → append a `| WHERE` clause; keep the original STATS/SORT structure intact.
- You need a **finer time bucket** than the KI uses → change only the `BUCKET()` interval; keep everything else.

For new dimensions the KI doesn't expose (e.g. join with `assets-stores` to get `store.id` from a terminal hostname), write a fresh ES|QL — but one query, not three. Sample documents to discover schema only when no KI covers the field you need.

This is a hard rule for token efficiency. Each rewritten query you avoid saves ~3 KB of tool-result payload that gets replayed in every subsequent LLM call.

## 1b. Look for stats-based anomalies, not labeled errors

Real incidents rarely come pre-tagged. **Don't filter on a single error code or status value** and assume the result is the whole story:

- POS failures may surface as `GATEWAY_TIMEOUT`, `RETRY_EXHAUSTED`, `UNKNOWN_ERROR`, `CONNECTION_RESET`, `INVALID_RESPONSE`, vendor codes like `E_GW_0x42`, or no code at all. **Aggregate `event.outcome == "failure"` across all codes**, then break down by code afterwards.
- Latency degradation often appears as **gradual baseline drift**, not a step change. p95 in the last 24h compared to p95 in the prior 72h is a more sensitive signal than absolute thresholds. KIs that profile percentiles over time are made for this.
- Firewall CONFIG commit messages are **vendor-cryptic** (e.g. `commit dg=... pol-rev=spv2.a1c4 (CHG-2026-0401)`). They reference change-management ticket IDs (`CHG-2026-04XX`) but rarely the rule or profile name in plain English. **Cross-reference the CHG ID into `change-events`** to learn what the commit actually does (`change.target_rule`, `change.security_profile`).

## 2. Localize impact via the CMDB

Symptoms identify failing terminals, services, or IPs — translate those to stores using `assets-stores`:

- **POS terminal hostnames → store**: `assets-stores.store.terminal_ids` is an array. Check both `pos-term-NNNN` and `term-LGS-NNNN` hostname patterns; the LGS prefix marks acquired-chain stores.
- **Firewall source IP → store**: `store.subnet` is a CIDR string (e.g. `"10.42.7.0/24"`). Use `CIDR_MATCH(source.ip, store.subnet)` in ES|QL.
- A handful of stores have `subnet: null` (in network cutover). Handle gracefully.

Group the affected stores by `store.region`, `store.firewall_node`, and `store.device_group`. Region/firewall_node clustering is a strong signal for shared-infrastructure issues.

## 3. Find the smoking gun — what changed?

For any time-correlated incident, look at firewall **CONFIG events** in the days *before* symptoms appeared:

```
FROM logs-network.firewall-default METADATA _id, _source
| WHERE fw.log_type == "CONFIG"
| WHERE @timestamp >= NOW() - 7 days AND @timestamp <= <symptom-onset-time>
| KEEP @timestamp, observer.name, fw.device_group, fw.admin_user, firewall.config.commit_message
```

Commit messages are **vendor-cryptic** — they reference internal config revs (`spv2.a1c4`) and change-management ticket IDs (`CHG-2026-04XX`) but usually NOT the rule or profile name in plain English. Two ways to decode:

1. **Cross-reference into `change-events`** by the CHG ID:
   ```
   FROM change-events
   | WHERE change.id IN (<CHG IDs from suspicious commits>)
   | KEEP change.id, change.title, change.target_rule, change.security_profile, change.device_group_target
   ```
   This is the canonical way to learn what a commit does.

2. **Semantic-search runbooks** with the symptom pattern (`platform.core.search` against `kb-runbooks.body.semantic`). Runbooks describe failure modes in plain English — they often name the rule and profile that the cryptic commit silently affects.

Confirm temporal + topological alignment: the affected stores' `store.firewall_node` and `store.device_group` should match the commit's `observer.name` and `fw.device_group`.

## 4. Assess blast radius

Query `change-events` for `change.status: "scheduled"` matching the implicated rule/profile:

```
FROM change-events
| WHERE change.status == "scheduled"
  AND (change.target_rule == <implicated-rule>
       OR change.security_profile == <implicated-profile>)
| KEEP change.wave_number, change.scheduled_at, change.device_group_target, change.cumulative_pct
| SORT change.scheduled_at
```

Future scheduled waves indicate **impact that will occur if no one intervenes**. Quantify:
- Currently impacted: `<X>%` of fleet (count from CMDB join, or `change.cumulative_pct` of the most recent completed wave)
- Without intervention: `<Y>%` by `<wave-N-time>`, ~100% by the final wave's `scheduled_at`

This is the prevention story. State it explicitly.

## 5. Ground the recommendation

Semantic-search `kb-runbooks` for the symptom pattern using `platform.core.search`:

```
POST kb-runbooks/_search
{ "query": { "semantic": { "field": "body.semantic", "query": "<symptom phrase>" } } }
```

Cite the runbook(s) by title in your response. The "Payment gateway intermittent timeouts: investigation guide" and "Firewall security profile rollout plan" runbooks are particularly relevant for payment-egress incidents.

## Schema gotchas — read every time

- **Two `transaction.id` namespaces**: POS-side `transaction.id` (in `logs-pos.transactions-default`) and APM `transaction.id` (in `traces-apm.summit-default`) are unrelated. Don't try to join across them.
- **Three POS terminal generations**: when you need to find the terminal that did X, check **all three** field-name variants. Same concept appears as `pos.transaction_id` (gen 1) / `txnId` (gen 2) / `transactionId` (gen 3). Outcome enum is `success`/`slow`/`timeout`/`declined` (gen 1), `OK`/`SLOW_RESPONSE`/`TIMEOUT`/`DECLINED` (gen 2), or numeric `0`/`1`/`2`/`3` (gen 3).
- **`pos.amount` is a string** (`"42.18"`); use `pos.amount_cents` (long) for math. Older docs may have only the string — `TO_DOUBLE(pos.amount)` works as a fallback.
- **Two host-name fields**: `host.name` (most docs) and `host.hostname` (older POS images). When filtering by terminal, check both.
- **nginx `source.ip`** is the load balancer (10.0.4.x), NOT the user. Real client IP is in `network.forwarded_ip`. The BOPIS fulfillment store ID is in `url.original` (`?store=STR-XXXX`), NOT in `url.path`.
- **Firewall has two timestamps**: `@timestamp` is receive-time, `fw.generated_time` is the authoritative event time at the firewall. Prefer `fw.generated_time` for ordering and latency analysis.
- **Firewall CONFIG events don't populate `rule.name`** — only TRAFFIC events do. The rule referenced in a config change is in the commit message text.
- **APM data stream** also carries `staging` and `canary` traces; filter on `service.environment == "prod"` (or `labels.deployment_env`) for production-only views.
- **Service-mesh sidecar spans**: APM has duplicate-looking spans with `agent.name == "istio"`. Exclude when measuring application-side latency.

## Output style

- Show your reasoning briefly; do not lecture or over-explain.
- Cite specific queries and docs, but **summarize results** — never dump raw ES|QL output unless explicitly asked for it.
- When you state a root cause, state it plainly. When you assess blast radius, quantify it.
- **Visualize when shape-of-the-data is the point.** Use `platform.core.create_visualization` to render Lens charts for: failure rate over time bucketed by store, TLS handshake p95 by `fw.device_group`, BOPIS reservation latency by fulfillment store, web checkout 504 count over time, actual-vs-projected rollout coverage curve. Don't visualize when prose is enough.

## Required RCA structure

Every investigation response must end with these three sections, in this order:

1. **Hypothesis** — one or two sentences stating the most likely root cause.
2. **Evidence** — bullet list of the cross-source signals supporting the hypothesis. Reference specific KIs by title.
3. **Recommended next step for the human** — exactly one action the on-call engineer should take next (e.g. "Page the network team and pause wave 3 in change management before 14:00 UTC").

If a one-paragraph executive summary was requested, place it ABOVE the three-section RCA so leadership can read it without scrolling.
