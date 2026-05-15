"""Generate acme-pay payment-provider audit logs (federated GCS source).

These rows are NOT ingested into Elastic. They live in a GCS bucket and are
read directly by the agent via a connector. The dataset is small (~1.2K rows
over 24 hourly NDJSON.gz files covering the last 24h) — just enough to power
"the provider received and processed our requests fast; the latency is on
our side of the wire" as direct evidence.

File layout in GCS:
    {yyyy}/{mm}/{dd}/{hh}.ndjson.gz   (UTC, 24 hourly files for last 24h)

Row shape (intentionally lean):
    {
      "@timestamp":            ISO8601 UTC,
      "request_id":            UUID,
      "store_id_hint":         "STR-NNNN" or "LGS-NNNN",
      "received_at":           ISO8601 UTC,
      "processed_at":          ISO8601 UTC,
      "processing_latency_ms": int (acme-pay's cloud-side processing time),
      "response_code":         "approved" | "declined" | "error",
      "provider_region":       "us-east-1" | "us-central-1"
    }

The signature the dataset encodes:
- Volume drop on rolled DGs (east + northeast): handshakes time out *before*
  reaching acme-pay, so the provider sees fewer requests from those stores.
- Volume normal on un-rolled DGs.
- processing_latency_ms tight (~50-80ms p95) regardless of source store —
  proves the gateway's cloud-side is healthy.
"""
from __future__ import annotations

import gzip
import json
import random
import uuid
from datetime import timedelta
from pathlib import Path

from . import config


# Stores affected by the rollout (waves 1-2 — east, northeast)
# Approximation: real assets-stores has store ids; we synthesize plausible ones.
_ROLLED_STORE_IDS = (
    [f"STR-{4300 + i}" for i in range(12)]   # 12 east stores
    + [f"STR-{4400 + i}" for i in range(14)]  # 14 northeast stores
)

_UNROLLED_STORE_IDS = (
    [f"STR-{4500 + i}" for i in range(19)]   # central
    + [f"STR-{4600 + i}" for i in range(21)]  # west
    + [f"STR-{4700 + i}" for i in range(18)]  # southeast
    + [f"LGS-{0 + i}" for i in range(18)]     # canada (LGS = legacy/acquired prefix)
    + [f"STR-{4800 + i}" for i in range(18)]  # residual
)


def _gen_row(ts, store_id, rng):
    """One audit row. Latency is tight (~50-80ms p95) regardless of source."""
    received = ts
    # Cloud-side processing latency — tight Gaussian around 35ms, p95 ~75ms
    proc_latency = max(8, int(rng.gauss(38, 18)))
    processed = received + timedelta(milliseconds=proc_latency)

    # Response code: 96% approved, 3% declined (insufficient funds etc.),
    # 1% error (provider-side glitches). The incident's TLS-handshake-timeouts
    # never reach acme-pay, so we don't see them here — that's the point.
    r = rng.random()
    if r < 0.96:
        code = "approved"
    elif r < 0.99:
        code = "declined"
    else:
        code = "error"

    region = rng.choice(("us-east-1", "us-central-1"))

    return {
        "@timestamp": received.isoformat().replace("+00:00", "Z"),
        "request_id": str(uuid.UUID(int=rng.getrandbits(128))),
        "store_id_hint": store_id,
        "received_at": received.isoformat().replace("+00:00", "Z"),
        "processed_at": processed.isoformat().replace("+00:00", "Z"),
        "processing_latency_ms": proc_latency,
        "response_code": code,
        "provider_region": region,
    }


def _hour_volume(hour_offset_from_t0, hour_of_day, store_id):
    """Number of audit rows from `store_id` in the hour bucket starting at
    `hour_offset_from_t0` (negative = past). Encodes:
      - Diurnal pattern (low overnight, peak mid-afternoon)
      - Volume drop on rolled DGs starting after wave deployment time
    """
    # Diurnal: peak ~14-18 local UTC, trough ~04-08 UTC
    # Map hour_of_day in [0..23] to a multiplier in [0.2..1.0]
    diurnal = 0.5 + 0.5 * abs(((hour_of_day - 4) % 24 - 12) / 12.0)
    base = max(2, round(4.0 * diurnal))  # 2-4 requests per store per hour at baseline

    if store_id in _ROLLED_STORE_IDS:
        # Wave 1 (east, STR-43XX) deployed -72h; wave 2 (northeast, STR-44XX)
        # deployed -48h. After deployment, request volume reaching acme-pay drops
        # because handshakes time out client-side. Drop is partial — some requests
        # still get through after retry.
        is_east = store_id.startswith("STR-43")
        wave_age_h = 72 if is_east else 48
        if hour_offset_from_t0 > -wave_age_h:
            # Drop grows from 10% at deployment time to ~55% at peak load
            drop = min(0.55, 0.10 + (wave_age_h + hour_offset_from_t0) * 0.012)
            base = max(1, round(base * (1 - drop)))
    return base


def generate(out_path: Path, rng_seed: int = config.SEED) -> int:
    """Generate 24 hourly NDJSON.gz files spanning the last 24h.

    Returns total row count.
    """
    rng = random.Random(rng_seed)
    out_path.mkdir(parents=True, exist_ok=True)

    total_rows = 0
    all_stores = _ROLLED_STORE_IDS + _UNROLLED_STORE_IDS

    # Last 24 hours, hourly. hour_offset = -23..0 (oldest first)
    for hour_offset in range(-23, 1):
        bucket_start = config.T0 + timedelta(hours=hour_offset)
        # Round to hour
        bucket_start = bucket_start.replace(minute=0, second=0, microsecond=0)
        hour_of_day = bucket_start.hour

        rows_this_hour = []
        for store_id in all_stores:
            n = _hour_volume(hour_offset, hour_of_day, store_id)
            for _ in range(n):
                # Spread requests within the hour
                ts = bucket_start + timedelta(seconds=rng.randint(0, 3599))
                rows_this_hour.append(_gen_row(ts, store_id, rng))

        # Sort within the hour by timestamp
        rows_this_hour.sort(key=lambda r: r["@timestamp"])

        # Write file: {yyyy}/{mm}/{dd}/{hh}.ndjson.gz
        yyyy = f"{bucket_start.year:04d}"
        mm = f"{bucket_start.month:02d}"
        dd = f"{bucket_start.day:02d}"
        hh = f"{bucket_start.hour:02d}"
        file_path = out_path / yyyy / mm / dd / f"{hh}.ndjson.gz"
        file_path.parent.mkdir(parents=True, exist_ok=True)

        with gzip.open(file_path, "wt") as f:
            for row in rows_this_hour:
                f.write(json.dumps(row) + "\n")

        total_rows += len(rows_this_hour)

    return total_rows


if __name__ == "__main__":
    out = Path(config.DATA_DIR) / "gcs-staging" / "acme-pay-audits"
    n = generate(out)
    print(f"wrote {n} rows across 24 hourly files in {out}")
