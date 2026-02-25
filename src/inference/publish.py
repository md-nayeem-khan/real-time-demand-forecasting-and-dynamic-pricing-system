"""Publish a trained + optimised model as an immutable registry version.

    python -m src.inference.publish --version v1                      # -> artifacts/models/v1
    python -m src.inference.publish --version v2 --registry s3://models/demand-forecaster
    python -m src.inference.publish --version v1 --set-champion       # also bootstrap the rollout

Inputs: ``artifacts/training/models`` (native XGBoost, for TreeSHAP) and the ONNX export of
issue #10 (``artifacts/onnx/model_fp32.onnx``; produced on the fly when missing). Output: the
layout documented in ``model_store.py``. Refuses to overwrite an existing version.
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from src.inference.model_store import Manifest, sha256_file


def build_version_dir(
    version: str, training_dir: Path, onnx_path: Path | None, out: Path
) -> Manifest:
    models = training_dir / "models"
    meta = json.loads((models / "metadata.json").read_text("utf-8"))
    if onnx_path is None or not onnx_path.exists():
        from src.ml.optimization.onnx_export import export_all
        from src.ml.training.xgb_trainer import MultiHorizonModel

        tmp = Path(tempfile.mkdtemp(prefix="onnx-"))
        export_all(MultiHorizonModel.load(models), tmp, make_fp16=False)
        onnx_path = tmp / "model_fp32.onnx"
    out.mkdir(parents=True, exist_ok=False)
    shutil.copy2(onnx_path, out / "model.onnx")
    native = out / "native"
    native.mkdir()
    for f in models.iterdir():
        if f.suffix in (".ubj", ".json"):
            shutil.copy2(f, native / f.name)
    report = training_dir / "training_report.json"
    run_id = None
    if report.exists():
        run_id = json.loads(report.read_text("utf-8")).get("mlflow_run_id")
    manifest = Manifest(
        version=version,
        features=meta["features"],
        horizons=[int(h) for h in meta["horizons"]],
        sha256=sha256_file(out / "model.onnx"),
        val_mape={int(h): float(r["val_mape"]) for h, r in meta.get("results", {}).items()},
        created_at=datetime.now(UTC).isoformat(),
        source_run_id=run_id,
    )
    # Drift references for the model monitor (issue #12). They need the loadable version, so they
    # follow the manifest here; S3 uploads still send the manifest last (see upload()).
    from src.inference.model_store import load_version
    from src.monitoring.reference import write_references

    (out / "manifest.json").write_text(json.dumps(manifest.to_dict(), indent=2), "utf-8")
    write_references(out, training_dir, load_version(out))
    return manifest


def upload(local: Path, uri: str, version: str) -> None:
    from botocore.exceptions import ClientError

    from src.inference.model_store import S3Source

    src = S3Source(uri, "/tmp/unused")
    key = src._key(version, "manifest.json")
    try:
        src.client.head_object(Bucket=src.bucket, Key=key)
        raise SystemExit(f"{uri}/{version} already exists: model versions are immutable")
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
            raise
    for f in sorted(local.rglob("*")):
        if f.is_file() and f.name != "manifest.json":
            src.client.upload_file(
                str(f), src.bucket, src._key(version, f.relative_to(local).as_posix())
            )
    # manifest last: its presence marks the version complete for readers
    src.client.upload_file(str(local / "manifest.json"), src.bucket, key)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--version", required=True)
    ap.add_argument("--training-dir", default="artifacts/training")
    ap.add_argument("--onnx", default="artifacts/onnx/model_fp32.onnx")
    ap.add_argument(
        "--registry", default="artifacts/models", help="local dir or s3://bucket/prefix"
    )
    ap.add_argument("--set-champion", action="store_true", help="local file rollout store only")
    ap.add_argument("--start-canary", action="store_true", help="local file rollout store only")
    a = ap.parse_args(argv)

    if a.registry.startswith("s3://"):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / a.version
            m = build_version_dir(a.version, Path(a.training_dir), Path(a.onnx), local)
            upload(local, a.registry, a.version)
    else:
        target = Path(a.registry) / a.version
        if target.exists():
            raise SystemExit(f"{target} already exists: model versions are immutable")
        m = build_version_dir(a.version, Path(a.training_dir), Path(a.onnx), target)
    print(json.dumps({"published": a.version, "registry": a.registry, "sha256": m.sha256[:16]}))

    if a.set_champion or a.start_canary:
        from src.inference.rollout import FileRolloutStore, RolloutController

        ctl = RolloutController(FileRolloutStore(Path("artifacts/models/rollout.json")))
        if a.set_champion:
            ctl.set_champion(a.version, "published with --set-champion", "publish-cli")
        else:
            ctl.start_canary(a.version, "published with --start-canary", "publish-cli")
        print(json.dumps({"champion": ctl.state.champion, "canary": ctl.state.canary}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
