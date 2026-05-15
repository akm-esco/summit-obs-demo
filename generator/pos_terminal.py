"""POS terminal logs — text + Java stack traces, three terminal generations.

Output: NDJSON, ready for direct _bulk indexing. Each doc represents what an
ingest pipeline would produce for one log line: the raw text in `message`, plus
parsed/structured fields where the line matches a known pattern.

Three terminal generations coexist in the fleet (hardware refresh history). They
emit different field shapes and different outcome enums for the same event.
This is intentional schema realism — the agent must inspect mappings and sample
docs to write working queries across the whole fleet.

Time-correlated to the firewall stream: a terminal at an affected store
attempts a payment, and on the slow-path branch the same anomaly model that
drives firewall TLS handshake duration also drives the POS-side outcome (slow
warning, then ERROR + stack trace if it crosses the ~5s app timeout).
"""
import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from ._util import load_factor, scale_factor, poisson, wave_activations, store_wave

# ---------------------------------------------------------------------------
# Per-terminal state — hardware generation, schema variations
# ---------------------------------------------------------------------------

# Outcome enums per generation
GEN1_OUTCOMES = {"success": "success", "slow": "slow", "timeout": "timeout", "declined": "declined"}
GEN2_OUTCOMES = {"success": "OK", "slow": "SLOW_RESPONSE", "timeout": "TIMEOUT", "declined": "DECLINED"}
GEN3_OUTCOMES = {"success": 0, "slow": 1, "timeout": 2, "declined": 3}

# Service-name conventions (older images emit the legacy mixed-case literal)
SERVICE_NEW = "pos-payment-client"
SERVICE_OLD = "PaymentClient"


def _assign_terminal_state(rng: random.Random, terminal_id: str, store: dict) -> dict:
    """Decide the immutable per-terminal traits: generation, host-field convention,
    service name, timestamp style. Stable per terminal across the run.
    """
    sub_rng = random.Random(hash((terminal_id, "pos-state")) & 0xFFFFFFFF)

    gen = sub_rng.choices([1, 2, 3], weights=[25, 50, 25], k=1)[0]
    host_field = "host.hostname" if sub_rng.random() < 0.15 else "host.name"
    service_name = SERVICE_OLD if gen == 1 and sub_rng.random() < 0.6 else SERVICE_NEW
    ts_style = sub_rng.choices(
        ["iso_offset", "iso_local", "syslog"],
        weights=[85, 12, 3],
        k=1,
    )[0]
    return {
        "terminal_id": terminal_id,
        "store": store,
        "gen": gen,
        "host_field": host_field,
        "service_name": service_name,
        "ts_style": ts_style,
    }


# ---------------------------------------------------------------------------
# Timestamp formatting
# ---------------------------------------------------------------------------

# Approximate offset hours per timezone (no DST math; demo only)
_TZ_OFFSET_HOURS = {
    "America/New_York":    -4,
    "America/Chicago":     -5,
    "America/Toronto":     -4,
    "America/Los_Angeles": -7,
    "America/Vancouver":   -7,
}


def _format_ts(ts_utc: datetime, store_tz: str, style: str) -> str:
    """Render a wall-clock timestamp the terminal would emit in its local logs."""
    offset_h = _TZ_OFFSET_HOURS.get(store_tz, 0)
    local = ts_utc + timedelta(hours=offset_h)
    if style == "iso_offset":
        sign = "+" if offset_h >= 0 else "-"
        return f"{local.strftime('%Y-%m-%dT%H:%M:%S')}.{local.microsecond // 1000:03d}{sign}{abs(offset_h):02d}:00"
    if style == "iso_local":
        return f"{local.strftime('%Y-%m-%dT%H:%M:%S')}.{local.microsecond // 1000:03d}"
    # syslog style: 'May  5 14:22:13' (no year, no offset)
    return local.strftime("%b %e %H:%M:%S").replace("  ", "  ")


# ---------------------------------------------------------------------------
# Stack-trace catalog (for semantic-search demo)
# ---------------------------------------------------------------------------

