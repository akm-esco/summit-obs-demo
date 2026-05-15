# Demo narrative — Summit Athletics

## Company
Summit Athletics — mid-size sporting goods retailer, ~120 brick-and-mortar stores across US/CA, plus e-commerce with BOPIS (buy-online-pickup-in-store).

## Personas
- **Maya** — SRE on-call, owns the alert response. Drives the demo.
- *(Off-camera)* network team, who made the change that caused the incident.

## Root cause
72 hours before T-0, the network team began a **multi-wave rollout** of a firewall security profile update that tightened TLS inspection on outbound traffic from store subnets to the third-party payment gateway. The rollout is scheduled across seven device-group waves over ~10 days from a config-management system, advancing daily to the next wave. Some store subnets hit a slow path on the firewall under load, adding intermittent latency to TLS handshakes with the payment gateway. Effect is load-correlated, so it looks "intermittent."

By T-0, **only waves 1–2 have completed (~22% of stores)**. Waves 3–7 are scheduled but not yet executed — that is the prevention payoff if Maya catches it in time.

## Timeline

| Time | Event | Where it shows up |
|---|---|---|
| T-72h | Wave 1 committed on `fw-edge-01` (~12 stores, ~10% of fleet); first hints of TLS handshake retries | Network logs (GCS) — CONFIG commit + small handshake-retry uptick |
| T-48h | Wave 2 committed on `fw-edge-02` (cumulative ~22 stores, ~18%) | Network logs (GCS) |
| T-24h | Cumulative ~22% of stores affected as wave 2 propagation settles. POS terminals at affected stores see intermittent payment-auth timeouts (~5–10%); customers retry, most succeed | POS logs (Elastic) |
| T-12h | BOPIS inventory reservation calls share the same egress path; web checkout p95 climbs at affected stores' fulfillment paths | Web/APM (Elastic) |
| T-2h | Failure rate aggregated across the affected ~22% crosses anomaly thresholds; Significant Events fire on POS auth-failure spike + web checkout latency anomaly | Elastic |
| T-0 (demo "now") | Maya opens Kibana, sees the events, asks Agent Builder *"why are POS transactions failing intermittently across stores?"* Agent correlates POS + web + GCS network logs, surfaces the firewall rule update as the cross-source common factor and **points to the change-management plan showing waves 3–7 scheduled over the next 5 days**. | Agent Builder |
| **T+24h (counterfactual)** | Wave 3 (`fw-edge-03`, dg-stores-central) executes per schedule → cumulative ~38% of stores affected. POS auth-failure rate roughly doubles. SLO breach likely. | (Would have shown up in network + POS streams) |
| **T+48h (counterfactual)** | Wave 4 (`fw-edge-04`, dg-stores-west) → cumulative ~55%. | |
| **T+72h (counterfactual)** | Wave 5 (`fw-edge-05`, dg-stores-southeast) → cumulative ~70%. | |
| **T+96h (counterfactual)** | Wave 6 (`fw-edge-06`, dg-stores-canada) → cumulative ~85%. | |
| **T+120h (counterfactual)** | Wave 7 (`fw-edge-07`, dg-stores-residual) → cumulative **~100%** (full fleet). Every transacting store impacted; revenue impact significant. | |
| **Result with Elastic** | Catching at T-0 (~22% impacted) prevents waves 3–7 → blast radius capped at ~22% instead of 100%. **~78% of fleet protected.** | Change-management plan (KB) + `change-events` projection rendered alongside actuals on the dashboard |

## ROI framing for the demo
The story is **not** "Elastic found the root cause of a full outage." It's **"Elastic found the root cause when only ~22% of stores were affected, before the rolling change reached the rest of the fleet."** The dashboard explicitly contrasts:
- **Actual** rollout / impact curve (waves 1–2 complete, paused at ~22%)
- **Projected** rollout / impact curve (waves 3–7, dashed) showing the climb to **100% of stores by T+120h**

That gap between the two curves — the area between actual-22% and projected-100% — is the visualized prevention story. The agent's RCA cites the `change-events` index and the rollout-plan KB doc, so the prevention claim is traceable to data, not asserted.

**Quantifiable framing for the speaker** (numbers we'll have in the data, can be cited live):
- Stores prevented from impact: ~94 of 120 (~78% of fleet)
- Time saved: detection at T-0 vs. likely escalation at T+24h SLO breach (≈ 24h faster than threshold-based alerting on aggregate would have caught it)
- Transactions protected per hour: derivable from baseline transaction volume × counterfactual auth-failure rate at the unaffected stores

## Why this story
- Genuinely cross-source — neither POS nor web alone reveals the cause.
- The smoking gun lives in cold/external GCS data, so the agent's reach across stores is the payoff.
- "Intermittent + load-correlated" justifies anomaly detection / significant events vs. simple thresholds.
- Realistic — firewall-change-causes-payment-issues is a war story every retail SRE has lived.

## Out of scope
- Real PCI/PII (use generic transaction IDs, no card data).
- Multi-region beyond US/CA stores.
- Mobile app, inventory back-office, supply chain.
