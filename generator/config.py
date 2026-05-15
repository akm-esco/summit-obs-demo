"""Shared constants for all generators.

T0 is the demo "now". All generated timestamps are relative to it. The replay
script in Phase 7 shifts everything to wall-clock now at demo time.
"""
from datetime import datetime, timedelta, timezone

# T0 is the demo's "now". For "freshly generated" demo data we anchor T0 to the
# current wall-clock UTC, so the most recent docs sit at real-now. This matters
# for KI feature extraction (which uses a hardcoded "last 24h" window) and for
# the agent's "look back about 4 days" prompts.
#
# Override with env var SUMMIT_T0 (ISO 8601) to pin T0 for reproducible runs.
import os as _os
_t0_override = _os.environ.get("SUMMIT_T0")
if _t0_override:
    T0 = datetime.fromisoformat(_t0_override.replace("Z", "+00:00"))
else:
    # Round to the previous whole minute so timestamps are tidy.
    _now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    T0 = _now
WINDOW_HOURS = 96
WINDOW_START = T0 - timedelta(hours=WINDOW_HOURS)
COUNTERFACTUAL_HOURS = 120

SCALE = 0.5  # halved from 1.0 for faster ingest cycles; signal shape preserved
SEED = 20260506

TOTAL_STORES = 120
EDGE_FIREWALLS = 7

PAYMENT_GATEWAY_HOST = "payments.acme-pay.net"
TARGET_RULE = "allow-payments-egress"
TARGET_PROFILE = "sp-tls-strict"

# Wave plan. Counts must sum to TOTAL_STORES.
# hours_offset: negative = past (status=completed by T0), positive = future (scheduled).
# Cumulative percentages match the narrative.
WAVES = [
    {"wave": 1, "device_group": "dg-stores-east",      "firewall": "fw-edge-01", "count": 12, "hours_offset": -72,  "region": "us-east",    "cumulative_pct": 10},
    {"wave": 2, "device_group": "dg-stores-northeast", "firewall": "fw-edge-02", "count": 14, "hours_offset": -48,  "region": "us-east",    "cumulative_pct": 22},
    {"wave": 3, "device_group": "dg-stores-central",   "firewall": "fw-edge-03", "count": 19, "hours_offset":  24,  "region": "us-central", "cumulative_pct": 38},
    {"wave": 4, "device_group": "dg-stores-west",      "firewall": "fw-edge-04", "count": 21, "hours_offset":  48,  "region": "us-west",    "cumulative_pct": 55},
    {"wave": 5, "device_group": "dg-stores-southeast", "firewall": "fw-edge-05", "count": 18, "hours_offset":  72,  "region": "us-south",   "cumulative_pct": 70},
    {"wave": 6, "device_group": "dg-stores-canada",    "firewall": "fw-edge-06", "count": 18, "hours_offset":  96,  "region": "ca-east",    "cumulative_pct": 85},
    {"wave": 7, "device_group": "dg-stores-residual",  "firewall": "fw-edge-07", "count": 18, "hours_offset": 120,  "region": "mixed",      "cumulative_pct": 100},
]

REGIONS = ["us-east", "us-west", "us-central", "us-south", "ca-east", "ca-west"]

REGION_TIMEZONE = {
    "us-east":    "America/New_York",
    "us-west":    "America/Los_Angeles",
    "us-central": "America/Chicago",
    "us-south":   "America/Chicago",
    "ca-east":    "America/Toronto",
    "ca-west":    "America/Vancouver",
}

DATA_DIR = "data"
