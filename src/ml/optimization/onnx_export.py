"""XGBoost -> ONNX: per-horizon conversion, one fused all-horizons graph, FP16 variant, parity checks.

The fused graph takes ``input [N, F]`` and returns ``forecast [N, H]`` (one column per horizon), so the
Forecast Refresher gets every horizon from a single ``session.run`` -- one kernel launch / one
Python->C++ crossing instead of H of them.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import onnx
import onnxmltools
from onnx import TensorProto, compose, helper
from onnxmltools.convert.common.data_types import FloatTensorType

from src.ml.training.xgb_trainer import MultiHorizonModel

OPSET = 15
INPUT = "input"
OUTPUT = "forecast"


def convert_horizon(model, n_features: int) -> onnx.ModelProto:
    booster = model.get_booster()
    original = booster.feature_names
    booster.feature_names = [f"f{i}" for i in range(n_features)]  # onnxmltools requires f0..fN
    try:
        return onnxmltools.convert_xgboost(
            model, initial_types=[(INPUT, FloatTensorType([None, n_features]))], target_opset=OPSET
        )
    finally:
        booster.feature_names = original


def fuse_horizons(models: dict[int, onnx.ModelProto], n_features: int) -> onnx.ModelProto:
    """Merge H single-output graphs into one graph sharing the `input`, concatenating outputs."""
    nodes, initializers, outputs = [], [], []
    for h, m in sorted(models.items()):
        pm = compose.add_prefix(
            m,
            f"h{h}_",
            rename_inputs=False,
            rename_outputs=True,
            rename_nodes=True,
            rename_edges=True,
            rename_initializers=True,
        )
        nodes += list(pm.graph.node)
        initializers += list(pm.graph.initializer)
        outputs.append(pm.graph.output[0].name)
    flat = []
    for o in outputs:  # each is [N,1]
        flat.append(o)
    concat = helper.make_node("Concat", flat, [OUTPUT], axis=1, name="concat_horizons")
    graph = helper.make_graph(
        nodes + [concat],
        "demand_forecaster_all_horizons",
        [helper.make_tensor_value_info(INPUT, TensorProto.FLOAT, [None, n_features])],
        [helper.make_tensor_value_info(OUTPUT, TensorProto.FLOAT, [None, len(models)])],
        initializer=initializers,
    )
    first = next(iter(models.values()))
    fused = helper.make_model(
        graph, opset_imports=list(first.opset_import), producer_name="pricing-system"
    )
    fused.ir_version = first.ir_version
    onnx.checker.check_model(fused)
    return fused


# Ops adjacent to the float32-only TreeEnsembleRegressor must stay float32 too: otherwise the
# converter leaves mixed float/float16 edges and ONNX Runtime refuses to load the graph.
TREE_GRAPH_BLOCK = ["Exp", "Mul", "Concat"]


def to_fp16(model: onnx.ModelProto) -> tuple[onnx.ModelProto | None, dict]:
    """Try an FP16 conversion; return (model or None, info). None => nothing was actually converted.

    TreeEnsembleRegressor (ai.onnx.ml) only exists for float/double, so for a tree model the
    converter has nothing it is allowed to convert -- we detect that instead of shipping a
    'FP16' file that is byte-for-byte the FP32 graph plus extra Cast nodes."""
    from onnxconverter_common import float16
    from onnxconverter_common.float16 import DEFAULT_OP_BLOCK_LIST

    converted = float16.convert_float_to_float16(
        model, keep_io_types=True, op_block_list=list(DEFAULT_OP_BLOCK_LIST) + TREE_GRAPH_BLOCK
    )
    f16 = TensorProto.FLOAT16
    # Only FP16 *weights* are a real conversion. Cast-to-fp16-and-back on an edge is pure cost:
    # it rounds the inputs and adds latency without shrinking or speeding up anything.
    n_init = sum(1 for i in converted.graph.initializer if i.data_type == f16)
    spurious = sum(1 for v in converted.graph.value_info if v.type.tensor_type.elem_type == f16)
    info = {"converted_initializers": n_init, "spurious_fp16_edges": spurious}
    if n_init == 0:
        info.update(
            status="not_applicable",
            reason="every op in a tree-ensemble graph is float32-only on ONNX Runtime CPU",
        )
        return None, info
    info["status"] = "converted"
    return converted, info


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export_all(model: MultiHorizonModel, out_dir: str | Path, make_fp16: bool = True) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    n = len(model.features)
    per_h = {h: convert_horizon(m, n) for h, m in model.models.items()}
    fused = fuse_horizons(per_h, n)
    variants = {"fp32": fused}
    fp16_info: dict = {"status": "skipped"}
    if make_fp16:
        f16, fp16_info = to_fp16(fused)
        if f16 is not None:
            variants["fp16"] = f16
    files = {}
    for name, m in variants.items():
        p = out / f"model_{name}.onnx"
        onnx.save(m, p)
        files[name] = {"path": str(p), "bytes": p.stat().st_size, "sha256": _sha(p)}
    manifest = {
        "features": model.features,
        "horizons": model.horizons,
        "input": INPUT,
        "output": OUTPUT,
        "output_columns": [f"h{h}" for h in model.horizons],
        "opset": OPSET,
        "objective": "count:poisson",
        "files": files,
        "fp16": fp16_info,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def make_session(path: str | Path, intra_threads: int = 1):
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    # Tiny tree models: threading overhead costs more than it saves, and 1 thread keeps tail latency flat.
    so.intra_op_num_threads = intra_threads
    so.inter_op_num_threads = 1
    so.log_severity_level = 3
    return ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])


def parity(session, model: MultiHorizonModel, X: np.ndarray) -> dict:
    """ONNX vs native XGBoost on the same rows (including NaN rows -- the model's missing-value paths)."""
    import pandas as pd

    native = model.predict(pd.DataFrame(X, columns=model.features)).to_numpy()
    got = session.run([OUTPUT], {INPUT: X.astype("float32")})[0]
    rel = np.abs(got - native) / np.maximum(np.abs(native), 1.0)
    return {
        "rows": int(len(X)),
        "rows_with_nan": int(np.isnan(X).any(axis=1).sum()),
        "max_rel_diff": float(rel.max()),
        "mean_rel_diff": float(rel.mean()),
        "p99_rel_diff": float(np.quantile(rel, 0.99)),
    }
