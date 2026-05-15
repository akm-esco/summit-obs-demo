"""Orchestrator: runs all generators in order and prints a summary.

Usage:
    python -m generator.main           # full run
    python -m generator.main --scale 0.1   # 10% volumes for fast dev iteration
    python -m generator.main --only firewall pos-terminal  # subset
"""
import argparse
import json
import shutil
import time
from pathlib import Path

from . import config


PHASES = [
    "cmdb", "change-events", "runbooks",
    "firewall", "pos-terminal", "pos-transactions",
    "webapp-access", "apm",
]


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def _dir_size(p: Path) -> int:
    if not p.exists():
        return 0
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scale", type=float, default=None,
                        help="override SCALE in config (1.0 = full). Smaller = faster, less data.")
    parser.add_argument("--only", nargs="*", choices=PHASES,
                        help="run only these phases (default: all)")
    parser.add_argument("--clean", action="store_true",
                        help="remove data/ before running")
    args = parser.parse_args()

    if args.scale is not None:
        config.SCALE = args.scale
        print(f"SCALE override: {config.SCALE}")

    data_root = Path(config.DATA_DIR)
    if args.clean and data_root.exists():
        print(f"removing {data_root}")
        shutil.rmtree(data_root)

    requested = set(args.only) if args.only else set(PHASES)

    summary = {}
    started = time.time()

    # 1. CMDB (every other phase joins against this)
    from . import cmdb
    cmdb_path = data_root / "cmdb" / "stores.ndjson"
    if "cmdb" in requested:
        t0 = time.time()
        stores = list(cmdb.generate(cmdb_path))
        summary["cmdb"] = (len(stores), time.time() - t0)
    else:
        # Re-load for downstream generators
        if not cmdb_path.exists():
            stores = list(cmdb.generate(cmdb_path))
        else:
            stores = [{"store": json.loads(l)["store"]} for l in cmdb_path.open()]
            # Restore the internal `wave` annotation cmdb adds for downstream consumers
            # (cmdb returns the full record with `wave`, but the file only has `store`)
            for s in stores:
                fw = s["store"]["firewall_node"]
                s["wave"] = int(fw.split("-")[-1])

    if "change-events" in requested or "runbooks" in requested:
        from . import knowledge
        if "change-events" in requested:
            t0 = time.time()
            n = knowledge.generate_change_events(data_root / "change-events" / "changes.ndjson")
            summary["change-events"] = (n, time.time() - t0)
        if "runbooks" in requested:
            t0 = time.time()
            n = knowledge.generate_runbooks(data_root / "runbooks" / "runbooks.ndjson")
            summary["runbooks"] = (n, time.time() - t0)

    if "firewall" in requested:
        from . import firewall
        t0 = time.time()
        out = data_root / "gcs-staging" / "firewall"
        if out.exists():
            shutil.rmtree(out)
        counts = firewall.generate(stores, out)
        summary["firewall"] = (sum(counts.values()), time.time() - t0)

    if "pos-terminal" in requested:
        from . import pos_terminal
        t0 = time.time()
        n = pos_terminal.generate(stores, data_root / "pos-terminal" / "events.ndjson")
        summary["pos-terminal"] = (n, time.time() - t0)

    if "pos-transactions" in requested:
        from . import pos_transactions
        t0 = time.time()
        n = pos_transactions.generate(stores, data_root / "pos-transactions" / "events.ndjson")
        summary["pos-transactions"] = (n, time.time() - t0)

    if "webapp-access" in requested:
        from . import webapp_access
        t0 = time.time()
        n = webapp_access.generate(stores, data_root / "webapp-access" / "events.ndjson")
        summary["webapp-access"] = (n, time.time() - t0)

    if "apm" in requested:
        from . import apm
        t0 = time.time()
        n = apm.generate(stores, data_root / "apm" / "events.ndjson")
        summary["apm"] = (n, time.time() - t0)

    elapsed = time.time() - started
    print()
    print(f"=== generation summary (total {elapsed:.1f}s) ===")
    print(f"{'phase':<22} {'docs':<14} {'time':<10} {'size on disk':<14}")
    for phase in PHASES:
        if phase not in summary:
            continue
        n, t = summary[phase]
        # Map phase to its on-disk subdir
        subdir_map = {
            "cmdb": "cmdb",
            "change-events": "change-events",
            "runbooks": "runbooks",
            "firewall": "gcs-staging/firewall",
            "pos-terminal": "pos-terminal",
            "pos-transactions": "pos-transactions",
            "webapp-access": "webapp-access",
            "apm": "apm",
        }
        size = _human_size(_dir_size(data_root / subdir_map[phase]))
        print(f"{phase:<22} {n:<14,} {t:<10.2f} {size:<14}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
