"""Model registry, publishing and the gRPC surface of the inference service (issue #11), with a
real (tiny) XGBoost -> ONNX model: integrity checks, LRU with pinning, TreeSHAP, status codes."""

import json
import shutil
from dataclasses import replace

import grpc
import numpy as np
import pandas as pd
import pytest
import xgboost as xgb

from src.features.quality.drift import build_reference_profile, save_profile
from src.grpc_gen import inference_pb2 as pb
from src.grpc_gen import inference_pb2_grpc as pb_grpc
from src.inference import publish
from src.inference.client import InferenceClient
from src.inference.engine import InferenceEngine
from src.inference.model_store import (
    LocalSource,
    ModelIntegrityError,
    ModelNotFound,
    ModelRepository,
    load_version,
)
from src.inference.rollout import MemoryRolloutStore, RolloutController
from src.inference.server import InferenceServicer
from src.ml.training.xgb_trainer import BASE_PARAMS, MultiHorizonModel
from src.monitoring.reference import ALL_REGIONS
from src.resilience.policies import Guards, default_policies

FEATS = [f"f{i}" for i in range(6)]
HORIZONS = (1, 5, 15)


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    """artifacts/training-like dir with a tiny model + dataset, published as v1 and v2."""
    root = tmp_path_factory.mktemp("ml")
    rng = np.random.default_rng(0)
    n = 2000
    X = rng.normal(size=(n, len(FEATS))).astype("float32")
    df = pd.DataFrame(X, columns=FEATS)
    df["ts"] = pd.date_range("2026-01-01", periods=n, freq="min")
    df["region_id"] = np.where(np.arange(n) % 2, "a", "b")
    model = MultiHorizonModel(features=FEATS)
    for h in HORIZONS:
        y = rng.poisson(np.exp(4 + 0.3 * X[:, 0] + 0.01 * h))
        model.models[h] = xgb.XGBRegressor(
            **BASE_PARAMS, n_estimators=30, max_depth=3, verbosity=0
        ).fit(df[FEATS], y)
    training = root / "training"
    model.save(training / "models")
    df.to_parquet(training / "dataset.parquet")
    save_profile(build_reference_profile(df, FEATS), training / "feature_reference.json")
    reg = root / "models"
    publish.build_version_dir("v1", training, None, reg / "v1")
    shutil.copytree(reg / "v1", reg / "v2")
    m = json.loads((reg / "v2" / "manifest.json").read_text())
    (reg / "v2" / "manifest.json").write_text(json.dumps({**m, "version": "v2"}))
    return reg, training, model, df


def test_published_version_is_complete_and_matches_native_xgboost(registry):
    reg, _, native, df = registry
    d = reg / "v1"
    assert {
        "model.onnx",
        "manifest.json",
        "prediction_reference.json",
        "feature_reference.json",
    } <= {p.name for p in d.iterdir()}
    pred_ref = json.loads((d / "prediction_reference.json").read_text())
    assert {ALL_REGIONS, "a", "b"} <= set(pred_ref)
    m = load_version(d)
    assert m.features == FEATS and m.horizons == list(HORIZONS)
    onnx_out = m.predict(df[FEATS].to_numpy(np.float32)[:200])
    ref = native.predict(df.iloc[:200]).to_numpy()
    assert np.max(np.abs(onnx_out - ref) / np.maximum(ref, 1)) < 1e-3


def test_treeshap_explanation_is_additive_and_matches_the_served_forecast(registry):
    reg, _, _, df = registry
    m = load_version(reg / "v1")
    row = df[FEATS].to_numpy(np.float32)[7]
    e = m.explainer.explain_row(row, 5)
    assert e.horizon == 5 and e.additivity_error() < 1e-4
    assert e.forecast == pytest.approx(float(m.predict(row)[0, 1]), rel=1e-3)
    assert e.top(1)[0].feature == "f0"  # the only feature the target depends on


def test_tampered_model_is_refused(registry, tmp_path):
    reg, *_ = registry
    bad = tmp_path / "v1"
    shutil.copytree(reg / "v1", bad)
    with open(bad / "model.onnx", "ab") as f:
        f.write(b"\0")
    with pytest.raises(ModelIntegrityError):
        load_version(bad)
    with pytest.raises(ModelNotFound):
        LocalSource(tmp_path).fetch("v404")


