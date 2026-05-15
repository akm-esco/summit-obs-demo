"""Validate that the generated data supports the demo's cross-source narrative.

Each check corresponds to a join the agent should be able to make. If any of
these fail, the demo data is broken — fix the generator before ingesting.

Run:
    python -m scripts.validate
"""
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path

from generator import config as _config

DATA = Path("data")
T0 = _config.T0
# The "last day" of demo data — used for windowed checks where drift is fully ramped.
LAST_DAY_PATH = T0.strftime("%Y/%m/%d")
LAST_24H_CUTOFF = (T0 - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")


def _fail(msg: str) -> None:
    print(f"  FAIL: {msg}")


def _ok(msg: str) -> None:
    print(f"  ok:   {msg}")


def check_cmdb(stores: list[dict]) -> bool:
    print("[1] CMDB shape and joins")
    ok = True
    if len(stores) != 120:
        _fail(f"expected 120 stores, got {len(stores)}"); ok = False
    else:
        _ok("120 stores")

    by_prefix = Counter()
    null_subnet = 0
    for s in stores:
        sid = s["id"]
        if sid.startswith("STR-"):
            by_prefix["STR-"] += 1
        elif sid.startswith("LGS-"):
            by_prefix["LGS-"] += 1
        elif sid.isdigit():
            by_prefix["numeric"] += 1
        else:
            by_prefix["other"] += 1
        if s["subnet"] is None:
            null_subnet += 1

    if by_prefix["LGS-"] != 12: _fail(f"LGS- count {by_prefix['LGS-']}"); ok = False
    if by_prefix["numeric"] != 8: _fail(f"numeric count {by_prefix['numeric']}"); ok = False
    if by_prefix["other"]: _fail(f"unknown prefix count {by_prefix['other']}"); ok = False
    if null_subnet != 2: _fail(f"null-subnet count {null_subnet}"); ok = False
    if ok:
        _ok(f"id mix: STR-{by_prefix['STR-']} / LGS-{by_prefix['LGS-']} / numeric {by_prefix['numeric']}, 2 null subnets")
    return ok


def check_change_events() -> bool:
    print("[2] change-events: 7 sp-tls-strict waves (2 completed, 5 scheduled) plus ambient noise")
    ce = [json.loads(l)["change"] for l in (DATA / "change-events" / "changes.ndjson").open()]
    waves = [c for c in ce if c.get("security_profile") == "sp-tls-strict"]
    completed = [c for c in waves if c["status"] == "completed"]
    scheduled = [c for c in waves if c["status"] == "scheduled"]
    noise = [c for c in ce if c.get("security_profile") != "sp-tls-strict"]
    ok = len(completed) == 2 and len(scheduled) == 5 and len(noise) >= 20
    if ok:
        _ok(f"waves: {len(completed)} completed + {len(scheduled)} scheduled, max cumulative {max(c['cumulative_pct'] for c in scheduled)}%; ambient noise: {len(noise)} docs")
    else:
        _fail(f"got {len(completed)} completed waves, {len(scheduled)} scheduled waves, {len(noise)} noise docs")
    return ok


def check_runbooks() -> bool:
    print("[3] runbooks: rollout-plan and payment-gateway-investigation present")
    runbooks = [json.loads(l) for l in (DATA / "runbooks" / "runbooks.ndjson").open()]
    titles = {r["title"] for r in runbooks}
    needed = [
        "Firewall security profile rollout plan: sp-tls-strict",
        "Payment gateway intermittent timeouts: investigation guide",
    ]
    ok = all(t in titles for t in needed)
    if ok:
        _ok(f"{len(runbooks)} runbooks incl. rollout plan + payment-gateway guide")
    else:
        for n in needed:
            if n not in titles:
                _fail(f"missing runbook: {n}")
    return ok


def check_firewall_anomaly(stores: list[dict]) -> bool:
    print("[4] firewall TRAFFIC: affected store subnets show elevated TLS handshake duration after wave activation")
    ok = True

    affected_subnets = []
    unaffected_subnets = []
    for s in stores:
        if not s["subnet"]: continue
        wave = int(s["firewall_node"].split("-")[-1])
        net = ip_network(s["subnet"])
        if wave in (1, 2):
            affected_subnets.append(net)
        else:
            unaffected_subnets.append(net)

    affected_p95 = []
    unaffected_p95 = []
    rule_marker = '"rule":"allow-payments-egress"'
    files = sorted((DATA / "gcs-staging" / "firewall").rglob("*.log.gz"))
    for fp in files:
        if LAST_DAY_PATH not in str(fp): continue  # last day only — anomaly window
        with gzip.open(fp, "rt") as f:
            for line in f:
                if rule_marker not in line: continue
                m = re.search(r'"src":"([0-9.]+)".*"tls_handshake_ms":(\d+)', line)
                if not m: continue
                src = ip_address(m.group(1))
                ms = int(m.group(2))
                for net in affected_subnets:
                    if src in net:
                        affected_p95.append(ms); break
                else:
                    for net in unaffected_subnets:
                        if src in net:
                            unaffected_p95.append(ms); break

    affected_p95.sort()
    unaffected_p95.sort()
    if not affected_p95 or not unaffected_p95:
        _fail("no payment-flow handshake samples found"); return False
    a95 = affected_p95[int(len(affected_p95) * 0.95)]
    u95 = unaffected_p95[int(len(unaffected_p95) * 0.95)]

    # Hard-mode: gradual drift means the gap is smaller (~3-5x, not 16x).
    if a95 < 600:
        _fail(f"affected p95 {a95}ms — too low; drift not climbing"); ok = False
    if u95 > 600:
        _fail(f"unaffected p95 {u95}ms — too high; signal leak"); ok = False
    if a95 < u95 * 1.8:
        _fail(f"affected p95 {a95} not meaningfully > unaffected {u95}; should be ≥1.8x"); ok = False
    if ok:
        _ok(f"affected p95 {a95}ms vs unaffected p95 {u95}ms (gap {a95 / u95:.1f}x — drift-driven)")
    return ok


def check_firewall_config_commits() -> bool:
    print("[5] firewall CONFIG: rollout commits present (now vendor-cryptic; CHG-2026-04XX is the cross-ref key)")
    target_count = 0
    distractor_count = 0
    files = sorted((DATA / "gcs-staging" / "firewall").rglob("*.log.gz"))
    for fp in files:
        with gzip.open(fp, "rt") as f:
            for line in f:
                if "edge-fw CONFIG " not in line: continue
                # Hard-mode: target commits no longer mention "sp-tls-strict" or
                # "allow-payments-egress" by name; they carry CHG-2026-04XX refs only.
                if re.search(r"CHG-2026-040[12]", line):
                    target_count += 1
                else:
                    distractor_count += 1
    if target_count != 2:
        _fail(f"target commits: expected 2 (waves 1-2 with CHG-2026-0401/0402 ref), got {target_count}"); return False
    if distractor_count < 15:
        _fail(f"distractor commits: expected ~20, got {distractor_count}"); return False
    _ok(f"{target_count} target commits buried among {distractor_count} distractors (cryptic — CHG-04XX cross-ref required)")
    return True


def check_pos_terminal_outcomes(stores: list[dict]) -> bool:
    print("[6] POS terminal: ERROR-level rate modestly elevated on affected waves (hard mode — no single error code)")
    # Hard-mode validation: instead of looking for a specific GATEWAY_TIMEOUT reason
    # (which is now only ~18% of the failures), we check that the AGGREGATE
    # error-level message rate is meaningfully higher on affected waves than baseline.
    wave_of = {t: int(s["firewall_node"].split("-")[-1]) for s in stores if s["subnet"] for t in s["terminal_ids"]}
    counts = defaultdict(Counter)
    for line in (DATA / "pos-terminal" / "events.ndjson").open():
        d = json.loads(line)
        level = d.get("log", {}).get("level")
        tid = d.get("host", {}).get("name") or d.get("host", {}).get("hostname")
        wave = wave_of.get(tid)
        if wave is None:
            continue
        if level == "ERROR":
            counts[wave]["error"] += 1
        counts[wave]["all"] += 1

    affected_pct = []
    unaffected_pct = []
    for wave in sorted(counts):
        c = counts[wave]
        total = c["all"]
        pct = 100 * c["error"] / total if total else 0
        if wave in (1, 2):
            affected_pct.append(pct)
        else:
            unaffected_pct.append(pct)
    if not affected_pct:
        _fail("no affected wave data"); return False
    # Hard-mode: gap should still be visible but smaller (e.g. 1.5-3% vs ~0.5% baseline).
    avg_aff = sum(affected_pct) / len(affected_pct)
    avg_un = sum(unaffected_pct) / len(unaffected_pct) if unaffected_pct else 0
    # Hard-mode: drift averaged over 96h dilutes; expect ~0.4-1% on affected vs ~0% baseline.
    if avg_aff < 0.4:
        _fail(f"affected ERROR pct too low: {avg_aff:.2f}%; should be >0.4%")
        return False
    if avg_aff < avg_un * 2.0:
        _fail(f"affected ({avg_aff:.2f}%) not meaningfully > unaffected ({avg_un:.2f}%); should be ≥2x")
        return False
    _ok(f"affected ERROR rate avg {avg_aff:.2f}% vs unaffected {avg_un:.2f}% (gap {avg_aff/max(avg_un,0.01):.1f}x)")
    return True


def check_pos_schema_variants() -> bool:
    print("[7] POS terminal: 3 generations + dual host/service field variants present")
    gens = Counter(); host_fields = Counter(); services = Counter()
    for line in (DATA / "pos-terminal" / "events.ndjson").open():
        d = json.loads(line)
        if "txnId" in d: gens[2] += 1
        elif "transactionId" in d: gens[3] += 1
        elif "pos" in d and "transaction_id" in d.get("pos", {}): gens[1] += 1
        h = d.get("host", {})
        if "name" in h: host_fields["host.name"] += 1
        if "hostname" in h: host_fields["host.hostname"] += 1
        services[d.get("service", {}).get("name", "?")] += 1
    if not all(g in gens for g in (1, 2, 3)):
        _fail(f"missing terminal generation: {dict(gens)}"); return False
    if "host.hostname" not in host_fields or host_fields["host.hostname"] / sum(host_fields.values()) < 0.05:
        _fail(f"host.hostname variant missing or rare: {dict(host_fields)}"); return False
    if "PaymentClient" not in services:
        _fail(f"legacy service.name=PaymentClient missing: {dict(services)}"); return False
    _ok(f"gens {dict(gens)}, host fields {dict(host_fields)}, service names {dict(services)}")
    return True


def check_pos_transactions_schema() -> bool:
    print("[8] POS transactions: legacy / dual-write / new schema variants present")
    legacy = dual = new = 0
    has_unmapped = False
    for line in (DATA / "pos-transactions" / "events.ndjson").open():
        d = json.loads(line)
        has_legacy = "terminal_id" in d
        has_pos = "pos" in d and "terminal_id" in d.get("pos", {})
        if has_legacy and not has_pos: legacy += 1
        elif has_legacy and has_pos: dual += 1
        elif has_pos: new += 1
        if d.get("error", {}).get("code", "").startswith("E_GW_"):
            has_unmapped = True
    if not (legacy and dual and new):
        _fail(f"need all three variants, got legacy={legacy} dual={dual} new={new}"); return False
    if not has_unmapped:
        _fail("no unmapped vendor error codes (E_GW_*) leaked"); return False
    _ok(f"legacy {legacy} / dual {dual} / new {new}, unmapped vendor codes present")
    return True


def check_webapp_bopis(stores: list[dict]) -> bool:
    print("[9] web access: BOPIS reservation latency elevated on affected fulfillment stores (last 24h, drift fully ramped)")
    wave_of = {s["id"]: int(s["firewall_node"].split("-")[-1]) for s in stores if s["subnet"]}
    cutoff = LAST_24H_CUTOFF  # last 24h of demo window
    durs = defaultdict(list)
    for line in (DATA / "webapp-access" / "events.ndjson").open():
        d = json.loads(line)
        if d["url"]["path"] != "/api/bopis/reserve": continue
        if d.get("@timestamp", "") < cutoff: continue
        m = re.search(r"\?store=([A-Z0-9-]+)", d["url"]["original"])
        if not m: continue
        store_id = m.group(1)
        wave = wave_of.get(store_id)
        if wave: durs[wave].append(d["event"]["duration"] / 1_000_000)  # ms

    if not durs:
        _fail("no BOPIS reservation requests with store= param"); return False
    affected_p95 = []
    unaffected_p95 = []
    for wave, samples in durs.items():
        samples.sort()
        p95 = samples[int(len(samples) * 0.95)]
        if wave in (1, 2):
            affected_p95.append(p95)
        else:
            unaffected_p95.append(p95)
    if not affected_p95: _fail("no affected samples"); return False
    # Hard-mode in the last-24h window: gap is ~3-10x
    if min(affected_p95) < 350:
        _fail(f"affected p95 {affected_p95}ms — drift too weak in last 24h"); return False
    if max(unaffected_p95) > 800:
        _fail(f"unaffected p95 {unaffected_p95}ms — too high"); return False
    if min(affected_p95) < max(unaffected_p95) * 1.5:
        _fail(f"gap too small: affected min {min(affected_p95):.0f}ms vs unaffected max {max(unaffected_p95):.0f}ms"); return False
    _ok(f"affected p95 {min(affected_p95):.0f}-{max(affected_p95):.0f}ms vs unaffected ~{max(unaffected_p95):.0f}ms (last 24h)")
    return True


def check_apm_payment_spans(stores: list[dict]) -> bool:
    print("[10] APM: inventory-service spans to payments.acme-pay.net elevated on affected stores (last 24h)")
    wave_of = {s["id"]: int(s["firewall_node"].split("-")[-1]) for s in stores if s["subnet"]}
    cutoff = LAST_24H_CUTOFF  # last 24h of demo window
    durs = defaultdict(list)
    for line in (DATA / "apm" / "events.ndjson").open():
        d = json.loads(line)
        if d["processor"]["event"] != "span": continue
        if d.get("@timestamp", "") < cutoff: continue
        if d["agent"]["name"] == "istio": continue  # exclude sidecar
        if d["span"]["destination"]["service"]["resource"] != "payments.acme-pay.net:443": continue
        store_id = d.get("labels", {}).get("fulfillment_store_id")
        if not store_id: continue
        wave = wave_of.get(store_id)
        if wave: durs[wave].append(d["span"]["duration"]["us"] / 1000)  # ms

    if not durs:
        _fail("no inventory-service payment spans found"); return False
    affected_p95 = []
    unaffected_p95 = []
    for wave, samples in durs.items():
        samples.sort()
        p95 = samples[int(len(samples) * 0.95)]
        if wave in (1, 2):
            affected_p95.append(p95)
        else:
            unaffected_p95.append(p95)
    # Hard-mode: gradual drift; gap is now ~2-4x
    if min(affected_p95) < 250:
        _fail(f"affected p95 {affected_p95}ms — drift too weak"); return False
    if max(unaffected_p95) > 500:
        _fail(f"unaffected p95 {unaffected_p95}ms — too high"); return False
    if min(affected_p95) < max(unaffected_p95) * 1.5:
        _fail(f"gap too small: affected min {min(affected_p95):.0f}ms vs unaffected max {max(unaffected_p95):.0f}ms"); return False
    _ok(f"affected p95 {min(affected_p95):.0f}-{max(affected_p95):.0f}ms vs unaffected ~{max(unaffected_p95):.0f}ms (drift)")
    return True


def main() -> int:
    stores = [json.loads(l)["store"] for l in (DATA / "cmdb" / "stores.ndjson").open()]
    checks = [
        lambda: check_cmdb(stores),
        check_change_events,
        check_runbooks,
        lambda: check_firewall_anomaly(stores),
        check_firewall_config_commits,
        lambda: check_pos_terminal_outcomes(stores),
        check_pos_schema_variants,
        check_pos_transactions_schema,
        lambda: check_webapp_bopis(stores),
        lambda: check_apm_payment_spans(stores),
    ]
    results = [c() for c in checks]
    print()
    if all(results):
        print(f"PASSED ({len(results)}/{len(results)} checks)")
        return 0
    failed = sum(1 for r in results if not r)
    print(f"FAILED ({failed}/{len(results)} checks failed)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
