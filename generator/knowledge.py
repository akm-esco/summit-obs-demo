"""Generate change-events (rollout waves + ambient noise) and the runbook KB corpus.

Both are small, curated indices the agent retrieves from. The change-events
index drives the actual-vs-projected dashboard; the runbook corpus exercises
the semantic_text retrieval surface.

The change-events index carries the seven sp-tls-strict rollout waves PLUS
~25 ambient distractor changes (deploys, infra updates, other security/cert
changes, feature flags) so a naive "FROM change-events | SORT @timestamp DESC"
no longer trivially yields the smoking gun. All ambient docs reuse the existing
schema fields — no mapping changes required.
"""
import json
import random
from datetime import timedelta
from pathlib import Path

from . import config


def _wave_change_event(w: dict) -> dict:
    completed = w["hours_offset"] < 0
    scheduled_at = config.T0 + timedelta(hours=w["hours_offset"])
    completed_at = scheduled_at if completed else None

    return {
        "@timestamp": scheduled_at.isoformat().replace("+00:00", "Z"),
        "change": {
            "id": f"CHG-2026-{400 + w['wave']:04d}",
            "title": f"Apply {config.TARGET_PROFILE} to {w['device_group']} (wave {w['wave']})",
            "wave_number": w["wave"],
            "status": "completed" if completed else "scheduled",
            "scheduled_at": scheduled_at.isoformat().replace("+00:00", "Z"),
            "completed_at": completed_at.isoformat().replace("+00:00", "Z") if completed_at else None,
            "firewall_node": w["firewall"],
            "device_group_target": w["device_group"],
            "security_profile": config.TARGET_PROFILE,
            "target_rule": config.TARGET_RULE,
            "affected_subnet_count": w["count"],
            "cumulative_pct": w["cumulative_pct"],
            "owner": "network-platform-team",
            "ticket_url": f"https://chgmgmt.summitathletics.internal/CHG-2026-{400 + w['wave']:04d}",
        },
    }


# ---------------------------------------------------------------------------
# Ambient distractor changes
# ---------------------------------------------------------------------------
# A real change-management system has many entries in any given week; the
# rollout waves should not be the only thing in the index. These distractors
# reuse the existing schema fields exclusively — fields that don't apply to a
# given change type are simply omitted (ES treats them as missing).
#
# All distractors here belong to systems *unrelated* to the checkout/payment
# path: HR, loyalty, marketing, search, analytics, employee tooling, internal
# admin. A reasonable SRE reading this list should immediately see that none
# of them could cause payment-auth timeouts on store-side terminals.
#
# IDs use varied prefixes (DPL/INF/FF/OPS/CERT) to mirror real ticket systems.
# Status is "completed" for past hours_offset, "scheduled" for future.