_TRACE_VARIANTS = [
    {
        "exception": "javax.net.ssl.SSLHandshakeException",
        "message_options": [
            "Read timed out",
            "Remote host terminated the handshake",
            "Connection reset during ssl handshake",
        ],
        "frames": [
            "    at sun.security.ssl.SSLSocketImpl.readHandshakeRecord(SSLSocketImpl.java:1377)",
            "    at sun.security.ssl.SSLSocketImpl.startHandshake(SSLSocketImpl.java:445)",
            "    at sun.security.ssl.SSLSocketImpl.startHandshake(SSLSocketImpl.java:421)",
            "    at com.summit.pos.gateway.GatewayClient.openChannel(GatewayClient.java:88)",
            "    at com.summit.pos.gateway.GatewayClient.authorize(GatewayClient.java:142)",
            "    at com.summit.pos.flow.PaymentFlow.runAuth(PaymentFlow.java:212)",
        ],
    },
    {
        "exception": "java.net.SocketTimeoutException",
        "message_options": [
            "tls handshake exceeded 5000ms",
            "connect timed out",
        ],
        "frames": [
            "    at java.base/sun.nio.ch.NioSocketImpl.timedFinishConnect(NioSocketImpl.java:546)",
            "    at java.base/sun.nio.ch.NioSocketImpl.connect(NioSocketImpl.java:597)",
            "    at java.base/java.net.SocksSocketImpl.connect(SocksSocketImpl.java:333)",
            "    at com.summit.pos.gateway.GatewayClient.openChannel(GatewayClient.java:88)",
            "    at com.summit.pos.gateway.GatewayClient.authorize(GatewayClient.java:142)",
            "    at com.summit.pos.flow.PaymentFlow.runAuth(PaymentFlow.java:212)",
        ],
    },
    {
        "exception": "org.bouncycastle.tls.TlsFatalAlert",
        "message_options": [
            "handshake_failure(40)",
            "internal_error(80) handshake exceeded application timeout",
        ],
        "frames": [
            "    at org.bouncycastle.tls.TlsProtocol.handleHandshakeMessage(TlsProtocol.java:614)",
            "    at org.bouncycastle.tls.TlsProtocol.processHandshakeQueue(TlsProtocol.java:559)",
            "    at org.bouncycastle.tls.TlsProtocol.safeReadRecord(TlsProtocol.java:870)",
            "    at com.acmepay.sdk.transport.SecureChannel.handshake(SecureChannel.java:124)",
            "    at com.acmepay.sdk.AcmePayClient.authorize(AcmePayClient.java:201)",
            "    at com.summit.pos.flow.PaymentFlow.runAuth(PaymentFlow.java:212)",
        ],
    },
    # Red-herring trace variant: looks payment-related but is actually a cert validation issue
    # (would NOT correlate to the firewall handshake slowdown). Sprinkled in at low rate.
    {
        "exception": "java.security.cert.CertPathValidatorException",
        "message_options": [
            "PKIX path validation failed",
            "validity check failed",
        ],
        "frames": [
            "    at java.base/sun.security.provider.certpath.PKIXCertPathValidator.validate(PKIXCertPathValidator.java:159)",
            "    at java.base/sun.security.validator.PKIXValidator.doValidate(PKIXValidator.java:434)",
            "    at com.summit.pos.gateway.GatewayClient.verifyCertChain(GatewayClient.java:212)",
            "    at com.summit.pos.flow.PaymentFlow.runAuth(PaymentFlow.java:212)",
        ],
        "red_herring": True,
    },
]


def _sample_stack_trace(rng: random.Random, slow_path_failure: bool) -> tuple[str, str, list[str]]:
    """Return (exception_class, message, frames). Slow-path failures get TLS-handshake-related
    traces; rare cases pull the red-herring cert-path trace.
    """
    if slow_path_failure:
        candidates = [t for t in _TRACE_VARIANTS if not t.get("red_herring")]
        # 2% chance to draw the red herring even on slow-path failures (real-world noise)
        if rng.random() < 0.02:
            candidates = [t for t in _TRACE_VARIANTS if t.get("red_herring")]
    else:
        candidates = [t for t in _TRACE_VARIANTS if t.get("red_herring")]
    variant = rng.choice(candidates)
    msg = rng.choice(variant["message_options"])
    return variant["exception"], msg, variant["frames"]


# ---------------------------------------------------------------------------
# Doc construction
# ---------------------------------------------------------------------------

