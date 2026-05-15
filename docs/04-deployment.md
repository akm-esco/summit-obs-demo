# Phase 4 — deployment runbook

Apply the templates, pipelines, and ingest data once the serverless project is up.

## Prereqs

A serverless **Observability** project with:
- `ES_URL` — the project's Elasticsearch endpoint
- An API key with `cluster:manage` and write access to all `logs-*`, `traces-*`, `assets-stores`, `change-events`, `kb-runbooks` indices/data streams
- A GCS bucket the project's Agent integration can read from
- A GCS service account JSON credential with `roles/storage.objectViewer` for that bucket (used by Elastic Agent), and a separate (or same) credential with `roles/storage.objectCreator` for our upload script

Local Python deps:
```sh
pip install requests google-cloud-storage
```

## Environment variables

```sh
export ES_URL='https://....es.io'
export ES_API_KEY='base64-api-key'         # preferred
# or:
# export ES_USER=elastic ; export ES_PASSWORD=...

export GCS_BUCKET='summit-obs-demo-firewall'
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa.json
```

## Step-by-step

### 1. Generate data (already done if you've run Phase 3)

```sh
python -m generator.main --clean
python -m scripts.validate
```

Expected: 10/10 checks pass, ~3M docs across `data/`.

### 2. Apply templates, pipelines, regular indices

```sh
python -m ingest.deploy.apply
```

This PUTs:
- 6 ingest pipelines (currently just `logs-network.firewall@parse`; placeholders will follow if needed)
- 6 index templates (data streams: `logs-pos.terminal-*`, `logs-pos.transactions-*`, `logs-webapp.access-*`, `traces-apm.summit-*`, `logs-apm.summit.error-*`, `logs-network.firewall-*`)
- 3 regular indices (`assets-stores`, `change-events`, `kb-runbooks`)

`semantic_text` fields will be populated automatically using the project's default inference endpoint (ELSER on serverless).

### 3. Bulk-index the in-Elastic streams

```sh
python -m ingest.deploy.bulk_index
```

This uploads, in order:
- CMDB → `assets-stores`
- change-events → `change-events`
- runbooks → `kb-runbooks` (semantic_text inference will run during indexing — slower than other streams)
- POS terminal logs → `logs-pos.terminal-default` (semantic_text on `message` adds latency; expect ~10–30 min for 870k docs depending on inference throughput)
- POS business events → `logs-pos.transactions-default`
- web access → `logs-webapp.access-default`
- APM → `traces-apm.summit-default` + `logs-apm.summit.error-default` (auto-routes by `processor.event`)

To skip the heaviest stream during dev:
```sh
python -m ingest.deploy.bulk_index --only cmdb change-events runbooks pos-transactions webapp-access apm
```

### 4. Upload firewall files to GCS

```sh
python -m ingest.deploy.upload_gcs --dry-run    # sanity check
python -m ingest.deploy.upload_gcs
```

Object layout in the bucket:
```
firewall/2026/05/02/edge-fw-2026-05-02-14.log.gz
firewall/2026/05/02/edge-fw-2026-05-02-15.log.gz
...
```

### 5. Configure the Elastic Agent GCS integration

In Kibana → Integrations → Google Cloud Storage:

- **Buckets**: add the bucket name configured above
- **Object prefix**: `firewall/` (matches `--prefix` passed to `upload_gcs.py`)
- **File type / decoder**: text (one event per line; the file is gzipped — the GCS integration auto-decompresses `.gz`)
- **Output data stream**: `logs-network.firewall-default`
- **Expand events from messages**: leave off — we want one doc per syslog line
- **Pipeline**: ensure the data stream's index template default pipeline (`logs-network.firewall@parse`) takes effect (it should via the index template's `index.default_pipeline` setting). If the integration overrides per-policy pipeline, set it to `logs-network.firewall@parse` explicitly.

The integration polls (default every 5 minutes), reads new objects, sends each line to Elasticsearch, and the index template's default pipeline parses syslog → ECS + `fw.*` fields.

### 6. Verify ingestion

Spot-checks (run after a few minutes for the GCS poll to fire):

```sh
# Counts
GET logs-pos.terminal-default/_count
GET logs-network.firewall-default/_count    # should approach 360k

# Schema discovery the agent will rely on
GET logs-pos.terminal-default/_mapping
GET logs-network.firewall-default/_mapping

# A semantic search smoke test
POST kb-runbooks/_search
{
  "query": {
    "semantic": {
      "field": "body.semantic",
      "query": "intermittent payment gateway timeouts and TLS handshake issues"
    }
  }
}
```

Expected: the "Payment gateway intermittent timeouts: investigation guide" runbook ranks first.

```sh
# Anomaly visible in firewall
POST logs-network.firewall-default/_search
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        {"term": {"fw.log_type": "TRAFFIC"}},
        {"term": {"rule.name": "allow-payments-egress"}},
        {"range": {"@timestamp": {"gte": "now-12h"}}}
      ]
    }
  },
  "aggs": {
    "by_dg": {
      "terms": {"field": "fw.device_group", "size": 10},
      "aggs": {
        "p95_handshake": {
          "percentiles": {"field": "tls.handshake.duration_ms", "percents": [95]}
        }
      }
    }
  }
}
```

Expected: `dg-stores-east` and `dg-stores-northeast` show p95 in the multi-second range; other device groups stay sub-second.

## Notes / sharp edges

- **semantic_text capacity**: bulk-indexing the POS terminal stream (870k docs, each with `message.semantic`) drives the most inference load. On serverless, this throttles based on the default ML node capacity. If it's too slow for a re-deploy, scope the message field to fewer docs (e.g. only ERROR/WARN level) or bulk-index without semantic and add the field later.
- **Time-shift for live demos**: data is timestamped relative to T0 = 2026-05-06 14:00 UTC. The replay/reset script in Phase 7 will shift all timestamps to "now" before re-uploading.
- **GCS bucket lifecycle**: set object lifecycle to delete after 7 days during demo iteration to keep costs down.
- **Field collisions**: `transaction.id` exists in both POS streams and APM streams. The agent must be aware these are different ID namespaces (the data model doc spells this out).