def test_published_versions_are_immutable(registry):
    reg, training, *_ = registry
    with pytest.raises(SystemExit, match="immutable"):
        publish.main(["--version", "v1", "--training-dir", str(training), "--registry", str(reg)])


def test_repository_is_an_lru_that_never_evicts_routed_versions(registry):
    reg, *_ = registry
    repo = ModelRepository(LocalSource(reg), max_loaded=1)
    assert LocalSource(reg).list_versions() == ["v1", "v2"]
    repo.get("v1")
    repo.get("v2")
    assert [m.version for m in repo.loaded()] == ["v2"]  # cap of 1: v1 evicted
    repo.pin({"v1", "v2"})
    repo.get("v1")
    assert {m.version for m in repo.loaded()} == {"v1", "v2"}  # both routed: exceed the cap
    assert repo.get("v1") is repo.get("v1")  # cached, not reloaded


# ------------------------------------------------------------------------------------ gRPC
@pytest.fixture
async def served(registry):
    reg, _, _, df = registry
    ctl = RolloutController(MemoryRolloutStore())
    ctl.set_champion("v1")
    engine = InferenceEngine(ModelRepository(LocalSource(reg)), ctl, timeout=1.0)
    await engine.warm()
    server = grpc.aio.server()
    pb_grpc.add_InferenceServiceServicer_to_server(InferenceServicer(engine), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    row = dict(zip(FEATS, map(float, df[FEATS].iloc[3]), strict=True))
    yield pb_grpc.InferenceServiceStub(channel), f"127.0.0.1:{port}", row
    await channel.close()
    await server.stop(None)
    await engine.close()


async def test_predict_over_grpc_with_explanation(served):
    stub, target, row = served
    # The production budget (50 ms, x10 with explain) is a latency SLO, not a correctness
    # property: a cold TreeSHAP call late in a long serial test run can exceed it.
    guards = Guards(
        {"ml_inference": replace(default_policies()["ml_inference"], timeout=5.0, retry=None)}
    )
    client = InferenceClient(target, guards=guards)
    r = await client.predict("a", "ride", row, explain=True)
    assert r.model_version == "v1" and r.variant == "champion"
    assert [f.horizon_minutes for f in r.forecasts] == list(HORIZONS)
    assert all(f.lower <= f.demand <= f.upper for f in r.forecasts)
    assert r.contributions and r.contributions[0].feature == "f0" and r.base_demand > 0
    await client.close()


async def test_grpc_status_codes(served):
    stub, _, row = served
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await stub.Predict(pb.PredictRequest(), timeout=2)
    assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    with pytest.raises(grpc.aio.AioRpcError) as e:
        req = pb.PredictRequest(region_id="a", row=pb.FeatureRow(features=row), model_version="v9")
        await stub.Predict(req, timeout=2)
    assert e.value.code() == grpc.StatusCode.UNAVAILABLE  # unknown version: caller falls back
    with pytest.raises(grpc.aio.AioRpcError) as e:
        req = pb.PredictRequest(region_id="a", row=pb.FeatureRow(features=row), bypass_cache=True)
        await stub.Predict(req, timeout=0.0001)
    assert e.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED


async def test_batch_keeps_positions_when_one_row_fails(served):
    stub, _, row = served
    ok = pb.PredictRequest(region_id="a", product_type="p", row=pb.FeatureRow(features=row))
    bad = pb.PredictRequest(region_id="a", row=pb.FeatureRow(features=row), model_version="v9")
    resp = await stub.PredictBatch(pb.PredictBatchRequest(requests=[ok, bad, ok]), timeout=5)
    assert [r.variant for r in resp.responses] == ["champion", "error:ModelNotFound", "champion"]
    assert resp.responses[2].forecasts == resp.responses[0].forecasts  # same vector
    too_many = pb.PredictBatchRequest(requests=[ok] * 513)
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await stub.PredictBatch(too_many, timeout=5)
    assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT


async def test_model_status(served):
    stub, *_ = served
    st = await stub.GetModelStatus(pb.ModelStatusRequest(), timeout=2)
    assert [m.version for m in st.models] == ["v1"] and list(st.models[0].features) == FEATS
    assert st.rollout.champion == "v1" and st.rollout.stage == "idle"