def _build_doc(state: dict, ts_utc: datetime, level: str, message_text: str,
               sidecar: dict | None = None) -> dict:
    """Build one POS terminal log doc."""
    doc: dict = {
        "@timestamp": ts_utc.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "log": {"level": level},
        "message": message_text,
        "service": {"name": state["service_name"]},
        "event": {"dataset": "pos.terminal"},
    }
    # Host field convention varies
    if state["host_field"] == "host.hostname":
        doc["host"] = {"hostname": state["terminal_id"]}
    else:
        doc["host"] = {"name": state["terminal_id"]}
    if sidecar:
        doc.update(sidecar)
    return doc


# Hard-mode: timeouts are NOT cleanly tagged GATEWAY_TIMEOUT. Different vendor SDKs
# surface the underlying TLS / socket failure with different reason codes that look
# like generic infrastructure noise. The agent has to aggregate across reasons and
# notice the elevation, not filter on a single label.
_TLS_TIMEOUT_REASONS = [
    ("GATEWAY_TIMEOUT",   0.18),
    ("RETRY_EXHAUSTED",   0.26),
    ("UNKNOWN_ERROR",     0.22),
    ("CONNECTION_RESET",  0.18),
    ("INVALID_RESPONSE",  0.10),
    ("E_GW_0x42",         0.06),
]


def _sample_tls_timeout_reason(rng: random.Random) -> str:
    r = rng.random()
    cum = 0.0
    for code, w in _TLS_TIMEOUT_REASONS:
        cum += w
        if r < cum:
            return code
    return _TLS_TIMEOUT_REASONS[-1][0]


