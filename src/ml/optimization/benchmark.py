"""Inference latency benchmark -- target P99 < 10 ms (issue #10, docs NFR).

Methodology (so the number means something):
* warm-up first (ORT lazily allocates / optimises on early calls),
* many iterations on REAL feature rows (not zeros: tree depth taken depends on the data),
* wall-clock per `session.run` call with perf_counter_ns,
* percentiles over all samples -- no outlier trimming; the tail IS the metric,
* single-threaded session = what a pod serving one request at a time sees.
"""

from __future__ import annotations

import gc
import time
from dataclasses import dataclass

import numpy as np

from src.ml.optimization.onnx_export import INPUT, OUTPUT

P99_BUDGET_MS = 10.0


@dataclass
class LatencyStats:
    batch: int
    n: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float
    rows_per_sec: float

    def as_dict(self) -> dict:
        return {k: round(v, 4) if isinstance(v, float) else v for k, v in vars(self).items()}


def bench_session(
    session, X: np.ndarray, batch: int, iterations: int = 1500, warmup: int = 150, seed: int = 0
) -> LatencyStats:
    rng = np.random.default_rng(seed)
    n_rows = len(X)
    X32 = np.ascontiguousarray(X, dtype="float32")
    starts = rng.integers(0, n_rows - batch + 1, size=min(iterations, 400))
    batches = [X32[s : s + batch] for s in starts]
    for i in range(warmup):
        session.run([OUTPUT], {INPUT: batches[i % len(batches)]})
    gc.collect()
    gc.disable()  # a GC pause is not model latency; production services tune/disable gen-2 GC similarly
    lat = np.empty(iterations)
    try:
        for i in range(iterations):
            xb = batches[i % len(batches)]
            t0 = time.perf_counter_ns()
            session.run([OUTPUT], {INPUT: xb})
            lat[i] = (time.perf_counter_ns() - t0) / 1e6
    finally:
        gc.enable()
    return LatencyStats(
        batch,
        iterations,
        float(np.percentile(lat, 50)),
        float(np.percentile(lat, 95)),
        float(np.percentile(lat, 99)),
        float(lat.max()),
        float(lat.mean()),
        float(batch / (lat.mean() / 1000)),
    )


def sweep_batches(
    session, X: np.ndarray, batches=(1, 2, 4, 8, 16, 32, 64), **kw
) -> list[LatencyStats]:
    return [bench_session(session, X, b, **kw) for b in batches if b <= len(X)]


def best_batch(
    results: list[LatencyStats], budget_ms: float = P99_BUDGET_MS, max_batch: int = 32
) -> LatencyStats | None:
    """Largest throughput among batch sizes whose P99 fits the budget (and the documented batch cap)."""
    ok = [r for r in results if r.p99_ms < budget_ms and r.batch <= max_batch]
    return max(ok, key=lambda r: r.rows_per_sec) if ok else None


def pick_variant(variants: dict[str, dict]) -> str:
    """Choose the artifact to deploy: lowest P99 at batch-1 among variants that kept accuracy.
    ``variants[name] = {"p99_ms": float, "parity_ok": bool}``."""
    ok = {k: v for k, v in variants.items() if v["parity_ok"]}
    if not ok:
        raise RuntimeError("no ONNX variant is numerically faithful to the source model")
    return min(ok, key=lambda k: (ok[k]["p99_ms"], k != "fp32"))  # ties -> prefer fp32 (exact)
