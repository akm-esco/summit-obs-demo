# Data model

## Realism principles
1. **No causal labels in the raw data.** No field says "this is related to the incident." Connections must be made by querying across sources.
2. **Format follows source.** Firewall syslog is text. POS terminal logs are mixed app-log + stacktraces. Web access logs are combined-format text. Only APM and the POS business-event stream are natively structured.
3. **Imperfect parsing.** Ingest pipelines extract what they can; some lines stay as `message`-only with `event.kind: "event"` and no parsed fields. Don't pretend everything parses.
4. **Concurrent noise.** Other unrelated incidents and routine errors run alongside the storyline so the agent has to actually correlate, not pluck the only anomaly.
5. **Identity must be joined, not labeled.** A firewall log knows a source IP, not a store. Mapping IP → store requires a CMDB-style lookup index. That join is the work.
6. **Volumes look real.** High-cardinality fields where they belong (transaction IDs, session IDs, source IPs); not on every doc.
7. **Schemas are not handed to the agent.** Field names, types, and formats follow each vendor's conventions and reflect partial ECS-migration realities. The agent must inspect mappings, sample documents, and reason about formats before it can write a working query. No global "everything's ECS-clean" assumption.

---

## Schema realism — what the agent must discover

Each source has its own vendor conventions, partial-migration artifacts, and format quirks. The agent should be expected to:

- Call `GET <pattern>/_mapping` and `_field_caps` to find candidate fields.
- Sample documents (`_search?size=5`) to see actual values and formats before filtering.
- Use `SHOW COLUMNS` / `DESCRIBE` in ES|QL to discover columns of an index.
- Reason about which timestamp field is authoritative when more than one exists.

Cross-cutting quirks the agent will encounter:

| Concern | What's messy |
|---|---|
| Field naming | Mixed snake_case / camelCase / dotted ECS depending on source vendor and pipeline age. The same concept (transaction id) appears as `transaction.id`, `txnId`, `txn_id`, and `transactionId` across sources — and the POS APM `transaction.id` and POS business-event `transaction.id` are **different ID namespaces** that don't join. |
| ECS migration | Two POS streams underwent partial ECS migration. Older docs still carry legacy top-level fields (`terminal_id`, `duration_ms`) alongside the newer ECS-correct ones (`pos.terminal_id`, `event.duration` in ns). Both exist in production. |
| Timestamps | `@timestamp` is always present, but firewall docs also carry `fw.generated_time` (ms-precision) which is the authoritative event time; receive-time skew can be seconds. POS terminal logs sometimes have a local-time timestamp without offset (older terminal images) — the ingest pipeline normalizes most but not all. APM uses microseconds for durations; everything else uses ms or ns inconsistently. |
| Money | POS amounts are serialized as **strings** in business events (`pos.amount: "42.18"`) to avoid float drift, with a parallel integer `pos.amount_cents: 4218`. Both exist; some old docs only have the string. |
| IPs | nginx `source.ip` is the **load-balancer** IP, not the user. Real client IP is in `network.forwarded_ip` parsed from `X-Forwarded-For`. Firewall TRAFFIC logs use ECS `source.ip`/`destination.ip`, but the vendor-native `fw.src` and `fw.dst` are also retained by the pipeline. |
| Subnets | `assets-stores.store.subnet` is a CIDR string (e.g. `"10.42.7.0/24"`). To filter firewall traffic by store, the agent has to expand to a range query (`source.ip` between `10.42.7.0` and `10.42.7.255`) — ES|QL `CIDR_MATCH` works if the agent finds it. |
| Status / outcome | POS uses `event.outcome: "success"|"failure"`. Firewall uses `fw.action: "allow"|"deny"|"drop"` plus ECS `event.action`. APM uses `transaction.result: "HTTP 2xx"` strings. Web access uses numeric `http.response.status_code`. None are interchangeable. |
| Truncation | POS stack traces beyond 32KB are truncated mid-frame with a `... [truncated]` suffix. The agent shouldn't assume a complete trace. |
| Legacy store IDs | Most stores have `STR-XXXX` IDs. Recently-acquired chain has `LGS-XXXX` (legacy chain prefix). A handful of old records use plain numeric. |
| Partial parses | Firewall and POS-terminal pipelines mark unparsed lines with `event.kind: "event"` and no extracted fields beyond `message`. Some docs only have `@timestamp` + `message`. |

