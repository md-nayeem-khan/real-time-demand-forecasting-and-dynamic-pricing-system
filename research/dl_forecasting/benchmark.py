"""Issue #29 benchmark: seasonal naive vs direct XGBoost vs LSTM vs Transformer, 1-24 h ahead.

    python -m research.dl_forecasting.benchmark [--days 150] [--epochs 30] [--quick]

Writes reports/research/dl_forecasting.json and prints a Markdown summary. Accuracy is on the
untouched test period (last 15 % of time), on the demand scale. Latency is CPU, single process,
measured after warm-up: batch 1 (one region asking for its next day) and batch 256 (a refresher
sweeping every region x product).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import time
from pathlib import Path

import numpy as np

from research.dl_forecasting.data import FUT_FEATURES, HIST_FEATURES, build_dataset, hourly_frame
from research.dl_forecasting.models import DirectXGBoost, SeasonalNaive, xgb_features
from src.ml.validation.metrics import mape, wmape

REPORT_HORIZONS = [1, 3, 6, 12, 24]


def score(ds_split, pred_norm: np.ndarray) -> dict[str, dict[str, float]]:
    y = ds_split.demand(ds_split.y)
    p = ds_split.demand(pred_norm)
    out = {}
    for h in REPORT_HORIZONS:
        if h <= y.shape[1] and np.isfinite(p[:, h - 1]).all():
            out[str(h)] = {
                "wmape": round(wmape(y[:, h - 1], p[:, h - 1]), 4),
                "mape": round(mape(y[:, h - 1], p[:, h - 1]), 4),
            }
    cols = [h - 1 for h in REPORT_HORIZONS if h <= y.shape[1]]
    if np.isfinite(p[:, cols]).all():
        out["mean"] = {
            "wmape": round(float(np.mean([out[str(c + 1)]["wmape"] for c in cols])), 4),
            "mape": round(float(np.mean([out[str(c + 1)]["mape"] for c in cols])), 4),
        }
    return out


def _percentiles(samples: list[float]) -> dict[str, float]:
    a = np.asarray(samples) * 1000
    return {
        "p50_ms": round(float(np.percentile(a, 50)), 3),
        "p99_ms": round(float(np.percentile(a, 99)), 3),
    }


def time_it(fn, runs: int) -> dict[str, float]:
    for _ in range(max(3, runs // 10)):
        fn()
    samples = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - t)
    return _percentiles(samples)


def latency_xgb(model: DirectXGBoost, w, runs: int) -> dict[str, dict]:
    res = {}
    for batch in (1, 256):
        idx = np.arange(batch) % len(w)
        feats = {h: xgb_features(_subset(w, idx), h) for h in model.horizons}
        boosters = {h: m.get_booster() for h, m in model.models.items()}

        def run(feats=feats, boosters=boosters):
            for h, b in boosters.items():
                b.inplace_predict(feats[h])

        res[f"batch_{batch}"] = time_it(run, runs)
    return res


def latency_torch(model, w, runs: int) -> dict[str, dict]:
    import torch

    model.eval()
    res = {}
    for batch in (1, 256):
        idx = np.arange(batch) % len(w)
        th = torch.from_numpy(w.hist[idx])
        tf = torch.from_numpy(w.fut[idx])
        tr = torch.from_numpy(w.region[idx])

        def run(th=th, tf=tf, tr=tr):
            with torch.inference_mode():
                model(th, tf, tr)

        res[f"batch_{batch}"] = time_it(run, runs)
    return res


def _subset(w, idx):
    from research.dl_forecasting.data import Windows

    return Windows(w.hist[idx], w.fut[idx], w.y[idx], w.level[idx], w.region[idx], w.origin[idx])


def run(
    days: int,
    epochs: int,
    seed: int,
    lookback: int = 168,
    horizon: int = 24,
    latency_runs: int = 200,
    xgb_estimators: int = 600,
) -> dict:
    t0 = time.perf_counter()
    frame = hourly_frame(days=days, seed=seed)
    ds = build_dataset(frame, lookback=lookback, horizon=horizon)
    report: dict = {
        "config": {
            "days": days,
            "regions": len(ds.regions),
            "lookback_hours": lookback,
            "horizon_hours": horizon,
            "windows": {"train": len(ds.train), "val": len(ds.val), "test": len(ds.test)},
            "epochs_max": epochs,
            "seed": seed,
        },
        "environment": {
            "python": platform.python_version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
        },
        "models": {},
    }

    naive = SeasonalNaive()
    report["models"][naive.name] = {"test": score(ds.test, naive.predict(ds.test))}

    horizons = [h for h in REPORT_HORIZONS if h <= horizon]
    t = time.perf_counter()
    xg = DirectXGBoost(horizons, n_estimators=xgb_estimators, seed=seed).fit(ds.train, ds.val)
    report["models"][xg.name] = {
        "test": score(ds.test, xg.predict(ds.test)),
        "train_seconds": round(time.perf_counter() - t, 1),
        "size": {"leaves": xg.n_params(), "models": len(horizons)},
        "latency_cpu": latency_xgb(xg, ds.test, latency_runs),
    }

    try:
        import torch
    except ImportError:
        report["models"]["lstm"] = report["models"]["transformer"] = {
            "skipped": "torch not installed (pip install -r requirements-research.txt)"
        }
    else:
        from research.dl_forecasting.models import (
            LSTMForecaster,
            TransformerForecaster,
            n_params,
            predict_network,
            train_network,
        )

        torch.manual_seed(seed)
        report["environment"]["torch"] = torch.__version__
        report["environment"]["torch_threads"] = torch.get_num_threads()
        nh, nf, nr = len(HIST_FEATURES), len(FUT_FEATURES), len(ds.regions)
        nets = [
            LSTMForecaster(nh, nf, horizon, nr),
            TransformerForecaster(nh, nf, horizon, nr, lookback),
        ]
        for net in nets:
            tr = train_network(net, ds.train, ds.val, epochs=epochs, seed=seed)
            report["models"][net.name] = {
                "test": score(ds.test, predict_network(net, ds.test)),
                "train_seconds": round(tr.seconds, 1),
                "epochs": tr.epochs,
                "best_val_l1": round(tr.best_val_l1, 4),
                "size": {"parameters": n_params(net)},
                "latency_cpu": latency_torch(net, ds.test, latency_runs),
            }

    report["duration_seconds"] = round(time.perf_counter() - t0, 1)
    return report


def markdown(report: dict) -> str:
    lines = [
        "| model | " + " | ".join(f"WMAPE {h}h" for h in REPORT_HORIZONS) + " | train s "
        "| CPU p50 b=1 | CPU p50 b=256 |",
        "|---|" + "---|" * (len(REPORT_HORIZONS) + 3),
    ]
    for name, m in report["models"].items():
        if "skipped" in m:
            lines.append(f"| {name} | skipped: {m['skipped']} |")
            continue
        acc = [
            f"{m['test'][str(h)]['wmape']:.1%}" if str(h) in m["test"] else "-"
            for h in REPORT_HORIZONS
        ]
        lat = m.get("latency_cpu", {})
        b1 = lat.get("batch_1", {}).get("p50_ms")
        b256 = lat.get("batch_256", {}).get("p50_ms")
        lines.append(
            f"| {name} | "
            + " | ".join(acc)
            + f" | {m.get('train_seconds', '-')} | {f'{b1} ms' if b1 is not None else '-'}"
            + f" | {f'{b256} ms' if b256 is not None else '-'} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--days", type=int, default=150)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--quick", action="store_true", help="tiny smoke run")
    ap.add_argument("--out", default="reports/research/dl_forecasting.json")
    a = ap.parse_args(argv)
    if a.quick:
        rep = run(days=24, epochs=1, seed=a.seed, latency_runs=10, xgb_estimators=30)
    else:
        rep = run(days=a.days, epochs=a.epochs, seed=a.seed)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    print(markdown(rep))
    print(f"\nreport: {out}  ({rep['duration_seconds']} s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