# (hours_offset, id, title, owner, optional firewall fields dict)
# fw_fields is None for every noise item — none of these touch firewall config.
_NOISE_CHANGES = [
    # --- App deploys (unrelated services) ---
    (-92, "DPL-2026-0801", "Deploy loyalty-api v0.9.3 to prod",
     "loyalty-team", None),
    (-86, "DPL-2026-0809", "Deploy recommendations-svc v1.0.42 to prod",
     "ml-platform", None),
    (-80, "DPL-2026-0814", "Deploy search-svc v4.2.0 to prod (typeahead latency fix)",
     "search-team", None),
    (-72, "DPL-2026-0817", "Deploy email-marketing-svc v1.8.2 to prod",
     "marketing-eng", None),
    (-66, "DPL-2026-0821", "Deploy hr-portal v2.1.5 to prod (PTO calendar fix)",
     "hr-platform", None),
    (-58, "DPL-2026-0828", "Deploy timeclock-app v3.0.0 (kiosk firmware)",
     "store-it", None),
    (-50, "DPL-2026-0834", "Deploy returns-portal v0.5.1 to staging",
     "ecommerce-eng", None),
    (-40, "DPL-2026-0840", "Deploy inventory-reporting-svc v1.4.0 to prod",
     "data-platform", None),
    (-22, "DPL-2026-0848", "Deploy notification-svc v1.5.0 to prod (SMS template refresh)",
     "marketing-eng", None),

    # --- Infrastructure / DB ops (no checkout-path systems) ---
    (-90, "INF-2026-0301", "Resize k8s node pool prod-us-west (12 -> 16 nodes, analytics workload)",
     "platform-engineering", None),
    (-78, "INF-2026-0305", "Nightly DB index rebuild on analytics-warehouse",
     "data-platform", None),
    (-64, "INF-2026-0309", "Log retention policy bump 30d -> 60d on stage logs",
     "data-platform", None),
    (-44, "INF-2026-0317", "Kafka cluster upgrade to 3.7.1 (data-platform)",
     "data-platform", None),
    (-32, "INF-2026-0322", "DB index rebuild on customer-profiles-primary",
     "data-platform", None),
    (-12, "INF-2026-0327", "Rolling OS patches on k8s nodes us-east (analytics + ML workloads)",
     "platform-engineering", None),
    (-6, "INF-2026-0330", "Decommission legacy reporting host reporting-old-01",
     "data-platform", None),

    # --- Operational / ops chatter ---
    (-82, "OPS-2026-0201", "Rotate IAM service-account keys (quarterly)",
     "security-platform", None),
    (-60, "OPS-2026-0208", "Update vendor contact info in CMDB",
     "ops-eng", None),
    (-36, "OPS-2026-0215", "Backup policy refresh on hr-database",
     "hr-platform", None),
    (-18, "CERT-2026-0093", "Renew internal-admin-portal TLS cert (internal-only)",
     "security-platform", None),

    # --- Feature flags (unrelated to checkout/payment) ---
    (-70, "FF-2026-0142", "Enable loyalty-points-2x-weekend (all stores)",
     "product-engineering", None),
    (-54, "FF-2026-0148", "Enable new-onboarding-flow for store managers (hr-portal)",
     "hr-platform", None),
    (-26, "FF-2026-0152", "A/B test new homepage hero banner (10% e-commerce traffic)",
     "marketing-eng", None),
    (-8, "FF-2026-0155", "Enable employee-discount-stack in hr-portal",
     "hr-platform", None),

    # --- Future scheduled noise (mixes with the future scheduled rollout waves) ---
    (12, "INF-2026-0331", "Scheduled DB index rebuild on analytics-warehouse",
     "data-platform", None),
    (24, "OPS-2026-0220", "Scheduled rotation of dashboard cache keys (grafana)",
     "ops-eng", None),
    (36, "DPL-2026-0852", "Scheduled deploy: loyalty-api v0.9.4 (canary)",
     "loyalty-team", None),
    (60, "FF-2026-0156", "Scheduled flag flip: new-recommendation-model (5% e-commerce)",
     "ml-platform", None),
]


def _noise_change_event(rec: tuple) -> dict:
    hours_offset, change_id, title, owner, fw_fields = rec
    completed = hours_offset < 0
    scheduled_at = config.T0 + timedelta(hours=hours_offset)
    completed_at = scheduled_at if completed else None
    iso = lambda t: t.isoformat().replace("+00:00", "Z") if t else None

    change = {
        "id": change_id,
        "title": title,
        "status": "completed" if completed else "scheduled",
        "scheduled_at": iso(scheduled_at),
        "completed_at": iso(completed_at),
        "owner": owner,
        "ticket_url": f"https://chgmgmt.summitathletics.internal/{change_id}",
    }
    if fw_fields:
        # Only populate firewall-shape fields when the change actually touches
        # firewall config — keeps noise honest about the schema.
        change.update(fw_fields)

    return {
        "@timestamp": iso(scheduled_at),
        "change": change,
    }


def generate_change_events(out_path: Path) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    docs = [_wave_change_event(w) for w in config.WAVES]
    docs.extend(_noise_change_event(rec) for rec in _NOISE_CHANGES)
    # Sort by @timestamp ascending so the file reads naturally; index order
    # doesn't matter for ES but it makes diffing/inspection easier.
    docs.sort(key=lambda d: d["@timestamp"])
    with out_path.open("w") as f:
        for d in docs:
            f.write(json.dumps(d) + "\n")
    return len(docs)


# ---------------------------------------------------------------------------
# Runbooks
# ---------------------------------------------------------------------------
# 12 docs. The agent should retrieve the rollout plan and the payment-gateway
# investigation guide via semantic search; the rest are noise / adjacent.