---

## Datasets

### 1. POS terminal logs — `logs-pos.terminal-*` (in Elastic)
Raw application logs from Windows-based POS terminals. log4j-style lines plus Java/.NET stacktraces.

**Source format** (text in `message`):
```
2026-05-05T14:22:13.412-05:00 INFO  [pos-term-0427] PaymentClient - Authorizing tx=T-9f3a2c amount=42.18 USD via gw=payments.acme-pay.net
2026-05-05T14:22:18.502-05:00 WARN  [pos-term-0427] PaymentClient - Authorization slow (5089ms) tx=T-9f3a2c
2026-05-05T14:22:23.611-05:00 ERROR [pos-term-0427] PaymentClient - Authorization failed tx=T-9f3a2c reason=GATEWAY_TIMEOUT
javax.net.ssl.SSLHandshakeException: Read timed out
    at sun.security.ssl.SSLSocketImpl.readHandshakeRecord(SSLSocketImpl.java:1377)
    at sun.security.ssl.SSLSocketImpl.startHandshake(SSLSocketImpl.java:445)
    ...
```

**Parsed fields** (best-effort, via grok/dissect on ingest):
- `@timestamp`, `log.level`, `message`
- Terminal hostname: most docs have `host.name`, but ~15% (older syslog-forwarder image) have `host.hostname` instead. No alias — agent needs to check both.
- `service.name: "pos-payment-client"` for newer images; older docs have `service.name: "PaymentClient"` (mixed-case, vendor literal)
- When the line matches a known pattern, the JSON sidecar produces structured fields — but the fleet has **three terminal generations** that emit different field shapes (refresh hardware was rolled out over several years; all three coexist):
  - Gen 1 (oldest, ~25% of fleet): `pos.transaction_id`, `pos.gateway_host`, `pos.duration_ms`, `pos.outcome`
  - Gen 2 (~50%): `txnId`, `gatewayHost`, `durationMs`, `result`
  - Gen 3 (newest): `transactionId`, `gateway.host`, `gateway.duration_ms`, `gateway.outcome`
- Outcome values are not normalized across generations: `success`/`slow`/`timeout`/`declined` (gen 1), `OK`/`SLOW_RESPONSE`/`TIMEOUT`/`DECLINED` (gen 2), `0`/`1`/`2`/`3` integer codes (gen 3 — mapping in internal docs only).

**Timestamp quirks**:
- ~85% of docs have ISO-8601 with offset (`...-05:00`) parsed cleanly into `@timestamp`.
- ~10% have local time without offset; pipeline assumes store-local based on terminal hostname mapping (which is right most of the time but introduces drift).
- A small fraction (older image) emit syslog-style date `May  5 14:22:13` without year — pipeline defaults to current year, fine until December rollover.

**What's NOT in the doc**:
- store_id (terminal hostname is the only ID; store mapping comes from CMDB)
- root cause hints, "affected by network" labels
- Pre-correlated trace IDs

**Noise**:
- Receipt printer paper-out warnings
- Card reader USB disconnect events
- Routine app startup logs
- Occasional unrelated declines (`reason=INSUFFICIENT_FUNDS`, `reason=INVALID_CVV`, plus the gen-2/gen-3 equivalents)

### 2. POS business events — `logs-pos.transactions-*` (in Elastic)
Structured event stream from the POS backend that aggregates terminal activity. This exists in real retail estates alongside the raw terminal logs.

