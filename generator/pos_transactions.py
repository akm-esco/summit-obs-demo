"""POS business-event stream — the structured aggregator that mirrors what the
POS backend system commits per transaction. Lower volume than terminal logs
but easier to aggregate.

Schema realism:
- ~30% of docs are 'legacy schema': have top-level `terminal_id` and `duration_ms`,
  no `pos.terminal_id` or `event.duration` (ns).
- Newer docs are dual-written: both legacy and ECS-correct fields are present.
- `pos.amount` is always a string ("42.18"). `pos.amount_cents` is an int and
  only present on newer docs (~70%).
- Occasional docs leak unmapped vendor error codes (`E_GW_0x42`).
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from ._util import load_factor, scale_factor, poisson, wave_activations, store_wave


# Hashed cashier IDs (8 hex chars). Pre-allocate a fleet-wide pool so they recur
# realistically per store.
def _build_cashier_pool(rng: random.Random, n: int = 600) -> list[str]:
    return [f"{rng.randint(0x10000000, 0xFFFFFFFF):08x}" for _ in range(n)]


_PAYMENT_METHODS = ["credit", "debit", "giftcard", "cash"]
_PAYMENT_METHOD_WEIGHTS = [55, 30, 5, 10]

# Background error classes that exist in normal operation across the fleet.
_BASELINE_ERRORS = [
    "GATEWAY_DECLINED",
    "READER_FAILURE",
    "NETWORK_UNREACHABLE",
    "GATEWAY_TIMEOUT",  # part of normal noise too
]
_UNMAPPED_ERRORS = [
    "E_GW_0x42",
    "E_GW_0x7c",
    "POS_INTERNAL_3001",
]
# Hard-mode: when the upstream TLS path slows down, the resulting timeouts
# don't get tagged GATEWAY_TIMEOUT cleanly — different vendor SDKs surface
# the underlying socket/TLS failure with their own labels. Spread across these:
_TLS_PATH_FAILURE_CODES = [
    ("GATEWAY_TIMEOUT",   0.18),  # the obvious one — only ~18% of TLS-path failures
    ("RETRY_EXHAUSTED",   0.26),
    ("UNKNOWN_ERROR",     0.22),
    ("CONNECTION_RESET",  0.18),
    ("INVALID_RESPONSE",  0.10),
    ("E_GW_0x42",         0.06),  # vendor unmapped code occasionally
]


def _sample_tls_failure_code(rng: random.Random) -> str:
    r = rng.random()
    cum = 0.0
    for code, w in _TLS_PATH_FAILURE_CODES:
        cum += w
        if r < cum:
            return code
    return _TLS_PATH_FAILURE_CODES[-1][0]


def _emit_transaction(rng: random.Random, store: dict, terminal_id: str,
                      cashier_id: str, ts: datetime, affected: bool,
                      hours_since_wave: float, write_fn) -> None:
    load = load_factor(ts)

    # Hard-mode outcome model:
    #   - Affected stores see GRADUAL drift in payment latency (not a clean step).
    #   - Failures are RARE TAIL events, not 5% of the fleet — agent must aggregate
    #     across all error codes to notice elevation, since no single code dominates.
    #   - When a failure does occur, the reported error.code is randomly drawn from
    #     a pool that resembles infrastructure noise (RETRY_EXHAUSTED / UNKNOWN_ERROR / ...).
    drift_factor = min(1.0, hours_since_wave / 36.0) if affected else 0.0  # ramp over 36h, not 48h
    # Failure probability climbs with drift and load
    fail_prob = 0.012 + drift_factor * load * 0.06  # baseline 1.2% → up to ~7.2% at peak
    is_tls_failure = False

    if affected and rng.random() < drift_factor * load * 0.65:
        # Tail event: payment hangs and eventually errors
        slow_ms = max(200, int(rng.lognormvariate(7.6 + 0.5 * load * drift_factor, 0.55)))
        if slow_ms >= 3500 and rng.random() < 0.55:
            outcome = "failure"
            error_code = _sample_tls_failure_code(rng)
            duration_ms = slow_ms
            is_tls_failure = True
        else:
            outcome = "success"
            error_code = None
            duration_ms = slow_ms
    elif rng.random() < fail_prob:
        outcome = "failure"
        if affected and rng.random() < drift_factor * 0.7:
            # Mid-drift "infra noise" failure that's actually TLS-path-related
            error_code = _sample_tls_failure_code(rng)
            duration_ms = rng.randint(800, 4500)
            is_tls_failure = True
        else:
            # True baseline failure (unrelated)
            if rng.random() < 0.06:
                error_code = rng.choice(_UNMAPPED_ERRORS)
            else:
                error_code = rng.choice(_BASELINE_ERRORS)
            duration_ms = rng.randint(200, 2000)
    else:
        outcome = "success"
        error_code = None
        # Baseline auth duration drifts UP meaningfully on affected stores so the
        # success-path p95 lands well above the unaffected baseline. This is what
        # makes the latency-degradation KI fire without needing a labeled error.
        baseline_drift_ms = int(drift_factor * 350 * load) if affected else 0
        duration_ms = max(80, int(rng.gauss(900 + baseline_drift_ms, 200 + 150 * drift_factor)))

    amount = round(rng.uniform(8.0, 480.0), 2)
    amount_str = f"{amount:.2f}"
    amount_cents = int(round(amount * 100))

    payment_method = rng.choices(_PAYMENT_METHODS, weights=_PAYMENT_METHOD_WEIGHTS, k=1)[0]
    txn_type = rng.choices(["sale", "refund", "void"], weights=[92, 6, 2], k=1)[0]
    txn_id = f"BIZ-{rng.randint(0x100000000000, 0xFFFFFFFFFFFF):012x}"

    # ~30% of docs are legacy schema (no pos.* prefixed fields, no amount_cents, ms duration)
    legacy = rng.random() < 0.30

    doc: dict = {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "event": {
            "dataset": "pos.transactions",
            "kind": "event",
            "outcome": outcome,
        },
        "service": {"name": "pos-backend"},
        "transaction": {
            "id": txn_id,
            "type": txn_type,
        },
    }

    if legacy:
        # Legacy: top-level terminal_id, duration_ms, no amount_cents
        doc["terminal_id"] = terminal_id
        doc["duration_ms"] = duration_ms
        doc["pos"] = {
            "cashier_id": cashier_id,
            "amount": amount_str,
            "currency": "USD" if store["region"].startswith("us") else "CAD",
            "payment_method": payment_method,
            "gateway_host": config.PAYMENT_GATEWAY_HOST,
        }
    else:
        # Newer schema: pos.terminal_id, event.duration in ns, amount + amount_cents.
        # Some docs are dual-written (~40% of newer keep the legacy fields too)
        dual_write = rng.random() < 0.40
        doc["event"]["duration"] = duration_ms * 1_000_000  # ns
        doc["pos"] = {
            "terminal_id": terminal_id,
            "cashier_id": cashier_id,
            "amount": amount_str,
            "amount_cents": amount_cents,
            "currency": "USD" if store["region"].startswith("us") else "CAD",
            "payment_method": payment_method,
            "gateway_host": config.PAYMENT_GATEWAY_HOST,
        }
        if dual_write:
            doc["terminal_id"] = terminal_id
            doc["duration_ms"] = duration_ms

    if outcome == "failure":
        doc["error"] = {"code": error_code}
        # Add a human message for known codes; unmapped/diversified codes often
        # carry no message (vendor SDKs surface them as raw codes).
        human_msgs = {
            "GATEWAY_TIMEOUT":   "Payment gateway authorization timed out",
            "GATEWAY_DECLINED":  "Gateway declined the transaction",
            "READER_FAILURE":    "Card reader malfunction",
            "NETWORK_UNREACHABLE": "Network unreachable from store subnet",
            "RETRY_EXHAUSTED":   "All retries exhausted",
            "CONNECTION_RESET":  "Connection reset by peer",
            "INVALID_RESPONSE":  "Invalid response from upstream",
            "UNKNOWN_ERROR":     "Internal error",
        }
        if error_code in human_msgs:
            doc["error"]["message"] = human_msgs[error_code]

    write_fn(doc)


def generate(stores: list[dict], out_path: Path, seed: int = config.SEED) -> int:
    rng = random.Random(seed ^ 0xB12E)
    cashiers = _build_cashier_pool(rng)
    waves = wave_activations()

    # Each store has 5-15 cashiers drawn from the pool (stable per store)
    store_cashiers: dict[str, list[str]] = {}
    for s in stores:
        store_id = s["store"]["id"]
        sub = random.Random(hash((store_id, "cashiers")) & 0xFFFFFFFF)
        n = sub.randint(5, 15)
        store_cashiers[store_id] = sub.sample(cashiers, n)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    f = out_path.open("w")
    count = [0]

    def write_doc(doc: dict) -> None:
        f.write(json.dumps(doc) + "\n")
        count[0] += 1

    minutes = config.WINDOW_HOURS * 60
    for m in range(minutes):
        minute_start = config.WINDOW_START + timedelta(minutes=m)
        load = load_factor(minute_start)
        scl = scale_factor(minute_start)

        for s in stores:
            store = s["store"]
            if store["subnet"] is None:
                continue
            wave = store_wave(store)
            wave_active = waves.get(wave)
            affected = wave_active is not None and minute_start >= wave_active
            hours_since_wave = (
                (minute_start - wave_active).total_seconds() / 3600
                if (affected and wave_active is not None)
                else 0.0
            )

            # Per-store transaction rate. Each business event corresponds to a finalized sale
            # at any terminal in the store. Peak ~1.5/min/store, off-peak ~0.1.
            per_store_lambda = (0.10 + 1.40 * load) * scl
            n_txns = poisson(rng, per_store_lambda)
            for _ in range(n_txns):
                ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
                terminal_id = rng.choice(store["terminal_ids"])
                cashier_id = rng.choice(store_cashiers[store["id"]])
                _emit_transaction(rng, store, terminal_id, cashier_id, ts, affected,
                                  hours_since_wave, write_doc)

    f.close()
    return count[0]


if __name__ == "__main__":
    from . import cmdb
    stores = list(cmdb.generate(Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"))
    out = Path(config.DATA_DIR) / "pos-transactions" / "events.ndjson"
    n = generate(stores, out)
    print(f"wrote {n} POS business events to {out}")