def _gen_payment_lines(rng: random.Random, state: dict, ts_utc: datetime,
                       affected: bool, hours_since_wave: float, write_fn) -> None:
    """Emit the 2-5 log lines for one payment authorization attempt."""
    store_tz = state["store"]["timezone"]
    txn_id = f"T-{rng.randint(0x10000000, 0xFFFFFFFF):08x}"
    amount = round(rng.uniform(8.0, 480.0), 2)
    amount_str = f"{amount:.2f}"

    load = load_factor(ts_utc)
    drift_factor = min(1.0, hours_since_wave / 36.0) if affected else 0.0

    # Hard-mode: drift + tail timeouts. Intensity tuned so aggregate ERROR-level rate
    # on affected stores is ≥3% (above KI structured-error threshold) while still no
    # single error reason dominates — the underlying signal is statistical, not labeled.
    if affected and rng.random() < drift_factor * load * 0.65:
        slow_duration_ms = max(200, int(rng.lognormvariate(7.6 + 0.5 * load * drift_factor, 0.55)))
        if slow_duration_ms >= 3500 and rng.random() < 0.55:
            outcome_kind = "timeout"
            duration_ms = slow_duration_ms
        else:
            outcome_kind = "slow"
            duration_ms = slow_duration_ms
    else:
        # Fast path with meaningful baseline drift on affected stores so latency
        # KIs see an aggregate p95 shift even on the success path.
        if rng.random() < 0.012:
            outcome_kind = "declined"
        else:
            outcome_kind = "success"
        baseline_drift = int(drift_factor * 350 * load) if affected else 0
        duration_ms = max(80, int(rng.gauss(900 + baseline_drift, 200 + 150 * drift_factor)))

    ts_local_str = _format_ts(ts_utc, store_tz, state["ts_style"])

    # 1. Authorizing line — formatting varies by terminal generation
    if state["gen"] == 1:
        msg = (
            f"{ts_local_str} INFO  [{state['terminal_id']}] {state['service_name']} - "
            f"Authorizing tx={txn_id} amount={amount_str} USD via gw={config.PAYMENT_GATEWAY_HOST}"
        )
        sidecar = {"pos": {"transaction_id": txn_id, "amount": amount_str, "currency": "USD",
                           "gateway_host": config.PAYMENT_GATEWAY_HOST}}
    elif state["gen"] == 2:
        msg = (
            f"{ts_local_str} INFO  [{state['terminal_id']}] {state['service_name']} - "
            f"Authorizing txnId={txn_id} amount=USD/{amount_str} gatewayHost={config.PAYMENT_GATEWAY_HOST}"
        )
        sidecar = {"txnId": txn_id, "amount": amount_str, "currency": "USD",
                   "gatewayHost": config.PAYMENT_GATEWAY_HOST}
    else:  # gen 3
        msg = (
            f"{ts_local_str} INFO  [{state['terminal_id']}] {state['service_name']} - "
            f"Authorizing transactionId={txn_id} amount={amount_str} USD gateway.host={config.PAYMENT_GATEWAY_HOST}"
        )
        sidecar = {"transactionId": txn_id, "amount": amount_str, "currency": "USD",
                   "gateway": {"host": config.PAYMENT_GATEWAY_HOST}}
    write_fn(_build_doc(state, ts_utc, "INFO", msg, sidecar))

    # 2. Optional slow-warning line if duration crossed ~3.5s
    if outcome_kind in ("slow", "timeout") and duration_ms > 3500:
        warn_ts = ts_utc + timedelta(milliseconds=int(duration_ms * 0.7))
        warn_local = _format_ts(warn_ts, store_tz, state["ts_style"])
        if state["gen"] == 1:
            warn_msg = (f"{warn_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                        f"Authorization slow ({int(duration_ms * 0.7)}ms) tx={txn_id}")
            warn_sidecar = {"pos": {"transaction_id": txn_id, "outcome": GEN1_OUTCOMES["slow"]}}
        elif state["gen"] == 2:
            warn_msg = (f"{warn_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                        f"Slow response txnId={txn_id} elapsedMs={int(duration_ms * 0.7)}")
            warn_sidecar = {"txnId": txn_id, "result": GEN2_OUTCOMES["slow"]}
        else:
            warn_msg = (f"{warn_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                        f"slow_response transactionId={txn_id} gateway.duration_ms={int(duration_ms * 0.7)}")
            warn_sidecar = {"transactionId": txn_id, "gateway": {"outcome": GEN3_OUTCOMES["slow"], "duration_ms": int(duration_ms * 0.7)}}
        write_fn(_build_doc(state, warn_ts, "WARN", warn_msg, warn_sidecar))

    # 3. Result line + optional stack trace
    end_ts = ts_utc + timedelta(milliseconds=duration_ms)
    end_local = _format_ts(end_ts, store_tz, state["ts_style"])

    if outcome_kind == "success":
        if state["gen"] == 1:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"Authorization ok tx={txn_id} approval=A{rng.randint(100000, 999999)} duration_ms={duration_ms}")
            sidecar = {"pos": {"transaction_id": txn_id, "outcome": GEN1_OUTCOMES["success"], "duration_ms": duration_ms}}
        elif state["gen"] == 2:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"OK txnId={txn_id} approval=A{rng.randint(100000, 999999)} durationMs={duration_ms}")
            sidecar = {"txnId": txn_id, "result": GEN2_OUTCOMES["success"], "durationMs": duration_ms}
        else:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"approved transactionId={txn_id} approval=A{rng.randint(100000, 999999)} gateway.duration_ms={duration_ms}")
            sidecar = {"transactionId": txn_id, "gateway": {"outcome": GEN3_OUTCOMES["success"], "duration_ms": duration_ms}}
        write_fn(_build_doc(state, end_ts, "INFO", res_msg, sidecar))
        return

    if outcome_kind == "declined":
        decline_reasons = [
            ("declined", "INSUFFICIENT_FUNDS"),
            ("declined", "INVALID_CVV"),
            ("declined", "DO_NOT_HONOR"),
        ]
        _, reason = rng.choice(decline_reasons)
        if state["gen"] == 1:
            res_msg = (f"{end_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                       f"Authorization declined tx={txn_id} reason={reason} duration_ms={duration_ms}")
            sidecar = {"pos": {"transaction_id": txn_id, "outcome": GEN1_OUTCOMES["declined"], "duration_ms": duration_ms}}
        elif state["gen"] == 2:
            res_msg = (f"{end_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                       f"DECLINED txnId={txn_id} reason={reason} durationMs={duration_ms}")
            sidecar = {"txnId": txn_id, "result": GEN2_OUTCOMES["declined"], "durationMs": duration_ms}
        else:
            res_msg = (f"{end_local} WARN  [{state['terminal_id']}] {state['service_name']} - "
                       f"declined transactionId={txn_id} reason={reason} gateway.duration_ms={duration_ms}")
            sidecar = {"transactionId": txn_id, "gateway": {"outcome": GEN3_OUTCOMES["declined"], "duration_ms": duration_ms}}
        write_fn(_build_doc(state, end_ts, "WARN", res_msg, sidecar))
        return

    if outcome_kind == "slow":
        # Slow but eventually approved
        if state["gen"] == 1:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"Authorization ok (slow) tx={txn_id} approval=A{rng.randint(100000, 999999)} duration_ms={duration_ms}")
            sidecar = {"pos": {"transaction_id": txn_id, "outcome": GEN1_OUTCOMES["slow"], "duration_ms": duration_ms}}
        elif state["gen"] == 2:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"SLOW_RESPONSE_OK txnId={txn_id} approval=A{rng.randint(100000, 999999)} durationMs={duration_ms}")
            sidecar = {"txnId": txn_id, "result": GEN2_OUTCOMES["slow"], "durationMs": duration_ms}
        else:
            res_msg = (f"{end_local} INFO  [{state['terminal_id']}] {state['service_name']} - "
                       f"approved_slow transactionId={txn_id} approval=A{rng.randint(100000, 999999)} gateway.duration_ms={duration_ms}")
            sidecar = {"transactionId": txn_id, "gateway": {"outcome": GEN3_OUTCOMES["slow"], "duration_ms": duration_ms}}
        write_fn(_build_doc(state, end_ts, "INFO", res_msg, sidecar))
        return

    # outcome_kind == "timeout" — reason is diversified across vendor SDKs;
    # GATEWAY_TIMEOUT is just one of several codes the underlying TLS failure surfaces as.
    timeout_reason = _sample_tls_timeout_reason(rng)
    if state["gen"] == 1:
        res_msg = (f"{end_local} ERROR [{state['terminal_id']}] {state['service_name']} - "
                   f"Authorization failed tx={txn_id} reason={timeout_reason} duration_ms={duration_ms}")
        sidecar = {"pos": {"transaction_id": txn_id, "outcome": GEN1_OUTCOMES["timeout"], "duration_ms": duration_ms}}
    elif state["gen"] == 2:
        res_msg = (f"{end_local} ERROR [{state['terminal_id']}] {state['service_name']} - "
                   f"TIMEOUT txnId={txn_id} reason={timeout_reason} durationMs={duration_ms}")
        sidecar = {"txnId": txn_id, "result": GEN2_OUTCOMES["timeout"], "durationMs": duration_ms,
                   "errorCode": timeout_reason}
    else:
        res_msg = (f"{end_local} ERROR [{state['terminal_id']}] {state['service_name']} - "
                   f"timeout transactionId={txn_id} reason={timeout_reason} gateway.duration_ms={duration_ms}")
        sidecar = {"transactionId": txn_id, "gateway": {"outcome": GEN3_OUTCOMES["timeout"], "duration_ms": duration_ms},
                   "error": {"code": timeout_reason}}
    write_fn(_build_doc(state, end_ts, "ERROR", res_msg, sidecar))

    # Stack trace as a separate doc, slightly later (multi-line traces are typically
    # joined in real pipelines but here we emit one per line for simplicity).
    exc_class, exc_msg, frames = _sample_stack_trace(rng, slow_path_failure=True)
    trace_text = f"{exc_class}: {exc_msg}\n" + "\n".join(frames)
    # ~3% truncated mid-frame
    if rng.random() < 0.03:
        trace_text = trace_text[:rng.randint(800, 1400)] + " ... [truncated]"
    trace_ts = end_ts + timedelta(milliseconds=2)
    write_fn(_build_doc(state, trace_ts, "ERROR", trace_text))


