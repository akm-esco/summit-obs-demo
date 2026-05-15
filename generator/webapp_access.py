"""Web access logs — nginx combined-format text in `message`, structured fields
parsed by a stock nginx ingest pipeline.

Realism:
- `source.ip` is the load-balancer egress (10.0.4.x), not the user.
- Real client IP comes from X-Forwarded-For, parsed into `network.forwarded_ip`.
- `url.path` excludes query string; `url.original` includes it.
- BOPIS reservation requests have a `?store=STR-XXXX` query param identifying
  the fulfillment store. Only visible in `url.original`.
- Most traffic is static assets — only a slice of /api/checkout and /api/bopis/reserve
  calls degrade.
- ~5% of docs have user_agent.original but no parsed user_agent.name (parser failed).
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from ._util import load_factor, scale_factor, poisson, wave_activations, store_wave


_LB_EGRESS_IPS = ["10.0.4.18", "10.0.4.19", "10.0.4.20", "10.0.4.21"]

_USER_AGENTS = [
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
     "Chrome", "Windows", "10"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
     "Safari", "macOS", "14.5"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
     "Mobile Safari", "iOS", "17.5"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36",
     "Chrome Mobile", "Android", "14"),
    # Bot/parser-fail UA
    ("curl/7.81.0", None, None, None),
    ("Bingbot/2.0", None, None, None),
]

# Static assets dominate volume; api endpoints are smaller share but where the demo lives.
_STATIC_PATHS = [
    "/static/css/main.<hash>.css",
    "/static/js/app.<hash>.js",
    "/static/images/hero-running-shoe.jpg",
    "/static/images/cat-trail-running.jpg",
    "/static/fonts/proxima-nova.woff2",
    "/favicon.ico",
    "/robots.txt",
]
_BROWSE_PATHS = [
    "/", "/c/running", "/c/yoga", "/c/team-sports", "/c/winter",
    "/p/trail-shoe-{n}", "/p/yoga-mat-{n}", "/p/jersey-{n}",
    "/search", "/cart", "/account", "/account/orders",
]
_API_PATHS = [
    ("/api/cart/get", "GET", "cart-svc"),
    ("/api/cart/add", "POST", "cart-svc"),
    ("/api/cart/remove", "POST", "cart-svc"),
    ("/api/recommend", "GET", "recommender-svc"),
    ("/api/inventory/check", "GET", "inventory-svc"),
    ("/api/account/login", "POST", "account-svc"),
    ("/api/checkout", "POST", "checkout-svc"),
    ("/api/bopis/reserve", "POST", "inventory-svc"),
    ("/api/bopis/availability", "GET", "inventory-svc"),
]


def _public_ip(rng: random.Random) -> str:
    return f"{rng.randint(11, 223)}.{rng.randint(0, 255)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}"


def _gen_static(rng: random.Random) -> tuple[str, str, str, int, int]:
    """Returns (method, path, original, status, bytes)."""
    path = rng.choice(_STATIC_PATHS).replace("<hash>", f"{rng.randint(0, 0xFFFFFFFF):08x}")
    return "GET", path, path, 200, rng.randint(800, 80000)


def _gen_browse(rng: random.Random) -> tuple[str, str, str, int, int]:
    base = rng.choice(_BROWSE_PATHS).replace("{n}", str(rng.randint(1000, 9999)))
    if "?" not in base and rng.random() < 0.30:
        original = f"{base}?utm_source={rng.choice(['email', 'social', 'paid'])}"
    else:
        original = base
    status = rng.choices([200, 200, 200, 304, 404], weights=[80, 5, 5, 8, 2], k=1)[0]
    return "GET", base, original, status, rng.randint(2000, 35000)


def _generate_event(rng: random.Random, ts: datetime, stores: list[dict],
                    affected_drift: dict[str, float], write_fn) -> None:
    """Pick a random request type and emit it. Subset of requests are slow/failing
    when they hit affected stores' fulfillment path.

    `affected_drift` maps store_id -> drift_factor (0..1), where 0.0 means just
    activated (no real impact yet) and 1.0 means fully ramped (~48h after wave).
    Stores not in the dict are unaffected.
    """
    load = load_factor(ts)

    # Composition: 70% static, 22% browse, 8% API
    kind = rng.choices(["static", "browse", "api"], weights=[70, 22, 8], k=1)[0]
    lb_ip = rng.choice(_LB_EGRESS_IPS)
    client_ip = _public_ip(rng)
    ua_tuple = rng.choices(_USER_AGENTS, weights=[35, 25, 22, 15, 2, 1], k=1)[0]
    ua_str = ua_tuple[0]
    ua_parsed = ua_tuple[1]
    sport = rng.randint(40000, 60000)

    referrer = "-"
    if rng.random() < 0.6:
        referrer = "https://summitathletics.com/" + rng.choice(["", "cart", "search?q=trail", "c/running"])

    duration_s = 0.0
    upstream = ""

    if kind == "static":
        method, path, original, status, body_bytes = _gen_static(rng)
        duration_s = round(rng.uniform(0.005, 0.080), 3)
    elif kind == "browse":
        method, path, original, status, body_bytes = _gen_browse(rng)
        upstream = "frontend-svc:3000"
        duration_s = round(rng.uniform(0.05, 0.6), 3)
    else:
        # API
        api_path, method, svc = rng.choice(_API_PATHS)
        upstream = f"{svc}:8080"
        body_bytes = rng.randint(200, 4800)
        path = api_path
        original = api_path
        # BOPIS reservation: pick a fulfillment store
        if api_path == "/api/bopis/reserve":
            fulfillment = rng.choice(stores)["store"]
            original = f"{api_path}?store={fulfillment['id']}"
            drift = affected_drift.get(fulfillment["id"], 0.0)
            slow = drift > 0 and rng.random() < load * drift * 0.42
            # Baseline duration drifts UP meaningfully so the success-path p95
            # crosses the latency-degradation KI threshold by aggregate.
            baseline_drift_s = drift * 0.45 * load
            if slow:
                duration_s = round(rng.uniform(2.0, 9.5), 3)
                if duration_s >= 5.0 and rng.random() < 0.30:
                    status = 504
                else:
                    status = 200
            else:
                duration_s = round(rng.gauss(0.18 + baseline_drift_s, 0.06 + 0.18 * drift), 3)
                duration_s = max(0.04, duration_s)
                status = 200
        elif api_path == "/api/checkout":
            ratio_bopis = 0.35
            uses_bopis = rng.random() < ratio_bopis
            if uses_bopis:
                fulfillment = rng.choice(stores)["store"]
                drift = affected_drift.get(fulfillment["id"], 0.0)
            else:
                drift = 0.0
            slow = drift > 0 and rng.random() < load * drift * 0.38
            baseline_drift_s = drift * 0.55 * load if uses_bopis else 0.0
            if slow:
                duration_s = round(rng.uniform(2.5, 11.0), 3)
                if duration_s >= 5.5 and rng.random() < 0.28:
                    status = 504
                else:
                    status = 200
            else:
                duration_s = round(rng.gauss(0.42 + baseline_drift_s, 0.12 + 0.20 * drift), 3)
                duration_s = max(0.05, duration_s)
                status = rng.choices([200, 400, 200], weights=[95, 2, 3], k=1)[0]
        else:
            duration_s = round(abs(rng.gauss(0.12, 0.05)), 3) + 0.02
            status = rng.choices([200, 304, 500], weights=[97, 2, 1], k=1)[0]

    # Format the raw nginx combined-format line
    ts_local = (ts + timedelta(hours=-5)).strftime("%d/%b/%Y:%H:%M:%S")
    referer_field = f'"{referrer}"' if referrer != "-" else '"-"'
    raw = (
        f'{lb_ip} - - [{ts_local} -0500] "{method} {original} HTTP/1.1" {status} {body_bytes} '
        f'{referer_field} "{ua_str}" rt={duration_s} upstream={upstream}'
    )

    doc: dict = {
        "@timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "event": {
            "dataset": "webapp.access",
            "duration": int(duration_s * 1_000_000_000),  # ns
        },
        "message": raw,
        "source": {"ip": lb_ip},
        "network": {"forwarded_ip": client_ip},
        "http": {
            "request": {"method": method, "referrer": referrer if referrer != "-" else None},
            "response": {"status_code": status, "body": {"bytes": body_bytes}},
        },
        "url": {"path": path, "original": original},
        "user_agent": {"original": ua_str},
    }
    if upstream:
        doc["service"] = {"target": {"name": upstream}}
    if ua_parsed:
        doc["user_agent"]["name"] = ua_parsed
        doc["user_agent"]["os"] = {"name": ua_tuple[2], "version": ua_tuple[3]}
    write_fn(doc)


def generate(stores: list[dict], out_path: Path, seed: int = config.SEED) -> int:
    rng = random.Random(seed ^ 0x7EB)

    waves = wave_activations()
    affected_store_ids: set = set()
    for s in stores:
        if s["store"]["subnet"] is None:
            continue
        wave_active = waves.get(store_wave(s["store"]))
        # We'll re-evaluate per minute below; initially seed empty
    # NOTE: affected status is time-dependent. Compute per minute.

    out_path.parent.mkdir(parents=True, exist_ok=True)
    f = out_path.open("w")
    count = [0]

    def write_doc(doc: dict) -> None:
        f.write(json.dumps(doc) + "\n")
        count[0] += 1

    # Aggregate web traffic rate. ~120 req/sec at peak across the whole site
    # (modest for a mid-size retailer).
    minutes = config.WINDOW_HOURS * 60
    for m in range(minutes):
        minute_start = config.WINDOW_START + timedelta(minutes=m)
        load = load_factor(minute_start)
        scl = scale_factor(minute_start)

        # Compute drift factor (0..1) per affected store at this minute.
        # 0 means just activated; 1 means fully ramped (≥48h post-wave).
        affected_drift: dict[str, float] = {}
        for s in stores:
            if s["store"]["subnet"] is None:
                continue
            wave_active = waves.get(store_wave(s["store"]))
            if wave_active is not None and minute_start >= wave_active:
                hrs = (minute_start - wave_active).total_seconds() / 3600
                affected_drift[s["store"]["id"]] = min(1.0, hrs / 48.0)

        # Per-minute aggregate request count: peak ~700/min, off ~80
        per_min_lambda = (80 + 620 * load) * scl
        n_reqs = poisson(rng, per_min_lambda)
        for _ in range(n_reqs):
            ts = minute_start + timedelta(seconds=rng.uniform(0, 60))
            _generate_event(rng, ts, stores, affected_drift, write_doc)

    f.close()
    return count[0]


if __name__ == "__main__":
    from . import cmdb
    stores = list(cmdb.generate(Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"))
    out = Path(config.DATA_DIR) / "webapp-access" / "events.ndjson"
    n = generate(stores, out)
    print(f"wrote {n} web access events to {out}")
