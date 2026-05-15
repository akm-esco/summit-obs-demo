"""APM traces, spans, and errors for the e-commerce backend.

Schema follows Elastic APM conventions. Three services are modeled:
- checkout-service (Java/Spring): the front door for /api/checkout
- inventory-service (Java/Spring): handles BOPIS reservations and inventory checks
- cart-service (Node.js): cart CRUD

The signal: inventory-service span calls to payments.acme-pay.net:443 (the same
gateway POS terminals hit) climb in duration on transactions where the
fulfillment store is on an affected subnet. checkout-service inherits some
slowness via nested calls.

Realism quirks:
- transaction.id is APM-namespace, not POS — same field name, unrelated values.
- Durations in microseconds.
- Mixed Java (Spring) and Node.js stack-trace formats in errors.
- istio-proxy sidecar emits its own span docs (agent.name = "istio") that look
  duplicative.
- labels.deployment_env mixes prod/staging/canary in the same data stream;
  agent must filter.
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from ._util import load_factor, scale_factor, poisson, wave_activations, store_wave


PAYMENT_GATEWAY_RESOURCE = f"{config.PAYMENT_GATEWAY_HOST}:443"
DEPLOY_ENV_WEIGHTS = [("prod", 92), ("staging", 5), ("canary", 3)]


# Java exception variants for inventory/checkout
_JAVA_TIMEOUT_EXCEPTIONS = [
    {
        "type": "java.net.SocketTimeoutException",
        "messages": ["Read timed out", "connect timed out"],
        "frames": [
            "at sun.security.ssl.SSLSocketImpl.readHandshakeRecord(SSLSocketImpl.java:1377)",
            "at sun.security.ssl.SSLSocketImpl.startHandshake(SSLSocketImpl.java:445)",
            "at com.summit.commerce.inventory.PaymentTokenClient.fetch(PaymentTokenClient.java:71)",
            "at com.summit.commerce.inventory.ReservationService.reserve(ReservationService.java:142)",
            "at com.summit.commerce.inventory.web.ReservationController.reserve(ReservationController.java:48)",
            "at jdk.internal.reflect.GeneratedMethodAccessor183.invoke(Unknown Source)",
        ],
    },
    {
        "type": "javax.net.ssl.SSLHandshakeException",
        "messages": ["Remote host terminated the handshake", "Read timed out"],
        "frames": [
            "at sun.security.ssl.SSLSocketImpl.readHandshakeRecord(SSLSocketImpl.java:1377)",
            "at com.summit.commerce.inventory.PaymentTokenClient.fetch(PaymentTokenClient.java:71)",
            "at com.summit.commerce.inventory.ReservationService.reserve(ReservationService.java:142)",
        ],
    },
]

# Node.js error variants for cart-service (different format)
_NODE_ERRORS = [
    {
        "type": "Error",
        "messages": [
            "ETIMEDOUT 203.0.113.44:443",
            "socket hang up",
        ],
        "frames": [
            "at Socket._onTimeout (net.js:495:8)",
            "at listOnTimeout (internal/timers.js:557:17)",
            "at processTimers (internal/timers.js:500:7)",
        ],
    },
]


def _deploy_env(rng: random.Random) -> str:
    items, weights = zip(*DEPLOY_ENV_WEIGHTS)
    return rng.choices(items, weights=weights, k=1)[0]


def _trace_id(rng: random.Random) -> str:
    return f"{rng.randint(0, 2**128 - 1):032x}"


def _txn_id(rng: random.Random) -> str:
    return f"{rng.randint(0, 2**64 - 1):016x}"


def _span_id(rng: random.Random) -> str:
    return f"{rng.randint(0, 2**64 - 1):016x}"


def _emit_one(rng: random.Random, ts: datetime, stores: list[dict],
              affected_drift: dict[str, float], write_fn) -> None:
    """`affected_drift` maps store_id -> drift_factor (0..1). 0 means just activated, 1 means
    fully ramped (≥48h post-wave). Stores not in the dict are unaffected."""
    load = load_factor(ts)
    deploy_env = _deploy_env(rng)
    trace_id = _trace_id(rng)
    txn_id = _txn_id(rng)
    api_kind = rng.choices(
        ["bopis_reserve", "bopis_avail", "checkout", "cart_get", "cart_add"],
        weights=[12, 18, 14, 35, 21],
        k=1,
    )[0]

    if api_kind == "bopis_reserve":
        service = "inventory-service"
        agent_name = "java"
        txn_name = "POST /api/bopis/reserve"
        fulfillment = rng.choice(stores)["store"]
        drift = affected_drift.get(fulfillment["id"], 0.0)
        slow = drift > 0 and rng.random() < load * drift * 0.42
        if slow:
            payment_span_us = int(rng.uniform(2_000_000, 9_500_000))
            db_span_us = int(rng.gauss(8_000, 2_500))
            txn_dur_us = payment_span_us + db_span_us + rng.randint(2000, 12000)
            failed = txn_dur_us >= 5_000_000 and rng.random() < 0.30
        else:
            # Baseline payment span drifts up meaningfully on affected fulfillment stores
            # so the dependency-latency aggregate p95 lands well above baseline.
            baseline_us = max(20_000, int(rng.gauss(120_000, 35_000)))
            payment_span_us = baseline_us + int(drift * 350_000 * load)
            db_span_us = int(rng.gauss(8_000, 2_500))
            txn_dur_us = payment_span_us + db_span_us + rng.randint(2000, 8000)
            failed = False
        result = "HTTP 5xx" if failed else "HTTP 2xx"
        labels = {"deployment_env": deploy_env, "fulfillment_store_id": fulfillment["id"]}
        write_fn(_make_txn(ts, service, agent_name, txn_name, txn_id, trace_id, txn_dur_us, result, failed, labels))
        write_fn(_make_span(ts + timedelta(microseconds=200), service, agent_name, "POST payments.acme-pay.net",
                            "external", "http", PAYMENT_GATEWAY_RESOURCE, txn_id, trace_id, payment_span_us, labels))
        write_fn(_make_span(ts + timedelta(microseconds=300), service, agent_name, "SELECT inventory.items",
                            "db", "postgresql", "postgres:5432", txn_id, trace_id, db_span_us, labels))
        # Sidecar mirror span (istio-proxy)
        if rng.random() < 0.85:
            write_fn(_make_span(ts + timedelta(microseconds=100), service, "istio", "egress: payments.acme-pay.net",
                                "external", "http", PAYMENT_GATEWAY_RESOURCE, txn_id, trace_id,
                                payment_span_us + rng.randint(50, 200), labels))
        if failed:
            write_fn(_make_error_java(rng, ts, service, txn_id, trace_id, labels))
        return

    if api_kind == "bopis_avail":
        service = "inventory-service"
        agent_name = "java"
        txn_name = "GET /api/bopis/availability"
        db_span_us = int(rng.gauss(15_000, 4_000))
        cache_span_us = int(rng.gauss(2_000, 600))
        txn_dur_us = db_span_us + cache_span_us + rng.randint(1000, 4000)
        labels = {"deployment_env": deploy_env}
        write_fn(_make_txn(ts, service, agent_name, txn_name, txn_id, trace_id, txn_dur_us, "HTTP 2xx", False, labels))
        write_fn(_make_span(ts + timedelta(microseconds=100), service, agent_name, "SELECT inventory.availability",
                            "db", "postgresql", "postgres:5432", txn_id, trace_id, db_span_us, labels))
        write_fn(_make_span(ts + timedelta(microseconds=200), service, agent_name, "GET cache",
                            "cache", "redis", "redis:6379", txn_id, trace_id, cache_span_us, labels))
        return

    if api_kind == "checkout":
        service = "checkout-service"
        agent_name = "java"
        txn_name = "POST /api/checkout"
        # Sometimes checkout calls inventory-service which then hits the slow path
        uses_bopis = rng.random() < 0.35
        if uses_bopis:
            fulfillment = rng.choice(stores)["store"]
            drift = affected_drift.get(fulfillment["id"], 0.0)
        else:
            drift = 0.0
        slow = drift > 0 and rng.random() < load * drift * 0.38
        inv_span_us = (
            int(rng.uniform(2_500_000, 11_000_000))
            if slow
            else int(rng.gauss(180_000 + drift * 280_000 * load, 60_000 + 80_000 * drift))
        )
        cart_span_us = int(rng.gauss(15_000, 4_000))
        txn_dur_us = inv_span_us + cart_span_us + rng.randint(2000, 9000)
        failed = slow and txn_dur_us >= 5_500_000 and rng.random() < 0.25
        labels = {"deployment_env": deploy_env}
        write_fn(_make_txn(ts, service, agent_name, txn_name, txn_id, trace_id, txn_dur_us,
                          "HTTP 5xx" if failed else "HTTP 2xx", failed, labels))
        write_fn(_make_span(ts + timedelta(microseconds=100), service, agent_name, "POST inventory-service",
                            "external", "http", "inventory-service:8080", txn_id, trace_id, inv_span_us, labels))
        write_fn(_make_span(ts + timedelta(microseconds=200), service, agent_name, "GET cart-service",
                            "external", "http", "cart-service:8080", txn_id, trace_id, cart_span_us, labels))
        if failed:
            write_fn(_make_error_java(rng, ts, service, txn_id, trace_id, labels))
        return

    if api_kind == "cart_get":
        service = "cart-service"
        agent_name = "nodejs"
        txn_name = "GET /api/cart/get"
        db_span_us = int(rng.gauss(6_000, 2_000))
        txn_dur_us = db_span_us + rng.randint(1000, 4000)
        labels = {"deployment_env": deploy_env}
        write_fn(_make_txn(ts, service, agent_name, txn_name, txn_id, trace_id, txn_dur_us, "HTTP 2xx", False, labels))
        write_fn(_make_span(ts + timedelta(microseconds=100), service, agent_name, "redis: HGET cart",
                            "cache", "redis", "redis:6379", txn_id, trace_id, db_span_us, labels))
        return

    if api_kind == "cart_add":
        service = "cart-service"
        agent_name = "nodejs"
        txn_name = "POST /api/cart/add"
        # Occasional 500 from cart on its own (unrelated noise)
        failed = rng.random() < 0.005
        db_span_us = int(rng.gauss(11_000, 3_000))
        txn_dur_us = db_span_us + rng.randint(2000, 5000)
        labels = {"deployment_env": deploy_env}
        write_fn(_make_txn(ts, service, agent_name, txn_name, txn_id, trace_id, txn_dur_us,
                          "HTTP 5xx" if failed else "HTTP 2xx", failed, labels))
        write_fn(_make_span(ts + timedelta(microseconds=100), service, agent_name, "redis: HSET cart",
                            "cache", "redis", "redis:6379", txn_id, trace_id, db_span_us, labels))
        if failed:
            write_fn(_make_error_node(rng, ts, service, txn_id, trace_id, labels))
        return


def _make_txn(ts: datetime, service: str, agent: str, name: str, txn_id: str,
              trace_id: str, duration_us: int, result: str, failed: bool,
              labels: dict) -> dict:
    return {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data_stream": {"type": "traces", "dataset": "apm", "namespace": "default"},
        "processor": {"event": "transaction"},
        "service": {"name": service, "environment": labels.get("deployment_env")},
        "agent": {"name": agent},
        "transaction": {
            "id": txn_id,
            "name": name,
            "type": "request",
            "duration": {"us": duration_us},
            "result": result,
            "sampled": True,
        },
        "trace": {"id": trace_id},
        "event": {"outcome": "failure" if failed else "success"},
        "labels": labels,
    }


def _make_span(ts: datetime, service: str, agent: str, name: str, span_type: str,
               span_subtype: str, resource: str, txn_id: str, trace_id: str,
               duration_us: int, labels: dict) -> dict:
    return {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data_stream": {"type": "traces", "dataset": "apm", "namespace": "default"},
        "processor": {"event": "span"},
        "service": {"name": service, "environment": labels.get("deployment_env")},
        "agent": {"name": agent},
        "span": {
            "id": _span_id(random.Random(hash((trace_id, name)) & 0xFFFFFFFF)),
            "name": name,
            "type": span_type,
            "subtype": span_subtype,
            "duration": {"us": duration_us},
            "destination": {"service": {"resource": resource}},
        },
        "transaction": {"id": txn_id},
        "trace": {"id": trace_id},
        "labels": labels,
    }


def _make_error_java(rng: random.Random, ts: datetime, service: str, txn_id: str,
                     trace_id: str, labels: dict) -> dict:
    variant = rng.choice(_JAVA_TIMEOUT_EXCEPTIONS)
    msg = rng.choice(variant["messages"])
    stack_text = f"{variant['type']}: {msg}\n" + "\n".join(f"    {f}" for f in variant["frames"])
    return {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data_stream": {"type": "logs", "dataset": "apm.error", "namespace": "default"},
        "processor": {"event": "error"},
        "service": {"name": service, "environment": labels.get("deployment_env")},
        "agent": {"name": "java"},
        "error": {
            "id": _span_id(rng),
            "exception": [{
                "type": variant["type"],
                "message": msg,
                "stacktrace": [{"function": f, "library_frame": False} for f in variant["frames"][:6]],
            }],
            "stack_trace": stack_text,
        },
        "transaction": {"id": txn_id},
        "trace": {"id": trace_id},
        "labels": labels,
    }


def _make_error_node(rng: random.Random, ts: datetime, service: str, txn_id: str,
                     trace_id: str, labels: dict) -> dict:
    variant = rng.choice(_NODE_ERRORS)
    msg = rng.choice(variant["messages"])
    stack_text = f"{variant['type']}: {msg}\n" + "\n".join(f"    {f}" for f in variant["frames"])
    return {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data_stream": {"type": "logs", "dataset": "apm.error", "namespace": "default"},
        "processor": {"event": "error"},
        "service": {"name": service, "environment": labels.get("deployment_env")},
        "agent": {"name": "nodejs"},
        "error": {
            "id": _span_id(rng),
            "exception": [{
                "type": variant["type"],
                "message": msg,
                "stacktrace": [{"function": f, "library_frame": False} for f in variant["frames"]],
            }],
            "stack_trace": stack_text,
        },
        "transaction": {"id": txn_id},
        "trace": {"id": trace_id},
        "labels": labels,
    }


def generate(stores: list[dict], out_path: Path, seed: int = config.SEED) -> int:
    rng = random.Random(seed ^ 0xAA9A)
    waves = wave_activations()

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

        affected_drift: dict[str, float] = {}
        for s in stores:
            if s["store"]["subnet"] is None:
                continue
            wave_active = waves.get(store_wave(s["store"]))
            if wave_active is not None and minute_start >= wave_active:
                hrs = (minute_start - wave_active).total_seconds() / 3600
                affected_drift[s["store"]["id"]] = min(1.0, hrs / 48.0)

        # Aggregate APM transaction rate. Peak ~120/min, off ~10/min.
        per_min_lambda = (10 + 110 * load) * scl
        n_txns = poisson(rng, per_min_lambda)
        for _ in range(n_txns):
            ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
            _emit_one(rng, ts, stores, affected_drift, write_doc)

    f.close()
    return count[0]


if __name__ == "__main__":
    from . import cmdb
    stores = list(cmdb.generate(Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"))
    out = Path(config.DATA_DIR) / "apm" / "events.ndjson"
    n = generate(stores, out)
    print(f"wrote {n} APM events to {out}")