# ---------------------------------------------------------------------------
# Background noise
# ---------------------------------------------------------------------------

_HEARTBEAT_MSGS = [
    "heartbeat ok",
    "session keepalive",
    "till status: ready",
]

_NOISE_MSGS = [
    ("WARN",  "ReceiptPrinter - paper low warning"),
    ("ERROR", "ReceiptPrinter - paper out; please replace roll"),
    ("WARN",  "CardReader - usb device disconnected"),
    ("INFO",  "CardReader - usb device reconnected"),
    ("INFO",  "CashierSession - login ok"),
    ("INFO",  "CashierSession - logout"),
]


def _emit_heartbeat(state: dict, ts_utc: datetime, write_fn) -> None:
    msg_text = rng_for(state, "hb").choice(_HEARTBEAT_MSGS)
    store_tz = state["store"]["timezone"]
    local = _format_ts(ts_utc, store_tz, state["ts_style"])
    msg = f"{local} INFO  [{state['terminal_id']}] {state['service_name']} - {msg_text}"
    write_fn(_build_doc(state, ts_utc, "INFO", msg))


def rng_for(state: dict, salt: str) -> random.Random:
    return random.Random(hash((state["terminal_id"], salt, state.get("seed_salt", ""))) & 0xFFFFFFFF)


