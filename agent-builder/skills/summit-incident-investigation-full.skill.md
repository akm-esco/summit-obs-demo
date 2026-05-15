# Summit incident investigation (full)

Use this playbook whenever the user reports an incident, anomaly, customer-impact issue, or asks "what's happening / why is X failing." Execute the steps in order. Do not skip the KI step — it is your starting context. Always end the response with a Workflow YAML drafted via the workflow tools.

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

Once you've collected the relevant KIs, run their ES|QL via `platform.streams.query_documents` or `platform.core.execute_esql` to get actual occurrences and counts in the time window of interest. This converts KI definitions into concrete evidence.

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

Then **semantic-search** the commit messages — `firewall.config.commit_message.semantic` is a `semantic_text` field. Use `platform.core.search` with a semantic query like *"TLS inspection or certificate validation changes on payment egress"* against `kb-runbooks` and similar phrasing against firewall CONFIG. Vocabulary in commit messages (e.g. "sec-profile sp-tls-strict", "sni inspection") rarely matches keyword search; semantic retrieval is what makes the connection.

When you find a candidate config change, cross-reference with the affected stores' `store.firewall_node` and `store.device_group` to confirm temporal + topological alignment.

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
- Currently impacted: `<X>%` of fleet
- Without intervention: `<Y>%` by `<wave-N-time>`, ~100% by the final wave's `scheduled_at`

This is the prevention story. State it explicitly.

## 5. Ground the recommendation

Semantic-search `kb-runbooks` for the symptom pattern using `platform.core.search`. Cite the runbook(s) by title.

## 6. Draft a remediation Workflow YAML

Use the `platform.workflows.*` tools to draft a runnable Workflow YAML that — when approved by a human — would execute the remediation:

1. Use `get_step_definitions`, `get_trigger_definitions`, `get_connectors`, `get_examples` to learn the Workflow schema and available connectors on this project.
2. Build a YAML with sensible steps: pause in-progress / scheduled waves of the implicated change, notify the responsible team via the `Elastic-Cloud-SMTP` connector (or Slack if available), open an incident ticket, and provide a rollback step.
3. Validate via `validate_workflow`, then persist via `workflow_set_yaml`.

Do not execute the workflow — only draft it. Show the YAML inline in your response.

## Schema gotchas — read every time

- **Two `transaction.id` namespaces**: POS-side `transaction.id` (in `logs-pos.transactions-default`) and APM `transaction.id` (in `traces-apm.summit-default`) are unrelated.
- **Three POS terminal generations**: `pos.transaction_id` (gen 1) / `txnId` (gen 2) / `transactionId` (gen 3). Outcome enum is `success`/`slow`/`timeout`/`declined` (gen 1), `OK`/`SLOW_RESPONSE`/`TIMEOUT`/`DECLINED` (gen 2), or numeric `0`/`1`/`2`/`3` (gen 3).
- **`pos.amount` is a string** (`"42.18"`); use `pos.amount_cents` (long) for math.
- **Two host-name fields**: `host.name` and `host.hostname` — check both.
- **nginx `source.ip`** is the load balancer; real client IP is in `network.forwarded_ip`. The BOPIS fulfillment store ID is in `url.original` (`?store=STR-XXXX`), not `url.path`.
- **Firewall has two timestamps**: `fw.generated_time` is authoritative (not `@timestamp`).
- **Firewall CONFIG events don't populate `rule.name`** — only TRAFFIC events do.
- **APM data stream** carries `staging`/`canary` traces; filter on `service.environment == "prod"` for production-only.
- **Service-mesh sidecar spans**: APM has duplicate-looking spans with `agent.name == "istio"`. Exclude when measuring application latency.

## Output style

- Show your reasoning briefly; don't lecture.
- Cite specific queries and docs, but **summarize results** — don't dump raw output.
- When you state a root cause, state it plainly. When you assess blast radius, quantify it.
- **Visualize when shape-of-the-data is the point** via `platform.core.create_visualization`.

## Required RCA structure

Every investigation response must end with these four sections, in this order:

1. **Hypothesis** — one or two sentences stating the most likely root cause.
2. **Evidence** — bullet list of cross-source signals supporting the hypothesis. Reference specific KIs by title.
3. **Recommended remediation workflow (YAML)** — the inline Workflow YAML drafted via the workflow tools.
4. **Recommended next step for the human** — exactly one action the on-call engineer should take next.

If a one-paragraph executive summary was requested, place it ABOVE the four-section RCA so leadership can read it without scrolling.
