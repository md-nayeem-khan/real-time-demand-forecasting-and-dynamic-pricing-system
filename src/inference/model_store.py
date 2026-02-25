"""Model artifacts: fetch from the registry (local dir or S3), verify, load into ONNX Runtime.

Immutable version layout (written by ``python -m src.inference.publish``)::

    <root>/<version>/model.onnx      fused all-horizons graph (input [N,F] -> forecast [N,H])
    <root>/<version>/manifest.json   features (column order), horizons, sha256, validation MAPE
    <root>/<version>/native/         XGBoost boosters (.ubj) -- TreeSHAP explanations only

``<root>`` is ``s3://models/demand-forecaster`` in every real environment (MinIO locally) or a
local directory for development. A version is NEVER overwritten (publish refuses), so a version
string identifies exact bytes; the manifest's sha256 is checked on load, and a mismatch refuses to
serve rather than serving an artifact nobody validated.

The repository keeps up to ``max_loaded`` versions warm (LRU): champion + canary + one previous
for instant rollback (docs/architecture/data-flow.md: "LRU cache: 3 recent versions").
"""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import numpy as np

from src.common import metrics
from src.common.logging import get_logger

log = get_logger(__name__)
INPUT, OUTPUT = "input", "forecast"


class ModelNotFound(LookupError):
    pass


class ModelIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Manifest:
    version: str
    features: list[str]
    horizons: list[int]
    sha256: str
    val_mape: dict[int, float] = field(default_factory=dict)
    created_at: str = ""
    source_run_id: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> Manifest:
        return cls(
            version=str(d["version"]),
            features=list(d["features"]),
            horizons=[int(h) for h in d["horizons"]],
            sha256=d["sha256"],
            val_mape={int(k): float(v) for k, v in (d.get("val_mape") or {}).items()},
            created_at=d.get("created_at", ""),
            source_run_id=d.get("source_run_id"),
        )

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "features": self.features,
            "horizons": self.horizons,
            "sha256": self.sha256,
            "val_mape": {str(k): v for k, v in self.val_mape.items()},
            "created_at": self.created_at,
            "source_run_id": self.source_run_id,
            "input": INPUT,
            "output": OUTPUT,
        }


class ArtifactSource(Protocol):
    def fetch(self, version: str) -> Path:
        """Return a local directory holding the version's files (download if remote)."""

    def list_versions(self) -> list[str]: ...


class LocalSource:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def fetch(self, version: str) -> Path:
        d = self.root / version
        if not (d / "manifest.json").exists():
            raise ModelNotFound(f"model version {version!r} not found under {self.root}")
        return d

    def list_versions(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.name for p in self.root.iterdir() if (p / "manifest.json").exists())


class S3Source:
    """s3://bucket/prefix/<version>/... downloaded once into ``cache_dir`` (immutable => cacheable)."""

    def __init__(self, uri: str, cache_dir: str | Path, client=None):
        if not uri.startswith("s3://"):
            raise ValueError("S3Source needs an s3:// uri")
        bucket, _, prefix = uri[5:].partition("/")
        self.bucket, self.prefix = bucket, prefix.strip("/")
        self.cache = Path(cache_dir)
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3

            from src.common.config import get_settings

            s = get_settings()
            self._client = boto3.client(
                "s3",
                endpoint_url=s.s3_endpoint_url,
                aws_access_key_id=s.s3_access_key,
                aws_secret_access_key=s.s3_secret_key,
                region_name=s.s3_region,
            )
        return self._client

    def _key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)

    def fetch(self, version: str) -> Path:
        dest = self.cache / version
        if (dest / ".complete").exists():
            return dest
        tmp = self.cache / f".{version}.partial"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        paginator = self.client.get_paginator("list_objects_v2")
        n = 0
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self._key(version) + "/"):
            for obj in page.get("Contents", []):
                rel = obj["Key"][len(self._key(version)) + 1 :]
                target = tmp / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                self.client.download_file(self.bucket, obj["Key"], str(target))
                n += 1
        if n == 0 or not (tmp / "manifest.json").exists():
            shutil.rmtree(tmp, ignore_errors=True)
            raise ModelNotFound(f"s3://{self.bucket}/{self._key(version)} has no manifest.json")
        (tmp / ".complete").touch()
        shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
        return dest

    def list_versions(self) -> list[str]:
        resp = self.client.list_objects_v2(
            Bucket=self.bucket, Prefix=self._key() + "/" if self.prefix else "", Delimiter="/"
        )
        return sorted(
            p["Prefix"].rstrip("/").rsplit("/", 1)[-1] for p in resp.get("CommonPrefixes", [])
        )


