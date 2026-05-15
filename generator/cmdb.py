"""Generate the store CMDB.

Produces 120 store records with realistic warts:
- Mixed ID prefixes (STR-, LGS-, plain numeric) reflecting M&A history
- LGS-prefixed terminals on acquired-chain stores
- 2 stores with null subnet (recently opened, cutover not finished)
- One subnet per store, /24, allocated by wave for clean device-group joins
- Per-region timezones
"""
import json
import random
from pathlib import Path

from . import config


def generate(out_path: Path, seed: int = config.SEED) -> list[dict]:
    rng = random.Random(seed ^ 0xC4DB)

    waves = config.WAVES
    assert sum(w["count"] for w in waves) == config.TOTAL_STORES, "wave counts must sum to TOTAL_STORES"

    # Pre-allocate which stores get the LGS prefix (acquired chain) and the legacy numeric prefix.
    # LGS: 12 stores, mostly clustered in wave 5 (regional acquisition), a few in wave 7.
    # Numeric legacy: 8 stores, sprinkled across waves 1-4 (older established markets).
    lgs_quota = {5: 9, 7: 3}
    numeric_quota = {1: 2, 2: 2, 3: 2, 4: 2}
    null_subnet_quota = {7: 2}  # recently-opened residual stores still in network cutover

    stores: list[dict] = []
    next_terminal_seq = 1
    next_lgs_terminal_seq = 1
    next_store_numeric = 4400  # legacy numeric IDs in the 4400s

    for w in waves:
        wave_lgs = lgs_quota.get(w["wave"], 0)
        wave_numeric = numeric_quota.get(w["wave"], 0)
        wave_null = null_subnet_quota.get(w["wave"], 0)
        wave_str = w["count"] - wave_lgs - wave_numeric

        id_kinds = (
            ["LGS"] * wave_lgs
            + ["NUMERIC"] * wave_numeric
            + ["STR"] * wave_str
        )
        rng.shuffle(id_kinds)

        # Decide which positions get null subnets
        null_positions = set(rng.sample(range(w["count"]), wave_null)) if wave_null else set()

        for idx, id_kind in enumerate(id_kinds):
            # Region: most stores follow the wave's region, residual wave is mixed.
            if w["region"] == "mixed":
                region = rng.choice(config.REGIONS)
            else:
                region = w["region"]

            # Store ID
            if id_kind == "LGS":
                store_id = f"LGS-{rng.randint(1000, 9999):04d}"
            elif id_kind == "NUMERIC":
                store_id = str(next_store_numeric)
                next_store_numeric += 1
            else:
                # STR-XXXX, sequence-ish but with gaps for realism
                store_id = f"STR-{rng.randint(100, 9999):04d}"

            # Terminal count: 4-12, weighted toward 5-7
            terminal_count = rng.choices(
                [4, 5, 6, 7, 8, 9, 10, 11, 12],
                weights=[5, 12, 18, 18, 14, 11, 9, 7, 6],
                k=1,
            )[0]

            # Terminal IDs
            terminal_ids = []
            for _ in range(terminal_count):
                if id_kind == "LGS":
                    terminal_ids.append(f"term-LGS-{next_lgs_terminal_seq:04d}")
                    next_lgs_terminal_seq += 1
                else:
                    terminal_ids.append(f"pos-term-{next_terminal_seq:04d}")
                    next_terminal_seq += 1

            # Subnet
            if idx in null_positions:
                subnet = None
            else:
                # 10.<40+wave>.<store-index-in-wave>.0/24
                octet_b = 40 + w["wave"]
                octet_c = idx
                subnet = f"10.{octet_b}.{octet_c}.0/24"

            # Opened date: stores in wave 7 + null subnet are very new; LGS were
            # acquired at known date; rest are spread over years.
            if subnet is None:
                opened_year = 2026
                opened_month = rng.randint(2, 4)
            elif id_kind == "LGS":
                opened_year = rng.randint(2008, 2018)
                opened_month = rng.randint(1, 12)
            elif id_kind == "NUMERIC":
                opened_year = rng.randint(1998, 2008)
                opened_month = rng.randint(1, 12)
            else:
                opened_year = rng.randint(2010, 2024)
                opened_month = rng.randint(1, 12)

            store = {
                "store": {
                    "id": store_id,
                    "name": f"Summit Athletics #{store_id}",
                    "region": region,
                    "opened_date": f"{opened_year}-{opened_month:02d}-01",
                    "subnet": subnet,
                    "terminal_ids": terminal_ids,
                    "firewall_node": w["firewall"],
                    "device_group": w["device_group"],
                    "timezone": config.REGION_TIMEZONE[region],
                },
                "wave": w["wave"],  # not part of the public CMDB doc but useful for downstream generators
            }
            stores.append(store)

    # Sanity checks
    assert len(stores) == config.TOTAL_STORES
    null_count = sum(1 for s in stores if s["store"]["subnet"] is None)
    assert null_count == 2, f"expected 2 null-subnet stores, got {null_count}"
    lgs_count = sum(1 for s in stores if s["store"]["id"].startswith("LGS-"))
    assert lgs_count == 12, f"expected 12 LGS stores, got {lgs_count}"
    numeric_count = sum(1 for s in stores if s["store"]["id"].isdigit())
    assert numeric_count == 8, f"expected 8 numeric-id stores, got {numeric_count}"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w") as f:
        for s in stores:
            # Strip the internal `wave` field before writing to the CMDB output.
            doc = {"store": s["store"]}
            f.write(json.dumps(doc) + "\n")

    return stores


if __name__ == "__main__":
    out = Path(config.DATA_DIR) / "cmdb" / "stores.ndjson"
    stores = generate(out)
    print(f"wrote {len(stores)} stores to {out}")