**Fields** (structured JSON, ECS-aligned for newer schema; older docs carry partial-migration artifacts):
- `@timestamp`
- `event.dataset: "pos.transactions"`, `event.kind: "event"`, `event.outcome: "success"|"failure"`
- `event.duration` in **nanoseconds** (ECS-correct). ~30% of docs (pre-migration, last 90 days only partially upgraded) only have legacy `duration_ms` (number, milliseconds) instead.
- `service.name: "pos-backend"`
- `transaction.id`, `transaction.type` (`sale`/`refund`/`void`). **Different ID namespace** from APM's `transaction.id` — they don't join.
- `pos.terminal_id`, `pos.cashier_id` (hashed). ~30% of older docs still have legacy top-level `terminal_id` field (no `pos.` prefix); both may exist on the same doc due to dual-write during migration.
- Money:
  - `pos.amount`: **string** value preserving 2 decimal places (`"42.18"`) — POS systems serialize money as strings to avoid float drift.
  - `pos.amount_cents`: integer (`4218`). Newer docs have both; older docs only the string. Aggregations need the int form.
  - `pos.currency` (`USD`/`CAD`)
- `pos.payment_method` (`credit`/`debit`/`giftcard`/`cash`)
- `pos.gateway_host` (the egress hostname — same value the agent will see in firewall TRAFFIC `destination.domain`)
- `error.code`, `error.message` (when failed). Codes are an internal enum: `GATEWAY_TIMEOUT`, `GATEWAY_DECLINED`, `READER_FAILURE`, `NETWORK_UNREACHABLE`, plus occasional unmapped raw codes (`E_GW_0x42`) that bubble up from the gateway SDK and aren't in the documented enum.

This stream gives reasonable aggregations for dashboards once the agent figures out the dual-naming and the string-vs-int amount situation. Still no store_id directly — only the terminal id (under one of two field names), which joins via CMDB.

### 3. Store CMDB — `assets-stores` (in Elastic, small reference index)
Slow-changing reference data, the join key for everything. Curated, so cleaner than the log streams — but still has real-world quirks.

**Fields**:
- `store.id`: prefix is **inconsistent due to M&A history**. Most stores: `STR-XXXX`. Recently-acquired chain (~12 stores): `LGS-XXXX`. A few legacy records: plain numeric (`"4421"`). Agent will need to enumerate prefixes when joining.
- `store.name`, `store.region` (`us-east`/`us-west`/`us-central`/`us-south`/`ca-east`/`ca-west`)
- `store.opened_date`
- `store.subnet`: **CIDR string** (e.g. `"10.42.7.0/24"`). To filter firewall traffic by store the agent must convert this to an IP range; ES|QL `CIDR_MATCH(source.ip, "10.42.7.0/24")` works if the agent finds it. Two stores opened within the last 30 days have `null` subnet (cutover not finished).
- `store.terminal_ids`: array of POS terminal hostnames. Most match `pos-term-NNNN`, but the LGS-prefixed stores use `term-LGS-NNNN` (acquired chain naming retained).
- `store.firewall_node`: which edge firewall serves this store (`fw-edge-01` … `fw-edge-07`). This is the join to firewall logs' `host.name` / `observer.name`.
- `store.timezone`: IANA TZ string. Useful for reasoning about local-time POS log quirks.

This is what the agent (or Maya) queries to translate IPs and terminal IDs into stores. Field naming here is consistent (curated), but the value-level inconsistencies (id prefixes, terminal hostname patterns, null subnets) will trip up naive joins.

### 4. Web access logs — `logs-webapp.access-*` (in Elastic)
nginx combined-format access logs from the e-commerce edge.

**Source format** (text in `message`):
```
10.0.4.18 - - [05/May/2026:14:22:18 -0500] "POST /api/checkout HTTP/1.1" 200 482 "https://summitathletics.com/cart" "Mozilla/5.0 ..." rt=0.842 upstream=checkout-svc:8080
```

**Parsed fields** (via standard nginx ingest pipeline):
- `@timestamp`, `http.request.method`, `http.response.status_code`, `http.response.body.bytes`, `http.request.referrer`, `event.duration` (from `rt=`), `service.target.name` (from `upstream=`)
- `event.dataset: "webapp.access"`
- **IP fields are subtle**: `source.ip` is the **load-balancer egress** (e.g. `10.0.4.18`), not the user. Real client IP comes from `X-Forwarded-For` parsed into `network.forwarded_ip`. Filtering on `source.ip` for "users" is a common newcomer mistake.
- URL: `url.path` excludes query string; `url.original` includes it. Some BOPIS endpoint variants only differ in query params (`?fulfillment=store-pickup`).
- `user_agent.original` is always populated; the parsed `user_agent.name` / `user_agent.os.name` are missing on ~5% of docs where the UA-parser failed (bot UAs, malformed strings).
- BOPIS-specific fingerprint: requests to `/api/bopis/reserve` carry a `?store=STR-XXXX` query param identifying the **fulfillment store** — visible only in `url.original`, not `url.path`. This is the key to correlating web latency back to specific stores.

