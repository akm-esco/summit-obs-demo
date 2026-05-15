"""Generate firewall logs as raw syslog-style text in gzipped hourly files.

These files land in data/gcs-staging/firewall/YYYY/MM/DD/ and represent what
would be uploaded to a GCS bucket and consumed by the Elastic Agent GCS
integration. Phase 4 will define the ingest pipeline that parses these lines
back into structured ECS + fw.* documents.

Line format (one event per line):

    <PRI>1 <iso-ts> <hostname> edge-fw <LOG_TYPE> {compact-json-payload}

Where LOG_TYPE is TRAFFIC | THREAT | CONFIG | SYSTEM. Field naming is intentionally
mixed: most fields use snake_case keys, but the message embeds enough variety
that the agent has to inspect the parsed mapping to write working queries.

Rollout signal:
- Wave-related CONFIG commits (waves 1-2 only, since 3-7 are future) buried among
  ~20 distractor admin commits.
- TRAFFIC events for affected store subnets after their wave's activation time
  show elevated tls_handshake_ms (load-correlated).
"""
import gzip
import math
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from ipaddress import ip_network
from pathlib import Path

from . import config

PAYMENT_GATEWAY_IPS = ["203.0.113.44", "203.0.113.45", "203.0.113.46"]


def _load_factor(ts: datetime) -> float:
    """Approximate aggregate retail load (0 to 1) at a given UTC timestamp.

    Peak: 14-22 UTC (covers business day across US/CA). Off-peak: 22-04 UTC.
    """
    h = ts.hour + ts.minute / 60.0
    if 14 <= h <= 22:
        return 0.85 + 0.15 * abs(math.sin(math.pi * (h - 14) / 8))
    if h > 22 or h <= 4:
        return 0.08
    return 0.08 + (h - 4) * 0.077  # ramp from 0.08 to 0.85 over 04-14


def _scale_factor(ts: datetime) -> float:
    """Tiered volume: full in the last 24h, 1/4 prior. Plus global SCALE."""
    hours_before_T0 = (config.T0 - ts).total_seconds() / 3600.0
    base = 1.0 if hours_before_T0 <= 24 else 0.25
    return base * config.SCALE


def _store_subnet_first_ip(subnet_cidr: str) -> int:
    """Integer of the first usable host in a /24."""
    net = ip_network(subnet_cidr)
    return int(net.network_address) + 1


def _random_ip_in_subnet(rng: random.Random, subnet_cidr: str) -> str:
    net = ip_network(subnet_cidr)
    base = int(net.network_address)
    # /24 → 254 usable hosts (skip .0 and .255)
    offset = rng.randint(1, 254)
    return str(net.network_address.__class__(base + offset))


def _random_external_ip(rng: random.Random) -> str:
    # Various non-payment destinations: CDNs, SaaS providers, package mirrors
    pools = [
        ("104.16.0.0", 16),    # Cloudflare-ish
        ("151.101.0.0", 16),   # Fastly-ish
        ("52.84.0.0", 14),     # AWS CloudFront-ish
        ("142.250.0.0", 15),   # Google-ish
        ("13.107.0.0", 16),    # Microsoft-ish
    ]
    base, prefix = rng.choice(pools)
    net = ip_network(f"{base}/{prefix}")
    base_int = int(net.network_address)
    span = net.num_addresses - 2
    return str(net.network_address.__class__(base_int + rng.randint(1, span)))


def _format_pri_iso(ts: datetime, pri: int = 14) -> str:
    return f"<{pri}>1 {ts.isoformat(timespec='milliseconds')}"


def _payload(items: dict) -> str:
    """Serialize the per-event payload as compact JSON.

    JSON is unambiguous about quoted strings vs. delimiters, which avoids the
    parsing fragility of key=value with spaces inside quoted values.
    """
    import json as _json
    cleaned = {k: v for k, v in items.items() if v is not None and v != ""}
    return _json.dumps(cleaned, separators=(",", ":"))


# ---------------------------------------------------------------------------
# CONFIG commits: rollout-related + distractors
# ---------------------------------------------------------------------------

