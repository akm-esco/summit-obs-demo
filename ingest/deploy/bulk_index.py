"""Bulk-index local NDJSON files into the right data streams / regular indices.

Skips the firewall stream — that goes to GCS via upload_gcs.py and ingests
through the GCS integration.

Auth via env (same as apply.py):
    ES_URL=https://...
    ES_API_KEY=...   # or ES_USER/ES_PASSWORD

Usage:
    python -m ingest.deploy.bulk_index
    python -m ingest.deploy.bulk_index --only pos-terminal apm
    python -m ingest.deploy.bulk_index --batch-size 2000
"""
import argparse
import gzip
import io
import json
import os
import sys
import time
from pathlib import Path

try:
    import requests
except ImportError:
    sys.stderr.write("missing 'requests'. install: pip install requests\n")
    sys.exit(2)


HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
DATA = REPO_ROOT / "data"


# Mapping: phase name -> (input file, target index/data-stream, op_type)
TARGETS = {
    "cmdb":             (DATA / "cmdb" / "stores.ndjson",                "assets-stores",                  "index"),
    "change-events":    (DATA / "change-events" / "changes.ndjson",      "change-events",                  "index"),
    "runbooks":         (DATA / "runbooks" / "runbooks.ndjson",          "kb-runbooks",                    "index"),
    "pos-terminal":     (DATA / "pos-terminal" / "events.ndjson",        "logs-pos.terminal-default",      "create"),
    "pos-transactions": (DATA / "pos-transactions" / "events.ndjson",    "logs-pos.transactions-default",  "create"),
    "webapp-access":    (DATA / "webapp-access" / "events.ndjson",       "logs-webapp.access-default",     "create"),
    "apm":              (DATA / "apm" / "events.ndjson",                 "_apm_split",                     "create"),
    # firewall is gzipped syslog text. Each line is wrapped as {"message": ...}
    # and the data stream's default pipeline (logs-network.firewall@parse) parses
    # on ingest. In production the same files are read from GCS by the Elastic
    # Agent integration; this is equivalent ingestion of the same source data.
    "firewall":         (DATA / "gcs-staging" / "firewall",              "logs-network.firewall-default",  "_firewall_syslog"),
}


def _client():
    es_url = os.getenv("ES_URL")
    if not es_url:
        sys.stderr.write("ES_URL is required\n"); sys.exit(2)
    api_key = os.getenv("ES_API_KEY")
    user, pw = os.getenv("ES_USER"), os.getenv("ES_PASSWORD")
    if not api_key and not (user and pw):
        sys.stderr.write("set ES_API_KEY or (ES_USER + ES_PASSWORD)\n"); sys.exit(2)
    s = requests.Session()
    s.headers.update({"Content-Type": "application/x-ndjson"})
    if api_key:
        s.headers.update({"Authorization": f"ApiKey {api_key}"})
    if user and pw:
        s.auth = (user, pw)
    return s, es_url.rstrip("/")


def _bulk_chunks(lines_iter, batch_size: int):
    buf = []
    for line in lines_iter:
        buf.append(line)
        if len(buf) >= batch_size:
            yield buf
            buf = []
    if buf:
        yield buf


def _index_target_for_apm(doc: dict) -> str:
    """APM stream is split: errors → logs-apm.summit.error-default; rest → traces-apm.summit-default."""
    if doc.get("processor", {}).get("event") == "error":
        return "logs-apm.summit.error-default"
    return "traces-apm.summit-default"


def _send_batch(session, base, target: str, op_type: str, docs: list[dict]) -> tuple[int, int]:
    body_parts = []
    for doc in docs:
        if target == "_apm_split":
            tgt = _index_target_for_apm(doc)
        else:
            tgt = target
        action = {op_type: {"_index": tgt}}
        body_parts.append(json.dumps(action))
        body_parts.append(json.dumps(doc))
    body = "\n".join(body_parts) + "\n"
    resp = session.post(f"{base}/_bulk", data=body)
    if not resp.ok:
        sys.stderr.write(f"_bulk failed: {resp.status_code} {resp.text[:600]}\n")
        raise SystemExit(1)
    j = resp.json()
    n_ok = 0
    n_err = 0
    if j.get("errors"):
        for it in j.get("items", []):
            for op in it.values():
                if op.get("status", 500) >= 300:
                    n_err += 1
                    if n_err <= 3:
                        sys.stderr.write(f"  doc error: {json.dumps(op.get('error'))[:400]}\n")
                else:
                    n_ok += 1
    else:
        n_ok = len(docs)
    return n_ok, n_err


def index_one(session, base, phase: str, batch_size: int) -> None:
    if phase not in TARGETS:
        sys.stderr.write(f"unknown phase: {phase}\n"); raise SystemExit(2)
    src, target, op_type = TARGETS[phase]
    if not src.exists():
        sys.stderr.write(f"missing {src}; run the generator first\n"); raise SystemExit(1)

    print(f"[{phase}] -> {target} (op={op_type})")
    started = time.time()
    total_ok = total_err = 0

    def lines_ndjson():
        opener = gzip.open if src.suffix == ".gz" else open
        with opener(src, "rt") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def lines_firewall_syslog():
        # Walk every .log.gz under the GCS staging tree, wrap raw line as message.
        for fp in sorted(src.rglob("*.log.gz")):
            with gzip.open(fp, "rt") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        yield {"message": line}

    if op_type == "_firewall_syslog":
        # Convert "create" semantics; the data stream's default pipeline parses on ingest.
        line_source = lines_firewall_syslog()
        effective_op = "create"
    else:
        line_source = lines_ndjson()
        effective_op = op_type

    for batch in _bulk_chunks(line_source, batch_size):
        ok, err = _send_batch(session, base, target, effective_op, batch)
        total_ok += ok
        total_err += err
        if (total_ok + total_err) % (batch_size * 20) == 0:
            print(f"  ... {total_ok:,} ok, {total_err} err so far")

    elapsed = time.time() - started
    print(f"  done: {total_ok:,} indexed, {total_err} errors, {elapsed:.1f}s "
          f"({total_ok/elapsed:.0f} docs/s)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", choices=list(TARGETS.keys()),
                        help="bulk-index only these phases")
    parser.add_argument("--batch-size", type=int, default=1500)
    args = parser.parse_args()

    session, base = _client()
    phases = args.only if args.only else list(TARGETS.keys())
    for ph in phases:
        index_one(session, base, ph, args.batch_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
