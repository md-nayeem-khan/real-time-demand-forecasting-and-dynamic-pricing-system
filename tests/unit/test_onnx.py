import json

import numpy as np
import onnx
import pandas as pd
import pytest
import xgboost as xgb

from src.ml.optimization import benchmark, onnx_export
from src.ml.optimization.benchmark import LatencyStats
from src.ml.training.xgb_trainer import BASE_PARAMS, MultiHorizonModel

FEATS = [f"feat_{i}" for i in range(12)]


@pytest.fixture(scope="module")
def tiny():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(3000, 12)).astype("float32")
    X[rng.random(X.shape) < 0.05] = np.nan  # exercise XGBoost's missing-value routing
    base = np.exp(5 + 0.3 * np.nan_to_num(X[:, 0]) + 0.2 * np.nan_to_num(X[:, 1]))
    m = MultiHorizonModel(features=FEATS)
    for h in (1, 5, 15):
        y = rng.poisson(base * (1 + 0.01 * h))
        m.models[h] = xgb.XGBRegressor(
            **BASE_PARAMS, n_estimators=40, max_depth=4, verbosity=0
        ).fit(pd.DataFrame(X, columns=FEATS), y)
    return m, X


def test_fused_graph_has_one_input_and_one_column_per_horizon(tiny, tmp_path):
    model, X = tiny
    manifest = onnx_export.export_all(model, tmp_path)
    m = onnx.load(manifest["files"]["fp32"]["path"])
    assert [i.name for i in m.graph.input] == ["input"] and [o.name for o in m.graph.output] == [
        "forecast"
    ]
    sess = onnx_export.make_session(manifest["files"]["fp32"]["path"])
    out = sess.run(["forecast"], {"input": X[:7]})[0]
    assert out.shape == (7, 3) and manifest["output_columns"] == ["h1", "h5", "h15"]
    assert json.loads((tmp_path / "manifest.json").read_text())["features"] == FEATS


def test_onnx_matches_native_xgboost_including_missing_values(tiny, tmp_path):
    model, X = tiny
    manifest = onnx_export.export_all(model, tmp_path, make_fp16=False)
    par = onnx_export.parity(onnx_export.make_session(manifest["files"]["fp32"]["path"]), model, X)
    assert par["rows_with_nan"] > 100
    assert par["max_rel_diff"] < 1e-4, par


def test_fp16_is_attempted_and_honestly_reported_as_not_applicable_for_trees(tiny, tmp_path):
    model, X = tiny
    manifest = onnx_export.export_all(model, tmp_path)
    # Tree ensembles are float32-only in ONNX Runtime: the converter has nothing it may convert.
    assert manifest["fp16"]["status"] == "not_applicable" and "fp16" not in manifest["files"]
    assert "float32-only" in manifest["fp16"]["reason"]
    # ... and the block-list conversion it tried is still a VALID graph that matches fp32 numerically
    fused = onnx.load(manifest["files"]["fp32"]["path"])
    from onnxconverter_common import float16
    from onnxconverter_common.float16 import DEFAULT_OP_BLOCK_LIST

    forced = float16.convert_float_to_float16(
        fused,
        keep_io_types=True,
        op_block_list=list(DEFAULT_OP_BLOCK_LIST) + onnx_export.TREE_GRAPH_BLOCK,
    )
    import onnxruntime as ort

    a = ort.InferenceSession(fused.SerializeToString()).run(None, {"input": X[:300]})[0]
    b = ort.InferenceSession(forced.SerializeToString()).run(None, {"input": X[:300]})[0]
    assert np.max(np.abs(a - b) / np.maximum(a, 1)) < 1e-3


def test_benchmark_reports_sane_percentiles_and_meets_budget_for_tiny_model(tiny, tmp_path):
    model, X = tiny
    manifest = onnx_export.export_all(model, tmp_path, make_fp16=False)
    sess = onnx_export.make_session(manifest["files"]["fp32"]["path"])
    r = benchmark.bench_session(sess, X, batch=1, iterations=300, warmup=30)
    assert 0 < r.p50_ms <= r.p95_ms <= r.p99_ms <= r.max_ms
    # A sanity floor, not the latency budget (that is the nightly benchmark's job): it catches a
    # pathological regression (seconds per row) but survives a CPU-saturated CI host, where this
    # tiny model was measured at ~80 rows/s single-threaded.
    assert r.rows_per_sec > 20
    # A wall-clock comparison: on a contended machine one sweep can be disturbed by a scheduler
    # hiccup, so allow a couple of attempts. If batching NEVER wins, that is a real regression.
    for _ in range(3):
        sweep = benchmark.sweep_batches(sess, X, batches=(1, 8, 32), iterations=100, warmup=10)
        assert [s.batch for s in sweep] == [1, 8, 32]
        if sweep[-1].rows_per_sec > sweep[0].rows_per_sec:  # batching must raise throughput
            break
    else:
        pytest.fail(
            f"batching never raised throughput: {[(s.batch, s.rows_per_sec) for s in sweep]}"
        )


def test_best_batch_respects_budget_and_cap():
    mk = lambda b, p99, rps: LatencyStats(b, 100, 1, 1, p99, p99, 1, rps)  # noqa: E731
    res = [
        mk(1, 2.0, 500),
        mk(8, 4.0, 2000),
        mk(32, 9.0, 3500),
        mk(64, 9.5, 5000),
        mk(16, 12.0, 4000),
    ]
    assert (
        benchmark.best_batch(res, budget_ms=10, max_batch=32).batch == 32
    )  # 64 over cap, 16 over budget
    assert benchmark.best_batch([mk(1, 50.0, 10)], budget_ms=10) is None


def test_pick_variant_prefers_exact_fp32_unless_fp16_is_faster_and_faithful():
    assert (
        benchmark.pick_variant(
            {"fp32": {"p99_ms": 1.0, "parity_ok": True}, "fp16": {"p99_ms": 1.5, "parity_ok": True}}
        )
        == "fp32"
    )
    assert (
        benchmark.pick_variant(
            {"fp32": {"p99_ms": 2.0, "parity_ok": True}, "fp16": {"p99_ms": 1.0, "parity_ok": True}}
        )
        == "fp16"
    )
    assert (
        benchmark.pick_variant(
            {
                "fp32": {"p99_ms": 2.0, "parity_ok": True},
                "fp16": {"p99_ms": 1.0, "parity_ok": False},
            }
        )
        == "fp32"
    )
    with pytest.raises(RuntimeError):
        benchmark.pick_variant({"fp32": {"p99_ms": 1.0, "parity_ok": False}})