Lots of routine traffic — only a thin slice of `/api/checkout` and `/api/bopis/reserve` requests degrade. Static asset requests dominate volume.

### 5. Web APM — `traces-apm-*`, `logs-apm.error-*` (in Elastic)
Standard APM data from the checkout, cart, and inventory services. Generated to mirror what real APM agents would emit.

**Key fields** (strict APM/ECS schema — cleanest of the sources, but with its own gotchas):
- `service.name` (`checkout-service`, `inventory-service`, `cart-service`)
- `transaction.name`, `transaction.type`, `transaction.duration.us` (**microseconds** — different unit from POS), `transaction.result` (string like `"HTTP 2xx"`, `"HTTP 5xx"`)
- `span.name`, `span.subtype`, `span.duration.us`, `span.destination.service.resource` (e.g. `payments.acme-pay.net:443`, `postgres:5432`)
- `trace.id`, `transaction.id` — **APM-namespace IDs**. Don't join with POS `transaction.id`; same field name, unrelated values. Easy mistake.
- `error.exception.type`, `error.exception.message`, `error.stack_trace` (text). JVM-flavored Java traces; the inventory-service is Java/Spring. Other services are Node.js (different stack-trace format).
- `labels.deployment_env: "prod"` — also `staging`/`canary` traces in the same data stream, must be filtered out.
- Service-mesh sidecar (`istio-proxy`) emits its own spans with `agent.name: "istio"` — extra rows the agent will see when listing spans for a transaction. They look duplicative but aren't.

The relevant signal: `inventory-service` calls to `payments.acme-pay.net` (for tokenized BOPIS payment auth) show climbing span durations on requests where `transaction.name` is `POST /api/bopis/reserve`. Other slow spans (DB queries, recommender service, S3 lookups) are present as noise. Without filtering by the destination resource, the slowness blends in.

### 6. Network firewall logs — `logs-network.firewall-*` (in **GCS**)
Raw syslog-style text, gzipped daily files in a GCS bucket. Ingested via the Elastic Agent **Google Cloud Storage** integration.

**Source format** — CSV-in-syslog, one record per line, dozens of comma-separated fields per record (typical of enterprise edge firewalls):
```
<14>1 2026-05-03T11:14:02-05:00 fw-edge-03 edge-fw 1,2026/05/03 11:14:02,016201001234,TRAFFIC,end,2562,2026/05/03 11:14:02,10.42.7.18,203.0.113.44,,,allow-payments-egress,,,ssl,vsys1,store-subnets,internet,ethernet1/2,ethernet1/1,log-forward-default,2026/05/03 11:14:02,84217,1,51442,443,0,0,0x400000,tcp,allow,5821,4204,1617,16,2026/05/03 11:14:01,4,any,0,7783419182,0x0,10.0.0.0-10.255.255.255,United States,0,8,8,tcp-fin,0,0,0,0,,fw-edge-03,from-policy,...
```

Mixed event types in the same stream:
- `TRAFFIC` — connection records (most volume)
- `THREAT` — IPS alerts (mostly noise: drive-by scans)
- `CONFIG` — admin actions, **including the rule change at T-72h** alongside ~20 other unrelated changes that week (MOTD updates, NAT tweaks, an unrelated allowlist add, etc.)
- `SYSTEM` — daemon restarts, HA failovers

**Parsing** — dual representation. The pipeline maps a subset of CSV columns to ECS, but **retains the firewall's native field set** in a `fw.*` namespace because no one trusts a partial mapping in production.

