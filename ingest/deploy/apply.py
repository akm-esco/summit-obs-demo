"""Apply all index templates, ingest pipelines, and regular indices to Elasticsearch.

Reads JSON files from sibling directories and PUTs each one to the right endpoint.
Idempotent — re-running replaces existing definitions.

Auth via env vars:
    ES_URL=https://...es.io
    ES_API_KEY=<base64 api key>            # preferred
    # or
    ES_USER=elastic / ES_PASSWORD=...

Usage:
    python -m ingest.deploy.apply
    python -m ingest.deploy.apply --skip-pipelines       # only templates + indices
    python -m ingest.deploy.apply --only firewall        # only firewall-related artifacts
"""
import argparse
import json
import os
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    sys.stderr.write("missing 'requests'. install: pip install requests\n")
    sys.exit(2)


HERE = Path(__file__).resolve().parent
INGEST_ROOT = HERE.parent


def _auth_headers() -> dict:
    if os.getenv("ES_API_KEY"):
        return {"Authorization": f"ApiKey {os.environ['ES_API_KEY']}"}
    return {}


def _basic_auth():
    user, pw = os.getenv("ES_USER"), os.getenv("ES_PASSWORD")
    if user and pw:
        return (user, pw)
    return None


def _client():
    es_url = os.getenv("ES_URL")
    if not es_url:
        sys.stderr.write("ES_URL is required\n")
        sys.exit(2)
    if not _auth_headers() and not _basic_auth():
        sys.stderr.write("set ES_API_KEY or (ES_USER + ES_PASSWORD)\n")
        sys.exit(2)
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    s.headers.update(_auth_headers())
    if _basic_auth():
        s.auth = _basic_auth()
    return s, es_url.rstrip("/")


def _put(session, url: str, body: dict, label: str) -> None:
    resp = session.put(url, json=body)
    if not resp.ok:
        sys.stderr.write(f"FAIL {label}: HTTP {resp.status_code} {resp.text}\n")
        raise SystemExit(1)
    print(f"  ok  {label}")


def _index_exists(session, base: str, name: str) -> bool:
    return session.head(f"{base}/{name}").status_code == 200


def apply_pipelines(session, base: str, only: set[str] | None) -> None:
    print("ingest pipelines:")
    for path in sorted((INGEST_ROOT / "ingest-pipelines").glob("*.json")):
        name = path.stem
        if only and not any(o in name for o in only):
            continue
        body = json.loads(path.read_text())
        _put(session, f"{base}/_ingest/pipeline/{name}", body, name)


def apply_index_templates(session, base: str, only: set[str] | None) -> None:
    print("index templates (data streams):")
    for path in sorted((INGEST_ROOT / "index-templates").glob("*.json")):
        name = path.stem
        if only and not any(o in name for o in only):
            continue
        body = json.loads(path.read_text())
        _put(session, f"{base}/_index_template/{name}", body, name)


def apply_regular_indices(session, base: str, only: set[str] | None) -> None:
    print("regular indices:")
    for path in sorted((INGEST_ROOT / "regular-indices").glob("*.json")):
        name = path.stem
        if only and not any(o in name for o in only):
            continue
        body = json.loads(path.read_text())
        if _index_exists(session, base, name):
            # Update mappings only (settings can't be changed live for most fields).
            mappings = body.get("mappings")
            if mappings:
                resp = session.put(f"{base}/{name}/_mapping", json=mappings)
                if not resp.ok:
                    sys.stderr.write(f"FAIL {name} (update mapping): {resp.status_code} {resp.text}\n")
                    raise SystemExit(1)
                print(f"  ok  {name} (mapping updated)")
            else:
                print(f"  skip {name} (already exists, no mappings to update)")
        else:
            _put(session, f"{base}/{name}", body, name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-pipelines", action="store_true")
    parser.add_argument("--skip-templates", action="store_true")
    parser.add_argument("--skip-indices",   action="store_true")
    parser.add_argument("--only", nargs="*", help="filter to artifacts whose name contains any of these substrings")
    args = parser.parse_args()

    only = set(args.only) if args.only else None

    session, base = _client()
    if not args.skip_pipelines:
        apply_pipelines(session, base, only)
    if not args.skip_templates:
        apply_index_templates(session, base, only)
    if not args.skip_indices:
        apply_regular_indices(session, base, only)
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