def _emit_noise(rng: random.Random, state: dict, ts_utc: datetime, write_fn) -> None:
    level, body = rng.choice(_NOISE_MSGS)
    store_tz = state["store"]["timezone"]
    local = _format_ts(ts_utc, store_tz, state["ts_style"])
    msg = f"{local} {level:5s} [{state['terminal_id']}] {body}"
    write_fn(_build_doc(state, ts_utc, level, msg))


# ---------------------------------------------------------------------------
# Main generate
# ---------------------------------------------------------------------------

def generate(stores: list[dict], out_path: Path, seed: int = config.SEED) -> int:
    rng = random.Random(seed ^ 0xB055)

    waves = wave_activations()

    # Build per-terminal state
    terminal_states = []
    for s in stores:
        store = s["store"]
        if not store["terminal_ids"]:
            continue
        for tid in store["terminal_ids"]:
            state = _assign_terminal_state(rng, tid, store)
            terminal_states.append(state)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    f = out_path.open("w")
    count = [0]

    def write_doc(doc: dict) -> None:
        f.write(json.dumps(doc) + "\n")
        count[0] += 1

    # Walk window minute-by-minute. Per minute, per terminal, emit:
    # - heartbeat (low rate)
    # - payment auths (poisson)
    # - background noise (rare)
    #
    # POS_RATE_FACTOR scales all per-terminal rates uniformly. We size the demo
    # corpus down (target ~20k docs total) — the demo's value is in the cross-source
    # narrative + semantic-search-on-stack-traces, not raw log volume. ERROR docs
    # stay proportional to payment failure rate, so the anomaly signal is preserved.
    POS_RATE_FACTOR = 0.025

    minutes = config.WINDOW_HOURS * 60
    for m in range(minutes):
        minute_start = config.WINDOW_START + timedelta(minutes=m)
        load = load_factor(minute_start)
        scl = scale_factor(minute_start) * POS_RATE_FACTOR

        for state in terminal_states:
            store = state["store"]
            if store["subnet"] is None:
                # Pre-cutover store; terminal not yet online
                continue

            wave = store_wave(store)
            wave_active = waves.get(wave)
            affected = wave_active is not None and minute_start >= wave_active
            hours_since_wave = (
                (minute_start - wave_active).total_seconds() / 3600
                if (affected and wave_active is not None)
                else 0.0
            )

            # Heartbeat at low constant rate, slightly more during business hours
            if rng.random() < 0.05 * scl:
                _emit_heartbeat(state, minute_start + timedelta(seconds=rng.uniform(0, 60)), write_doc)

            # Payment auth attempts. Per-terminal rate scales with load and scale tier.
            # Peak: ~0.3/min/terminal (~18/hour). Off-peak: ~0.02/min.
            payment_lambda = (0.02 + 0.28 * load) * scl
            n_payments = poisson(rng, payment_lambda)
            for _ in range(n_payments):
                ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
                _gen_payment_lines(rng, state, ts, affected, hours_since_wave, write_doc)

            # Background noise (rare)
            if rng.random() < 0.005 * scl:
                ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
                _emit_noise(rng, state, ts, write_doc)

    f.close()
    return count[0]


if __name__ == "__main__":
    from . import cmdb

    stores = list(cmdb.generate(Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"))
    out = Path(config.DATA_DIR) / "pos-terminal" / "events.ndjson"
    n = generate(stores, out)
    print(f"wrote {n} POS terminal events to {out}")
