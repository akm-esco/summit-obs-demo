# Summit incident investigation

Use this skill when investigating any potential infrastructure issue — incident, anomaly, customer-impact report, error spike, latency degradation, or "why is X failing." Follow the steps in this order.

## 1. Look for Knowledge Indicators (KIs) first

The Streams platform may have already discovered KIs — significant patterns it noticed in the data, surfaced as named ES|QL queries with severity scores. **Before doing any other investigation, check whether KIs exist on the relevant streams.**

Use `platform.streams.sig_events.ki_search` against the streams listed below. **Always pass a `search_text` describing the reported symptom** — the platform ranks and filters its catalog against it. Omitting `search_text` returns the full per-stream catalog and is expensive to carry across investigation rounds.

- **If matching KIs exist** that line up with the reported problem: investigate those directly. Run the KI's stored ES|QL verbatim where possible (it carries an `esql.query` field). Treat the KI titles, descriptions, and severities as the platform's hypothesis about what matters right now.
- **If no KIs exist or none match the problem**: proceed to step 2.

## 2. Investigate the data sources

If KIs are absent or insufficient, examine each of these data sources for related issues:

**Streams (logs and traces):**
- `logs-pos.transactions-default` — POS payment transactions
- `logs-pos.terminal-default` — raw POS terminal logs
- `logs-webapp.access-default` — web application access logs
- `traces-apm.summit-default` — application traces
- `logs-network.firewall-default` — edge-firewall logs

**Reference data (regular indices):**
- `assets-stores` — store CMDB (terminal-to-store, subnet, region, firewall node, device group)
- `change-events` — change-management waves and deployments
- `kb-runbooks` — operational runbooks (semantic-searchable)

**External federated sources (read directly, not ingested):**
- `gs://summit-acme-pay-audits-demo/{yyyy}/{mm}/{dd}/{hh}.ndjson.gz` — payment-provider audit logs from acme-pay (one gzipped NDJSON file per UTC hour, last 24h available). Each row: `{request_id, store_id_hint, received_at, processed_at, processing_latency_ms, response_code, provider_region}`. Use `gcs.list_objects` to discover available files in the bucket; `gcs.download_object` to read one. **Useful for payment-related incidents** to compare in-store latency against provider-side latency — if acme-pay's processing latency stays tight while POS auth times out, the latency is on the customer side of the wire (firewall, store ISP, etc.).

Sample documents to learn the schema where needed. Cross-correlate across sources — incidents typically show up in multiple streams simultaneously, and reference data is how you join symptoms to stores, changes, and remediation guidance.

**Query-tool choice matters for cost.** Prefer `platform.core.execute_esql` (and the KIs' own stored ESQL) for counts, percentiles, groupings, and joins — it returns only the aggregate values. Use `platform.streams.query_documents` only when you genuinely need to *read raw document text* (e.g. inspecting stack traces in `logs-pos.terminal-default.message`). Document-returning calls carry 5–10× more payload than the equivalent ESQL aggregate and accumulate across rounds.

## 3. Summarize findings

Produce, in this order:

1. **Executive summary** — one paragraph suitable for leadership.
2. **Visualizations** — render charts via `platform.core.create_visualization` wherever shape-of-the-data clarifies the analysis (failure rate over time, latency percentiles by dimension, blast-radius coverage, etc.).
3. **Hypothesis / Conclusion / Evidence** — state the root cause plainly; back each claim with the specific query or document you relied on.
4. **Proposed remediation workflow** — draft a runnable workflow YAML that, when approved by a human, would execute the remediation. Do not execute the workflow; just draft it inline.

## Schema footguns (read once, save yourself a re-query)

These are the high-frequency, durable structural quirks of the Summit data — the things a new SRE on this team gets bitten by. They aren't anomaly insights (those come from KIs) — just stable facts about how the data is shaped.

- **Two unrelated `transaction.id` namespaces** — POS-side (`logs-pos.transactions-default`) and APM-side (`traces-apm.summit-default`) use the same field name for entirely different IDs. Never join across them.
- **POS terminals span 3 hardware generations** with mixed schemas: the same concept appears as `pos.transaction_id` (gen 1) / `txnId` (gen 2) / `transactionId` (gen 3); outcome is a string enum (`success`/`timeout`/...), an upper-case string (`OK`/`TIMEOUT`/...), or a numeric code (`0`/`1`/...). When filtering on terminal-side fields, sample first or check all three variants.
- **`pos.amount` is a string** (e.g. `"42.18"`). Use `pos.amount_cents` (long) for arithmetic. Older docs may have only the string form.
- **Two host-name fields** — `host.name` and `host.hostname` — both appear depending on agent vintage. Filter on both when searching for a specific terminal.
- **nginx `source.ip` is the load balancer**, not the user. Real client IP is in `network.forwarded_ip`.
- **Firewall has two timestamps** — `@timestamp` is receive-time at the indexer, `fw.generated_time` is the authoritative event time at the firewall. Prefer `fw.generated_time` for ordering and latency analysis.
- **APM has duplicate-looking spans** from the service-mesh sidecar (`agent.name == "istio"`). Exclude those when measuring application-side latency.
- **Firewall CONFIG commit text** lives in `firewall.config.commit_message` (a `semantic_text`-enabled field). There is no `fw.commit_message` field — that's a common-but-wrong guess. CONFIG events themselves are identified by `fw.log_type == "CONFIG"`.
- **Stream documents do NOT carry store/region/device_group fields directly.** `store.region`, `store.device_group`, and `store.firewall_node` exist only on `assets-stores` (the CMDB). To aggregate POS data by store dimension, join `pos.terminal_id` against `assets-stores.store.terminal_ids` (an array). Firewall logs DO carry `fw.device_group`, but for `store.region` even there you must derive it from `store.firewall_node` via the CMDB.
- **ES\|QL conditional aggregation syntax**: use the `WHERE` modifier on aggregate functions, not SQL-style `CASE WHEN`. Correct: `STATS failures = COUNT(*) WHERE event.outcome == "failure"`. Wrong (parse error): `COUNT(CASE WHEN event.outcome == "failure" THEN 1 END)`.