# Distractor commits sprinkled across the 96h window. Each entry: (relative_hours_before_T0, firewall, admin, message)
_DISTRACTOR_COMMITS = [
    (90, "fw-edge-04", "kchen", "add nat policy nat-warehouse-print for printer subnet"),
    (88, "fw-edge-02", "rmoreno", "extend sni inspection coverage on guest-wifi-egress"),
    (84, "fw-edge-01", "kchen", "rotate management plane tls profile pkcs"),
    (80, "fw-edge-06", "ldubois", "update motd banner for compliance training week"),
    (76, "fw-edge-03", "kchen", "disable unused policy legacy-fax-out"),
    (70, "fw-edge-05", "rmoreno", "add cert pinning bypass for partner-api endpoint"),
    (66, "fw-edge-04", "kchen", "tighten threat profile on dmz-inbound rule"),
    (62, "fw-edge-07", "ldubois", "bump session timeout on rule allow-corp-egress"),
    (58, "fw-edge-02", "rmoreno", "add ip group ipg-emergency-services for 911 voip"),
    (54, "fw-edge-01", "kchen", "remove deprecated url category retail-allow-old"),
    (50, "fw-edge-03", "rmoreno", "schedule weekly antivirus signature pull"),
    (46, "fw-edge-06", "ldubois", "add address object loyalty-api-east"),
    (40, "fw-edge-04", "kchen", "increase log forwarder buffer to 256MiB"),
    (36, "fw-edge-02", "rmoreno", "drop legacy ipsec tunnel to vendor-x"),
    (30, "fw-edge-05", "kchen", "tag deprecated rule cleanup-2025-q4 for removal"),
    (24, "fw-edge-07", "rmoreno", "enable zone protection profile dos-light on guest"),
    (18, "fw-edge-01", "ldubois", "add geo block for rfc1918 leak detection"),
    (12, "fw-edge-03", "kchen", "rotate ipsec psk for branch-office tunnel"),
    (8,  "fw-edge-04", "rmoreno", "update threat exception list q2-2026"),
    (4,  "fw-edge-06", "ldubois", "lower idle session timeout from 30m to 15m"),
]


def _rollout_commits() -> list[tuple]:
    """Return only rollout commits whose timestamp falls within the 96h window
    (i.e. completed waves 1-2). Future waves do NOT generate firewall events.
    """
    out = []
    for w in config.WAVES:
        if w["hours_offset"] >= 0:
            continue  # future waves not yet executed
        # Vendor-cryptic commit text: device-group push events with internal change
        # IDs and opaque profile revisions. Plain-English context lives in the
        # change-management ticket (CHG-2026-04XX in the change-events index),
        # NOT in the commit message. The agent must cross-reference to decode.
        chg_id = f"CHG-2026-04{w['wave']:02d}"
        rev_hex = f"a1c{w['wave'] + 3:x}"
        flags_hex = f"0x{0x40000 | (w['wave'] << 8):08x}"
        if w["wave"] == 1:
            msg = (
                f"commit dg={w['device_group']} pol-rev=spv2.{rev_hex} flags={flags_hex} "
                f"({chg_id}) sec-profile-update"
            )
        else:
            msg = (
                f"push dg={w['device_group']} pol-rev=spv2.{rev_hex} ({chg_id}); "
                f"replicating prior dg-east baseline"
            )
        ts = config.T0 + timedelta(hours=w["hours_offset"])
        out.append((ts, w["firewall"], "rmoreno", msg, w["device_group"], config.TARGET_RULE, config.TARGET_PROFILE))
    return out


def _format_config_event(ts: datetime, host: str, admin: str, msg: str,
                         device_group: str | None, target_rule: str | None,
                         target_profile: str | None, subtype: str = "commit") -> str:
    # Obscure the config_path and rule_target — vendor-style numeric refs.
    # The agent must cross-reference change-events (or runbooks) to map these
    # back to a human-readable rule name / profile.
    if target_profile:
        config_path = f"vsys1.profiles.spv2.{hash((target_profile, 'profile')) & 0xFFFF:04x}"
    else:
        config_path = "vsys1"
    if target_rule:
        rule_ref = f"rid-{abs(hash((target_rule, 'rule'))) % 9000 + 1000}"
    else:
        rule_ref = ""
    fields = {
        "gen_time": ts.isoformat(timespec="milliseconds"),
        "subtype": subtype,
        "admin_user": admin,
        "device_group": device_group or "shared",
        "config_path": config_path,
        "rule_target": rule_ref,
        "commit_message": msg,
    }
    head = _format_pri_iso(ts)
    return f"{head} {host} edge-fw CONFIG {_payload(fields)}"


# ---------------------------------------------------------------------------
# TRAFFIC events
# ---------------------------------------------------------------------------

def _is_store_affected(store: dict, ts: datetime, wave_activations: dict) -> bool:
    """A store is affected by the rollout once its wave's activation timestamp has passed."""
    wave_ts = wave_activations.get(store["wave"])
    if wave_ts is None:
        return False
    return ts >= wave_ts


