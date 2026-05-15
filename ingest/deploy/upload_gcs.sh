#!/usr/bin/env bash
# Upload firewall syslog files to GCS via gcloud CLI.
#
# Prereqs: `gcloud auth list` shows an authenticated account and the active
# project has GCS access. Bucket is created if missing.
#
# Usage:
#   ./ingest/deploy/upload_gcs.sh            # uses default bucket name
#   BUCKET=my-bucket ./ingest/deploy/upload_gcs.sh
#   ./ingest/deploy/upload_gcs.sh --dry-run

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SOURCE="$REPO_ROOT/data/gcs-staging/firewall/"
BUCKET="${BUCKET:-summit-obs-demo-firewall}"
LOCATION="${LOCATION:-us-central1}"
DRY=""
[[ "${1-}" == "--dry-run" ]] && DRY="--dry-run"

if [[ ! -d "$SOURCE" ]]; then
  echo "missing $SOURCE — run the firewall generator first" >&2
  exit 1
fi

# Create bucket if it doesn't exist (idempotent, ignore "already exists" failure)
if ! gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1; then
  echo "creating gs://$BUCKET in $LOCATION"
  gcloud storage buckets create "gs://$BUCKET" \
    --location="$LOCATION" \
    --uniform-bucket-level-access
fi

echo "rsync $SOURCE -> gs://$BUCKET/firewall/"
gcloud storage rsync "$SOURCE" "gs://$BUCKET/firewall/" --recursive $DRY