def source_from_uri(uri: str, cache_dir: str | Path = "/tmp/models") -> ArtifactSource:
    return S3Source(uri, cache_dir) if uri.startswith("s3://") else LocalSource(uri)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class LoadedModel:
    """One immutable model version, ready to run. ``predict`` is thread-safe (ORT sessions are)."""

    def __init__(self, manifest: Manifest, session, directory: Path, explainer=None):
        self.manifest = manifest
        self.version = manifest.version
        self.features = manifest.features
        self.horizons = manifest.horizons
        self.session = session
        self.directory = directory
        self.loaded_at = datetime.now(UTC)
        self._index = {f: i for i, f in enumerate(self.features)}
        self._explainer = explainer
        self._explainer_lock = threading.Lock()
        self._explainer_loaded = explainer is not None

    def vectorize(self, features: dict[str, float | None]) -> np.ndarray:
        """Name -> column mapping; missing / None / non-finite => NaN (the model's missing branch)."""
        nan = float("nan")
        get = features.get
        try:  # fast path: one C-level conversion of a list built by a comprehension
            return np.array(
                [nan if (v := get(f)) is None else v for f in self.features], dtype=np.float32
            )
        except (TypeError, ValueError):
            pass
        row = np.full(len(self.features), np.nan, dtype=np.float32)
        for i, f in enumerate(self.features):
            try:
                row[i] = float(features[f])
            except (KeyError, TypeError, ValueError):
                continue  # junk value => missing, never a crash
        return row

    def predict(self, X: np.ndarray) -> np.ndarray:
        X = np.ascontiguousarray(X, dtype=np.float32)
        if X.ndim == 1:
            X = X[None, :]
        out = self.session.run([OUTPUT], {INPUT: X})[0]
        return np.maximum(out, 0.0)

    @property
    def explainer(self):
        """Lazily loaded TreeSHAP explainer (native boosters); None when the version has none."""
        if not self._explainer_loaded:
            with self._explainer_lock:
                if not self._explainer_loaded:
                    from src.inference.shap import TreeShapExplainer

                    native = self.directory / "native"
                    self._explainer = (
                        TreeShapExplainer.load(native, self.features)
                        if (native / "metadata.json").exists()
                        else None
                    )
                    self._explainer_loaded = True
        return self._explainer


def make_session(path: Path):
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.intra_op_num_threads = 1  # tiny tree models: threads cost more than they save (issue #10)
    so.inter_op_num_threads = 1
    so.log_severity_level = 3
    return ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])


def load_version(directory: Path, verify: bool = True) -> LoadedModel:
    manifest = Manifest.from_dict(json.loads((directory / "manifest.json").read_text("utf-8")))
    onnx_path = directory / "model.onnx"
    if verify:
        got = sha256_file(onnx_path)
        if got != manifest.sha256:
            raise ModelIntegrityError(
                f"{manifest.version}: model.onnx sha256 {got[:12]} != manifest {manifest.sha256[:12]}"
            )
    model = LoadedModel(manifest, make_session(onnx_path), directory)
    # Warm-up: ORT allocates and optimises lazily on the first runs; pay that before traffic does.
    warm = np.zeros((1, len(manifest.features)), dtype=np.float32)
    for _ in range(3):
        model.predict(warm)
    return model


class ModelRepository:
    """LRU of loaded versions. ``get`` blocks while loading: call it from a worker thread."""

    def __init__(self, source: ArtifactSource, max_loaded: int = 3, verify: bool = True):
        self.source = source
        self.max_loaded = max(1, max_loaded)
        self.verify = verify
        self._models: OrderedDict[str, LoadedModel] = OrderedDict()
        self._lock = threading.RLock()
        self._loading: dict[str, threading.Lock] = {}
        self._pinned: set[str] = set()

    def pin(self, versions: set[str]) -> None:
        """Versions the rollout currently routes to: never evicted."""
        with self._lock:
            self._pinned = {v for v in versions if v}

    def get(self, version: str) -> LoadedModel:
        with self._lock:
            m = self._models.get(version)
            if m is not None:
                self._models.move_to_end(version)
                return m
            gate = self._loading.setdefault(version, threading.Lock())
        with gate:  # one loader per version; concurrent callers wait for it
            with self._lock:
                if version in self._models:
                    return self._models[version]
            t0 = time.perf_counter()
            model = load_version(self.source.fetch(version), self.verify)
            with self._lock:
                self._models[version] = model
                self._evict()
                self._loading.pop(version, None)
            metrics.MODEL_LOADED.labels(version).set(1)
            log.info(
                "model_loaded",
                model_version=version,
                features=len(model.features),
                horizons=model.horizons,
                seconds=round(time.perf_counter() - t0, 3),
            )
            return model

    def _evict(self) -> None:
        while len(self._models) > self.max_loaded:
            victim = next((v for v in self._models if v not in self._pinned), None)
            if victim is None:
                return  # everything is pinned: exceed the cap rather than drop a routed version
            self._models.pop(victim)
            metrics.MODEL_LOADED.labels(victim).set(0)
            log.info("model_evicted", model_version=victim)

    def loaded(self) -> list[LoadedModel]:
        with self._lock:
            return list(self._models.values())

    def is_loaded(self, version: str) -> bool:
        with self._lock:
            return version in self._models