ECS-mapped fields (subset, present when parsing succeeds):
- `@timestamp` (receive time at the log forwarder)
- `source.ip`, `destination.ip`, `destination.port`, `destination.domain` (when SNI is logged), `network.transport`, `event.action`, `network.bytes`, `event.duration`
- `observer.name` (firewall hostname, e.g. `fw-edge-03`), `observer.product: "edge-fw"`

Native firewall fields (always present on parsed docs — these are the reliable ones):
- `fw.generated_time` — **authoritative event timestamp** at the firewall, ms precision. Differs from `@timestamp` (receive time) by 0–8 seconds typically. For latency analysis, prefer this.
- `fw.log_type` — `TRAFFIC` / `THREAT` / `CONFIG` / `SYSTEM` (the only reliable type discriminator; ECS `event.kind` is not consistently set)
- `fw.subtype` — for TRAFFIC: `start` / `end` / `drop`; for CONFIG: `commit` / `set` / `delete`; etc.
- `fw.action` — `allow` / `deny` / `drop` / `reset-both`. ECS `event.action` mirrors this for TRAFFIC but not for other types.
- `fw.rule` — rule name. **Note**: ECS `rule.name` is set only on TRAFFIC docs; CONFIG docs that touch a rule have the rule name embedded in `message` text, not `rule.name`. Agent must search the diff text for CONFIG correlation.
- `fw.src_ip`, `fw.dst_ip` — duplicate of ECS source/destination IPs, retained for vendor parity
- `fw.app` — application-id (`ssl`, `web-browsing`, `ssh`, `payment-gateway-app`, etc.)
- `fw.bytes_sent`, `fw.bytes_received`, `fw.session_id`
- `fw.zone_from`, `fw.zone_to` — security zones (e.g. `store-subnets` → `internet`)
- `fw.device_group` — config-management grouping (`dg-stores-east`, `dg-stores-central`, etc.) — **this is the field linking firewall events to rollout waves** in `change-events`.

For TLS-decrypted TRAFFIC where SSL inspection is on:
- `tls.handshake.duration_ms` (custom, derived from inner SSL fields when present). **Sparse** — only on a fraction of `fw.app: ssl` flows where decryption is enabled.

CONFIG-specific fields:
- `fw.admin_user`, `fw.config_path` (the config tree path touched, e.g. `vsys1.security-profiles.tls-inspect.sp-tls-strict`), `fw.full_path`, `fw.before_change_detail`, `fw.after_change_detail`
- `firewall.config.commit_message` — synthesized from before/after diffs for human readability, also indexed as `firewall.config.commit_message.semantic` (`semantic_text`) for the semantic search story.

THREAT-specific fields:
- `fw.threat_id`, `fw.threat_name`, `fw.severity`

Unrecognized lines: pipeline marks them with `event.kind: "event"` and leaves only `@timestamp` + `message`. Realistic — about 1–2% of lines fail to parse cleanly.

**What's NOT in the doc**:
- No `store.id` or `store.region` — only `source.ip` and `fw.device_group`. CMDB join required to translate either to stores.
- No "this rule change is the cause" hint.
- No correlation back to POS / web traces — agent must connect via destination domain (`payments.acme-pay.net`) and source IPs.

**What the agent must figure out about this index specifically**:
1. There are two timestamps; `fw.generated_time` is authoritative for ordering.
2. `fw.log_type` is the type discriminator, not `event.kind`.
3. CONFIG events don't populate `rule.name`; rule name is in the commit message text.
4. The `fw.device_group` field is the cleanest join to `change-events.change.device_group_target`, even though neither doc says "we are joinable." The agent infers this from value overlap.

---

## Index/data-stream layout

| Data stream | Source | Volume target (demo window: 96h) |
|---|---|---|
| `logs-pos.terminal-default` | POS terminals (synthetic) | ~2M docs |
| `logs-pos.transactions-default` | POS backend (synthetic) | ~400k docs |
| `assets-stores` (regular index) | CMDB seed | 120 docs |
| `logs-webapp.access-default` | nginx (synthetic) | ~5M docs |
| `traces-apm-default`, `logs-apm.error-default` | APM (synthetic) | ~1M traces, ~5k errors |
| `logs-network.firewall-default` | GCS files via integration | ~3M docs |
| `change-events` (regular index) | Change-management seed | 7 docs (one per rollout wave: 2 completed, 5 scheduled) |
| `kb-runbooks` (regular index) | KB seed | ~12 docs incl. the rollout-plan doc |