_RUNBOOKS = [
    {
        "id": "RB-001",
        "title": "Firewall security profile rollout plan: sp-tls-strict",
        "tags": ["network", "change-management", "firewall", "tls"],
        "owner": "network-platform-team",
        "body": (
            "## Plan\n"
            "Roll out the sp-tls-strict security profile to the allow-payments-egress rule across all "
            "store device groups. Sequenced over seven waves, one device group per wave, executed daily "
            "at 14:00 UTC.\n\n"
            "## Schedule\n"
            "- Wave 1: dg-stores-east (fw-edge-01) — 12 stores\n"
            "- Wave 2: dg-stores-northeast (fw-edge-02) — cumulative 22%\n"
            "- Wave 3: dg-stores-central (fw-edge-03) — cumulative 38%\n"
            "- Wave 4: dg-stores-west (fw-edge-04) — cumulative 55%\n"
            "- Wave 5: dg-stores-southeast (fw-edge-05) — cumulative 70%\n"
            "- Wave 6: dg-stores-canada (fw-edge-06) — cumulative 85%\n"
            "- Wave 7: dg-stores-residual (fw-edge-07) — cumulative 100%\n\n"
            "## Rollback\n"
            "Per-wave rollback is supported. Revert via change-management ticket referencing "
            "CHG-2026-04NN; the device-group push retains the prior security profile in commit history. "
            "Pause subsequent waves before rolling back to avoid drift.\n\n"
            "## Pre-flight checks\n"
            "- TLS handshake p95 to payment gateway under 800ms on the target device group for 24h prior\n"
            "- No active payment-gateway incidents\n"
            "- Notify retail-ops oncall 1h before each wave\n"
        ),
    },
    {
        "id": "RB-002",
        "title": "Payment gateway intermittent timeouts: investigation guide",
        "tags": ["payments", "incident-response", "tls"],
        "owner": "retail-platform-sre",
        "body": (
            "## Symptoms\n"
            "- Spike in `GATEWAY_TIMEOUT` errors on POS terminals\n"
            "- Auth failure rate elevated but customers can usually retry successfully\n"
            "- BOPIS reservation latency climbs (inventory-service shares the egress path)\n\n"
            "## Investigation order\n"
            "1. Check payment gateway provider status page first.\n"
            "2. Inspect POS terminal logs for SSL handshake exceptions; cluster by error pattern.\n"
            "3. Identify affected terminals, then map to stores via the assets-stores CMDB.\n"
            "4. Correlate to firewall TRAFFIC logs filtered by source subnet and destination domain.\n"
            "5. If TLS handshake times are elevated only on a subset of stores, suspect a recent "
            "firewall configuration change. Check CONFIG events in the days prior.\n"
            "6. If a security profile or rule change correlates in time, escalate to the network team.\n\n"
            "## Common root causes seen in past incidents\n"
            "- Firewall security profile tightening (deep TLS inspection on outbound 443)\n"
            "- Certificate rotation timing\n"
            "- Payment gateway provider-side throttling\n"
            "- Store ISP routing changes (rare)\n"
        ),
    },
    {
        "id": "RB-003",
        "title": "POS terminal hardware troubleshooting",
        "tags": ["pos", "hardware"],
        "owner": "store-it",
        "body": (
            "## Receipt printer paper-out\n"
            "Replace paper roll. If the warning persists, the optical sensor may be obstructed; "
            "wipe with a dry cloth.\n\n"
            "## Card reader USB disconnect\n"
            "Reseat the USB cable. If it recurs, swap the cable; replace reader if persistent.\n\n"
            "## Terminal won't boot\n"
            "Check power, then verify the boot drive in BIOS. Image refresh procedure is RB-007.\n"
        ),
    },
    {
        "id": "RB-004",
        "title": "BOPIS reservation failure playbook",
        "tags": ["bopis", "ecommerce", "incident-response"],
        "owner": "ecommerce-sre",
        "body": (
            "## Symptoms\n"
            "Customers reporting BOPIS orders failing at checkout, or marked as 'unable to fulfill'.\n\n"
            "## Investigation\n"
            "1. Check inventory-service health and recent deploys.\n"
            "2. Inspect APM traces for POST /api/bopis/reserve transactions; look for upstream errors.\n"
            "3. If failures cluster by fulfillment store, the issue is store-side: check "
            "POS / store network availability for those stores.\n"
            "4. If failures span all stores evenly, the issue is in inventory-service or its dependencies.\n"
        ),
    },
    {
        "id": "RB-005",
        "title": "Network failover playbook",
        "tags": ["network", "incident-response"],
        "owner": "network-platform-team",
        "body": (
            "Failover procedure for the edge firewall HA pair. Triggered by loss of heartbeat between "
            "primary and secondary. Manual failover via the management console; automated failover "
            "occurs within 15 seconds of heartbeat loss.\n"
        ),
    },
    {
        "id": "RB-006",
        "title": "TLS certificate rotation runbook",
        "tags": ["tls", "certificates"],
        "owner": "security-engineering",
        "body": (
            "Rotate TLS certificates for internal services on a 90-day cadence. Use the cert-manager "
            "operator. Edge certificates handled separately by the public-PKI process. Pinned certs "
            "(payment gateway, partner APIs) must be rotated coordinated with the partner.\n"
        ),
    },
    {
        "id": "RB-007",
        "title": "POS terminal image refresh procedure",
        "tags": ["pos", "imaging"],
        "owner": "store-it",
        "body": (
            "Re-image a POS terminal. Boot from the imaging USB, select the current production image, "
            "verify checksum, run post-install join script. Estimated downtime per terminal: 35 minutes.\n"
        ),
    },
    {
        "id": "RB-008",
        "title": "Store opening / IT readiness checklist",
        "tags": ["store-ops", "onboarding"],
        "owner": "store-it",
        "body": (
            "Pre-opening checklist: subnet provisioned in CMDB, firewall device group assigned, "
            "POS terminals imaged and joined, payment gateway tokens issued, signage configured.\n"
        ),
    },
    {
        "id": "RB-009",
        "title": "Incident commander handbook",
        "tags": ["incident-response"],
        "owner": "retail-platform-sre",
        "body": (
            "Roles and responsibilities during a customer-impacting incident. Commander, scribe, "
            "comms lead. Escalation paths. Postmortem template.\n"
        ),
    },
    {
        "id": "RB-010",
        "title": "SLO definitions: retail customer-facing services",
        "tags": ["slo", "observability"],
        "owner": "retail-platform-sre",
        "body": (
            "POS payment authorization success rate: 99.5% over rolling 1h window. "
            "BOPIS reservation success rate: 99.0% over rolling 1h window. "
            "Web checkout p95 latency: under 1.2 seconds.\n"
        ),
    },
    {
        "id": "RB-011",
        "title": "Payment gateway provider contacts and runbook escalation",
        "tags": ["payments", "vendor"],
        "owner": "retail-platform-sre",
        "body": (
            "Primary contact: NOC pager (24/7). Provider status page: status.acme-pay.net. "
            "Escalate after 15 minutes of confirmed gateway-side impact. Have transaction IDs ready.\n"
        ),
    },
    {
        "id": "RB-012",
        "title": "ECS field reference for retail logs",
        "tags": ["observability", "schema"],
        "owner": "observability-team",
        "body": (
            "Quick reference for commonly-confused fields. POS streams have undergone partial ECS "
            "migration; legacy fields may coexist. Firewall logs use a vendor-native fw.* namespace "
            "alongside ECS mappings; the fw.generated_time field is authoritative for event time. "
            "APM transaction.id and POS transaction.id are unrelated namespaces and should not be "
            "joined.\n"
        ),
    },
]


def generate_runbooks(out_path: Path) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w") as f:
        for rb in _RUNBOOKS:
            doc = {
                "id": rb["id"],
                "title": rb["title"],
                "body": rb["body"],
                "tags": rb["tags"],
                "owner": rb["owner"],
                "last_updated": "2026-04-15T00:00:00Z",
                "url": f"https://wiki.summitathletics.internal/runbooks/{rb['id']}",
            }
            f.write(json.dumps(doc) + "\n")
    return len(_RUNBOOKS)


if __name__ == "__main__":
    base = Path(config.DATA_DIR)
    n_changes = generate_change_events(base / "change-events" / "changes.ndjson")
    n_runbooks = generate_runbooks(base / "runbooks" / "runbooks.ndjson")
    print(f"wrote {n_changes} change-events, {n_runbooks} runbooks")
