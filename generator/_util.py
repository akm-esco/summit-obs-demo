"""Shared utilities used across generators (load curve, tiered scale, poisson)."""
import math
import random
from datetime import datetime

from . import config


def load_factor(ts: datetime) -> float:
    """Aggregate retail load (0..1) at a given UTC timestamp.

    Peak: 14-22 UTC (covers business day across US/CA). Off-peak: 22-04 UTC.
    """
    h = ts.hour + ts.minute / 60.0
    if 14 <= h <= 22:
        return 0.85 + 0.15 * abs(math.sin(math.pi * (h - 14) / 8))
    if h > 22 or h <= 4:
        return 0.08
    return 0.08 + (h - 4) * 0.077


def scale_factor(ts: datetime) -> float:
    """Tiered volume: full in the last 24h relative to T0, 1/4 prior. Plus global SCALE."""
    hours_before_t0 = (config.T0 - ts).total_seconds() / 3600.0
    base = 1.0 if hours_before_t0 <= 24 else 0.25
    return base * config.SCALE


def poisson(rng: random.Random, lam: float) -> int:
    """Knuth's Poisson sampler with a normal approximation for large lambdas."""
    if lam <= 0:
        return 0
    if lam > 30:
        return max(0, int(rng.gauss(lam, math.sqrt(lam))))
    L = math.exp(-lam)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= rng.random()
        if p <= L:
            return k - 1


def wave_activations() -> dict[int, datetime]:
    from datetime import timedelta
    return {
        w["wave"]: config.T0 + timedelta(hours=w["hours_offset"])
        for w in config.WAVES
    }


def store_wave(store: dict) -> int:
    """The wave a store belongs to is implicit in its firewall_node (fw-edge-NN -> wave NN)."""
    return int(store["firewall_node"].split("-")[-1])