Volumes tuned so dashboards feel real but the demo project stays cheap.

---

## Semantic-search surfaces

The demo highlights vector / semantic search in three places. Each uses Elastic's `semantic_text` field type (default ELSER on serverless) so the agent gets retrieval out of the box without us managing embeddings.

### A. POS stack-trace clustering — `logs-pos.terminal-*`
- Add a `message.semantic` field of type `semantic_text` populated from `message`.
- Variability we bake in so this earns its keep:
  - Multiple JVMs and vendor SDKs → different class paths in stack frames (`sun.security.ssl.*`, `org.bouncycastle.*`, `com.acmepay.sdk.*`).
  - Exception messages vary: `"Read timed out"`, `"Remote host terminated the handshake"`, `"connection reset during ssl handshake"`, `"tls handshake exceeded 5000ms"`, `"PKIX path validation failed"` (red herring).
  - Different log line shapes per terminal vendor (some quote `tx=`, some quote `txnId=`, some emit JSON sidecar lines).
- Semantic value: `more_like_this`-style query against an example failing trace surfaces other terminals hitting the same TLS handshake issue across vocab variants. Keyword `SSLHandshakeException` would miss the BouncyCastle-flavored failures.

### B. Firewall CONFIG commit retrieval — `logs-network.firewall-*`
- For CONFIG events only, populate `firewall.config.commit_message` (text) **and** a parallel `firewall.config.commit_message.semantic` (`semantic_text`).
- Locked **option 2** subtlety. The rollout produces **three** target-relevant commits over the window:
  1. **T-72h** (profile creation, fw-edge-01 / wave 1):
     > `update sec-profile sp-tls-strict on rule allow-payments-egress; bump cipher floor and enable deep-inspect for outbound 443`
  2. **T-48h** (wave 2 device-group push, fw-edge-02):
     > `push device-group dg-stores-east commit; sp-tls-strict applied to allow-payments-egress`
  3. *(Waves 3–7 are not yet present in firewall logs at T-0 — they live as `scheduled` entries in the `change-events` index and as a narrative in the rollout-plan KB doc.)*
- Buried among ~20 unrelated commits across the demo window. Sample distractors:
  - `add nat policy nat-warehouse-print for printer subnet`
  - `extend sni inspection coverage on guest-wifi-egress` *(red herring — sounds related, wrong rule)*
  - `add cert pinning bypass for partner-api endpoint` *(red herring)*
  - `rotate management plane tls profile pkcs`
  - `update motd banner for compliance training week`
  - `disable unused policy legacy-fax-out`
  - `tighten threat profile on dmz-inbound rule`
  - `bump session timeout on rule allow-corp-egress`
- Semantic search wins: agent's natural-language query `"changes to TLS inspection or certificate validation affecting outbound payment traffic"` ranks the target commit ahead of red herrings even though it doesn't contain "TLS inspection" or "payment" verbatim. The commit *does* mention `allow-payments-egress`, which the agent can then cross-reference with `rule.name` in TRAFFIC logs from affected subnets.

### C-pre. Change-management plan & wave events
Two pieces of data, both reachable by the agent:

**`change-events` (structured, ~7 docs)** — one per rollout wave, fueling the dashboard's "actual vs. projected" chart.
- `change.id` (e.g. `CHG-2026-0418`), `change.title`, `change.wave_number` (1–7)
- `change.status` (`completed` / `scheduled`), `change.scheduled_at`, `change.completed_at` (null for scheduled)
- `change.firewall_node` (e.g. `fw-edge-03`) — joins to firewall `observer.name`
- `change.device_group_target` (e.g. `dg-stores-central`) — joins to firewall `fw.device_group`
- `change.security_profile`, `change.target_rule` (e.g. `allow-payments-egress`) — for cross-referencing CONFIG commit messages
- `change.affected_subnet_count`, `change.cumulative_pct`
- `change.owner` (network team), `change.ticket_url` (synthetic)