def _tls_handshake_ms(rng: random.Random, ts: datetime, affected: bool,
                      hours_since_wave: float = 0.0) -> int:
    """Sample TLS handshake duration.

    Hard-mode (stats-based): the affected stores experience GRADUAL baseline drift
    rather than a clean step-change with a heavy slow-path. The agent must
    compare time-windowed percentiles to a baseline (or use a baseline-aware KI)
    to notice — a single point-in-time query does not light up.

    Drift profile (per affected device group):
    - Hours 0-12 after wave activation: drift +0 → +60ms
    - Hours 12-36: drift +60 → +220ms
    - Hours 36-72: drift +220 → +500ms
    - Hours 72+: drift +500 → +900ms
    Plus modest variance amplification at peak load. Tail timeouts (>5s) are
    rare but real (~1-2% of payment flows on affected stores at peak hours).
    """
    base = max(40, int(rng.gauss(180, 40)))
    if not affected or hours_since_wave <= 0:
        return base
    load = _load_factor(ts)

    # Drift function — faster ramp + higher peak so the AGGREGATE p95 across the
    # 96h window (which is what KI dataset_analysis sees) lands well above 2x baseline.
    # Still gradual: late-window data dominates aggregate, but the curve is monotonic,
    # not a step change.
    if hours_since_wave < 6:
        drift_mid = 25 * hours_since_wave             # 0 → 150ms
    elif hours_since_wave < 18:
        drift_mid = 150 + (hours_since_wave - 6) * 30  # 150 → 510ms
    elif hours_since_wave < 36:
        drift_mid = 510 + (hours_since_wave - 18) * 35  # 510 → 1140ms
    elif hours_since_wave < 60:
        drift_mid = 1140 + (hours_since_wave - 36) * 32  # 1140 → 1900ms
    else:
        drift_mid = 1900 + min(700, (hours_since_wave - 60) * 12)  # 1900 → 2600ms

    # Variance amplifies with load — peak hours have wider spread.
    drift_sigma = 80 + drift_mid * 0.5 * load
    extra = max(0, int(rng.gauss(drift_mid * load, drift_sigma)))

    # Tail event (~3-6% at peak): outlier handshake that crosses 5s.
    if rng.random() < load * load * 0.10 * min(1.0, hours_since_wave / 36.0):
        extra = max(extra, rng.randint(4500, 11000))

    return base + extra


def _session_duration_ms(rng: random.Random, handshake_ms: int) -> int:
    """Total session duration as recorded by the firewall."""
    if handshake_ms >= 4800 and rng.random() < 0.55:
        return handshake_ms + rng.randint(80, 500)
    return handshake_ms + rng.randint(700, 2400)


def _format_traffic(ts: datetime, host: str, src_ip: str, dst_ip: str,
                    sport: int, dport: int, app: str, rule: str,
                    action: str, zone_from: str, zone_to: str,
                    device_group: str, bytes_sent: int, bytes_received: int,
                    sni: str | None, tls_handshake_ms: int | None,
                    duration_ms: int, session_id: int, subtype: str = "end") -> str:
    fields = {
        "gen_time": ts.isoformat(timespec="milliseconds"),
        "subtype": subtype,
        "session": session_id,
        "src": src_ip,
        "dst": dst_ip,
        "sport": sport,
        "dport": dport,
        "proto": "tcp",
        "app": app,
        "rule": rule,
        "action": action,
        "zone_from": zone_from,
        "zone_to": zone_to,
        "device_group": device_group,
        "bytes_sent": bytes_sent,
        "bytes_received": bytes_received,
        "sni": sni or "",
        "tls_handshake_ms": tls_handshake_ms if tls_handshake_ms is not None else "",
        "duration_ms": duration_ms,
    }
    head = _format_pri_iso(ts)
    return f"{head} {host} edge-fw TRAFFIC {_payload(fields)}"


def _format_threat(ts: datetime, host: str, src_ip: str, dst_ip: str,
                   threat_id: str, threat_name: str, severity: str,
                   device_group: str) -> str:
    fields = {
        "gen_time": ts.isoformat(timespec="milliseconds"),
        "subtype": "alert",
        "src": src_ip,
        "dst": dst_ip,
        "threat_id": threat_id,
        "threat_name": threat_name,
        "severity": severity,
        "device_group": device_group,
        "action": "drop",
    }
    head = _format_pri_iso(ts, pri=11)
    return f"{head} {host} edge-fw THREAT {_payload(fields)}"


