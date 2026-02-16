"""Convert, verify and benchmark the trained models.

    python -m src.ml.optimization.run --artifact-dir artifacts/training --out artifacts/onnx [--upload]

1. export per-horizon ONNX, fuse into one all-horizons graph, build an FP16 variant
2. parity vs native XGBoost on real test rows (incl. NaN rows) -- accuracy must be preserved
3. end-to-end MAPE with the ONNX session vs XGBoost (the metric that matters, not just tensor diffs)
4. latency sweep over batch sizes; verdict vs P99 < 10 ms
5. pick the variant to deploy (fastest that stays faithful) and write optimization_report.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from src.ml.optimization import benchmark, onnx_export
from src.ml.training.xgb_trainer import MultiHorizonModel
from src.ml.validation.metrics import mape
from src.ml.validation.run import load_dataset, split_by_boundaries

PARITY_MAX_REL = 1e-3  # ONNX must reproduce XGBoost to 0.1% (fp32 rounding is ~1e-6)
FP16_MAX_MAPE_DELTA = 0.001  # <= 0.1 percentage point of MAPE


def run(
    artifact_dir: Path,
    out_dir: Path,
    iterations: int = 1500,
    upload: bool = False,
    version: str | None = None,
) -> dict:
    model = MultiHorizonModel.load(artifact_dir / "models")
    df, boundaries = load_dataset(artifact_dir)
    _, _, test = split_by_boundaries(df, boundaries)
    X = test[model.features].astype("float32").to_numpy()

    manifest = onnx_export.export_all(model, out_dir)
    variants, sweeps = {}, {}
    native_mape = {
        h: mape(test[f"y_h{h}"].to_numpy(), model.predict(test)[f"h{h}"].to_numpy())
        for h in model.horizons
    }

    for name, meta in manifest["files"].items():
        sess = onnx_export.make_session(meta["path"])
        par = onnx_export.parity(sess, model, X[: min(len(X), 20000)])
        out = sess.run([onnx_export.OUTPUT], {onnx_export.INPUT: X})[0]
        mape_onnx = {
            h: mape(test[f"y_h{h}"].to_numpy(), np.maximum(out[:, i], 0.0))
            for i, h in enumerate(model.horizons)
        }
        delta = max(abs(mape_onnx[h] - native_mape[h]) for h in model.horizons)
        sweep = benchmark.sweep_batches(sess, X, iterations=iterations)
        b1 = next(s for s in sweep if s.batch == 1)
        # fp32 must match to rounding; fp16 is allowed a tiny MAPE delta (it has no parity requirement on raw tensors)
        parity_ok = (
            (par["p99_rel_diff"] <= PARITY_MAX_REL and delta <= 1e-4)
            if name == "fp32"
            else (delta <= FP16_MAX_MAPE_DELTA)
        )
        variants[name] = {
            "parity": par,
            "mape_onnx": mape_onnx,
            "mape_delta_max": delta,
            "parity_ok": parity_ok,
            "p99_ms": b1.p99_ms,
            "bytes": meta["bytes"],
        }
        sweeps[name] = [s.as_dict() for s in sweep]

    chosen = benchmark.pick_variant(variants)
    best = benchmark.best_batch(
        [benchmark.LatencyStats(**{k: v for k, v in s.items()}) for s in sweeps[chosen]]
    )
    report = {
        "native_mape": native_mape,
        "variants": variants,
        "latency_sweeps": sweeps,
        "chosen_variant": chosen,
        "p99_budget_ms": benchmark.P99_BUDGET_MS,
        "p99_batch1_ms": variants[chosen]["p99_ms"],
        "meets_p99_budget": variants[chosen]["p99_ms"] < benchmark.P99_BUDGET_MS,
        "recommended_batch": best.batch if best else None,
        "fp16": manifest["fp16"],
        "model_version": version,
    }
    (out_dir / "optimization_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )

    if upload:
        upload_artifacts(out_dir, chosen, version or "dev")
    return report


def upload_artifacts(out_dir: Path, variant: str, version: str) -> str:
    """Immutable, versioned layout: s3://models/demand-forecaster/<version>/model.onnx (never overwritten)."""
    import boto3
    from botocore.exceptions import ClientError

    from src.common.config import get_settings

    s = get_settings()
    c = boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint_url,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        region_name=s.s3_region,
    )
    prefix = f"demand-forecaster/{version}"
    try:
        c.head_object(Bucket="models", Key=f"{prefix}/model.onnx")
        raise RuntimeError(f"s3://models/{prefix} already exists: model versions are immutable")
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
            raise
    c.upload_file(str(out_dir / f"model_{variant}.onnx"), "models", f"{prefix}/model.onnx")
    c.upload_file(str(out_dir / "manifest.json"), "models", f"{prefix}/manifest.json")
    return f"s3://models/{prefix}/model.onnx"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--artifact-dir", default="artifacts/training")
    ap.add_argument("--out", default="artifacts/onnx")
    ap.add_argument("--iterations", type=int, default=1500)
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--version")
    a = ap.parse_args(argv)
    Path(a.out).mkdir(parents=True, exist_ok=True)
    rep = run(Path(a.artifact_dir), Path(a.out), a.iterations, a.upload, a.version)
    print(
        json.dumps(
            {
                k: rep[k]
                for k in (
                    "chosen_variant",
                    "p99_batch1_ms",
                    "meets_p99_budget",
                    "recommended_batch",
                    "native_mape",
                )
            },
            indent=2,
            default=str,
        )
    )
    return 0 if rep["meets_p99_budget"] else 5


if __name__ == "__main__":
    raise SystemExit(main())