By T-0: waves 1 and 2 are `completed`; waves 3–7 are `scheduled` with future timestamps relative to T-0. This is the data the counterfactual chart renders.

**`kb-runbooks` doc — "Firewall security profile rollout plan: sp-tls-strict"** — narrative form of the same plan, plus rollback procedure. Reachable by semantic search. The agent cites this doc when reporting the prevention angle. Critically, this doc does NOT say "this rollout caused incidents" — it's a routine change plan, dated before symptoms.

### C. Runbook RAG corpus — `kb-runbooks` (regular index, ~12 docs)
- Fields: `title`, `body` (`semantic_text`), `tags`, `last_updated`, `owner`, `url`.
- Sample runbooks (a few relevant, mostly distractor surface):
  - "Payment gateway intermittent timeouts: investigation guide" *(target — describes TLS handshake symptoms, points at firewall path)*
  - "POS terminal hardware troubleshooting"
  - "BOPIS reservation failure playbook"
  - "Network failover playbook"
  - "TLS certificate rotation runbook"
  - "Store opening / IT readiness checklist"
  - "Incident commander handbook"
- Agent uses semantic retrieval to cite the relevant runbook in its RCA narrative.

---

## The joins the agent must make
Each step assumes the agent has already inspected the relevant index mappings and sampled documents to discover the field names — none of these joins are advertised in field aliases or docs.

1. **POS error spike** → identify failing terminals (under whichever vendor field carries the terminal id: `pos.terminal_id`, legacy `terminal_id`, or vendor-B `txnId`-doc terminal hostname in `host.name` / `host.hostname`) → CMDB lookup (`assets-stores.store.terminal_ids` array contains, accounting for `pos-term-NNNN` vs `term-LGS-NNNN` patterns) → resolves to stores/subnets/regions.
2. **Web latency anomaly** → APM `span.destination.service.resource: "payments.acme-pay.net:443"` on `transaction.name: "POST /api/bopis/reserve"`. The payment gateway hostname is the same value the agent sees in POS terminal logs (`pos.gateway_host` in vendor A, `gatewayHost` in vendor B, `gateway.host` in vendor C). Common-string discovery, not a labeled join.
3. **Affected store subnets** → translate CMDB `store.subnet` CIDR strings into `CIDR_MATCH(source.ip, ...)` → query firewall TRAFFIC (`fw.log_type: "TRAFFIC"` AND `destination.domain: "payments.acme-pay.net"` — or `fw.app: "ssl"` if SNI is missing) → observe `tls.handshake.duration_ms` climbing on affected subnets vs. unaffected ones. Use `fw.generated_time` for accurate ordering.
4. **What changed?** → semantic search over firewall CONFIG commit messages (`fw.log_type: "CONFIG"`) in the days before symptoms using `firewall.config.commit_message.semantic` with a query like *"TLS inspection or certificate validation changes on payment egress"* → target commit ranks above red herrings; agent pulls the rule name `allow-payments-egress` and security profile `sp-tls-strict` out of the message text → joins back to step 3 (TRAFFIC logs filtered by `fw.rule: "allow-payments-egress"` from affected subnets confirm temporal correlation).
5. **Why does this look familiar?** → semantic search over `kb-runbooks.body` for the symptom pattern → cites the "Payment gateway intermittent timeouts" runbook to ground the recommendation.
6. **What's the blast-radius if we do nothing?** → query `change-events` for `change.status: "scheduled"` AND `change.target_rule: "allow-payments-egress"` (matched against the rule name extracted in step 4) → returns waves 3–7, their `scheduled_at` dates, and `cumulative_pct` projection. Powers the prevention/ROI narrative.

Step 4 is where the demo earns its keep — temporal reasoning + semantic retrieval across a noisy config stream beats dashboards and keyword search both.

| Index / data stream | Semantic field |
|---|---|
| `logs-pos.terminal-*` | `message.semantic` |
| `logs-network.firewall-*` (CONFIG only) | `firewall.config.commit_message.semantic` |
| `kb-runbooks` | `body` (semantic_text) |