def _format_system(ts: datetime, host: str, msg: str) -> str:
    fields = {"gen_time": ts.isoformat(timespec="milliseconds"), "message": msg}
    head = _format_pri_iso(ts, pri=13)
    return f"{head} {host} edge-fw SYSTEM {_payload(fields)}"


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

def generate(stores: list[dict], out_root: Path, seed: int = config.SEED) -> dict:
    rng = random.Random(seed ^ 0xF1A6)

    out_root.mkdir(parents=True, exist_ok=True)

    # Pre-compute wave activation timestamps
    wave_activations = {
        w["wave"]: config.T0 + timedelta(hours=w["hours_offset"])
        for w in config.WAVES
    }

    # Group stores by firewall_node (only those with subnets)
    stores_by_fw: dict[str, list[dict]] = defaultdict(list)
    for s in stores:
        if s["store"]["subnet"] is None:
            continue
        stores_by_fw[s["store"]["firewall_node"]].append(s)

    # Pre-build CONFIG events list (sparse, ~25-30 commits over the window)
    config_events: list[tuple[datetime, str]] = []
    for ts, host, admin, msg, dg, target_rule, target_profile in _rollout_commits():
        config_events.append((ts, _format_config_event(ts, host, admin, msg, dg, target_rule, target_profile)))
    for hours_before, host, admin, msg in _DISTRACTOR_COMMITS:
        ts = config.T0 - timedelta(hours=hours_before)
        line = _format_config_event(ts, host, admin, msg, device_group=None, target_rule=None, target_profile=None)
        config_events.append((ts, line))

    # Open output files lazily, one per (date, hour) per firewall
    open_files: dict[tuple, gzip.GzipFile] = {}

    def _file_for(ts: datetime) -> gzip.GzipFile:
        date_path = ts.strftime("%Y/%m/%d")
        hour = ts.strftime("%H")
        path = out_root / date_path / f"edge-fw-{ts.strftime('%Y-%m-%d')}-{hour}.log.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        key = (date_path, hour)
        if key not in open_files:
            open_files[key] = gzip.open(path, "at", encoding="utf-8")
        return open_files[key]

    counts = defaultdict(int)
    session_seq = 100000

    # 1. Walk the window minute-by-minute and emit TRAFFIC events
    minutes = config.WINDOW_HOURS * 60
    for m in range(minutes):
        minute_start = config.WINDOW_START + timedelta(minutes=m)
        minute_load = _load_factor(minute_start)
        minute_scale = _scale_factor(minute_start)

        for fw_host, fw_stores in stores_by_fw.items():
            for store in fw_stores:
                subnet = store["store"]["subnet"]
                dg = store["store"]["device_group"]
                affected = _is_store_affected(store, minute_start, wave_activations)
                # How long since this store's wave activated (for gradual drift).
                wave_ts = wave_activations.get(store["wave"])
                hours_since_wave = (
                    (minute_start - wave_ts).total_seconds() / 3600
                    if (affected and wave_ts is not None)
                    else 0.0
                )

                # Per-minute event rates per store
                # Payment: peak ~0.6/min/store, off ~0.05
                # Other:   peak ~1.5/min/store, off ~0.15
                payment_lambda = (0.05 + 0.55 * minute_load) * minute_scale
                other_lambda = (0.15 + 1.35 * minute_load) * minute_scale

                n_payment = _poisson(rng, payment_lambda)
                n_other = _poisson(rng, other_lambda)

                for _ in range(n_payment):
                    ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
                    src_ip = _random_ip_in_subnet(rng, subnet)
                    dst_ip = rng.choice(PAYMENT_GATEWAY_IPS)
                    handshake = _tls_handshake_ms(rng, ts, affected, hours_since_wave)
                    dur = _session_duration_ms(rng, handshake)
                    action = "allow"
                    sni = config.PAYMENT_GATEWAY_HOST if rng.random() > 0.05 else None
                    bytes_sent = rng.randint(2400, 6800)
                    bytes_received = rng.randint(1800, 5200)
                    line = _format_traffic(
                        ts, fw_host, src_ip, dst_ip,
                        sport=rng.randint(40000, 60000), dport=443,
                        app="ssl", rule=config.TARGET_RULE, action=action,
                        zone_from="store-subnets", zone_to="internet",
                        device_group=dg,
                        bytes_sent=bytes_sent, bytes_received=bytes_received,
                        sni=sni, tls_handshake_ms=handshake,
                        duration_ms=dur, session_id=session_seq,
                    )
                    session_seq += 1
                    _file_for(ts).write(line + "\n")
                    counts["TRAFFIC_payment"] += 1

                for _ in range(n_other):
                    ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
                    src_ip = _random_ip_in_subnet(rng, subnet)
                    dst_ip = _random_external_ip(rng)
                    app = rng.choices(["web-browsing", "ssl", "dns", "ntp", "google-update"],
                                      weights=[40, 35, 10, 8, 7], k=1)[0]
                    rule = rng.choice(["allow-web-egress", "allow-corp-egress", "allow-update-egress"])
                    sni_present = app == "ssl" and rng.random() > 0.20
                    sni = (rng.choice(["cdn.cloudflare.net", "static.fastly.net",
                                       "googleapis.com", "windowsupdate.microsoft.com"])
                           if sni_present else None)
                    handshake = max(20, int(rng.gauss(95, 25))) if app == "ssl" else None
                    bytes_sent = rng.randint(400, 12000)
                    bytes_received = rng.randint(800, 80000)
                    dur = rng.randint(50, 4000)
                    line = _format_traffic(
                        ts, fw_host, src_ip, dst_ip,
                        sport=rng.randint(40000, 60000), dport=443 if app == "ssl" else 80,
                        app=app, rule=rule, action="allow",
                        zone_from="store-subnets", zone_to="internet",
                        device_group=dg,
                        bytes_sent=bytes_sent, bytes_received=bytes_received,
                        sni=sni, tls_handshake_ms=handshake,
                        duration_ms=dur, session_id=session_seq,
                    )
                    session_seq += 1
                    _file_for(ts).write(line + "\n")
                    counts["TRAFFIC_other"] += 1

    # 2. Sprinkle CONFIG events
    for ts, line in config_events:
        _file_for(ts).write(line + "\n")
        counts["CONFIG"] += 1

    # 3. THREAT events (low rate, mostly noise)
    threat_rate_per_hour = 25  # across whole fleet
    for hour in range(config.WINDOW_HOURS):
        ts_hour = config.WINDOW_START + timedelta(hours=hour)
        n = _poisson(rng, threat_rate_per_hour * _scale_factor(ts_hour))
        for _ in range(n):
            ts = ts_hour + timedelta(seconds=rng.uniform(0, 3600))
            fw_host = rng.choice(list(stores_by_fw.keys()))
            store = rng.choice(stores_by_fw[fw_host])
            subnet = store["store"]["subnet"]
            tid = rng.choice([
                ("39001", "Suspicious DNS Query", "low"),
                ("40123", "Drive-by Download Attempt", "medium"),
                ("38500", "Anonymous Proxy Use", "low"),
                ("41200", "SQL Injection Attempt", "medium"),
                ("42050", "Crypto Mining Domain", "informational"),
            ])
            line = _format_threat(
                ts, fw_host,
                src_ip=_random_external_ip(rng),
                dst_ip=_random_ip_in_subnet(rng, subnet),
                threat_id=tid[0], threat_name=tid[1], severity=tid[2],
                device_group=store["store"]["device_group"],
            )
            _file_for(ts).write(line + "\n")
            counts["THREAT"] += 1

    # 4. SYSTEM events (very low)
    system_msgs = [
        "log forwarder reconnected to collector",
        "ha heartbeat ok primary",
        "session table at 62% capacity",
        "antivirus signature update applied version 8842-1721",
        "configuration sync complete",
    ]
    for hour in range(config.WINDOW_HOURS):
        ts_hour = config.WINDOW_START + timedelta(hours=hour)
        n = _poisson(rng, 5 * _scale_factor(ts_hour))
        for _ in range(n):
            ts = ts_hour + timedelta(seconds=rng.uniform(0, 3600))
            fw_host = f"fw-edge-{rng.randint(1, config.EDGE_FIREWALLS):02d}"
            line = _format_system(ts, fw_host, rng.choice(system_msgs))
            _file_for(ts).write(line + "\n")
            counts["SYSTEM"] += 1

    # Close files
    for f in open_files.values():
        f.close()

    return dict(counts)


def _poisson(rng: random.Random, lam: float) -> int:
    """Knuth's Poisson sampler. Fine for small lambdas."""
    if lam <= 0:
        return 0
    if lam > 30:
        # Normal approximation for large lambdas
        return max(0, int(rng.gauss(lam, math.sqrt(lam))))
    L = math.exp(-lam)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= rng.random()
        if p <= L:
            return k - 1


if __name__ == "__main__":
    import sys
    from . import cmdb

    stores = list(cmdb.generate(Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"))
    out_root = Path(config.DATA_DIR) / "gcs-staging" / "firewall"
    counts = generate(stores, out_root)
    total = sum(counts.values())
    print(f"wrote {total} firewall events under {out_root}:")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
