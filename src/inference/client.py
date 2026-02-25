"""Async gRPC client for the inference service, wrapped in the ml_inference resilience guard."""

from __future__ import annotations

from pathlib import Path

import grpc

from src.grpc_gen import inference_pb2 as pb
from src.grpc_gen import inference_pb2_grpc as pb_grpc
from src.resilience.policies import Guards


def channel(target: str, ca_file: str | None = None) -> grpc.aio.Channel:
    opts = [
        ("grpc.keepalive_time_ms", 30_000),
        ("grpc.enable_retries", 0),  # retries are ours (jittered, deadline-aware), not gRPC's
    ]
    if ca_file:
        creds = grpc.ssl_channel_credentials(root_certificates=Path(ca_file).read_bytes())
        return grpc.aio.secure_channel(target, creds, options=opts)
    return grpc.aio.insecure_channel(target, options=opts)


class InferenceClient:
    def __init__(self, target: str, guards: Guards | None = None, ca_file: str | None = None):
        self._channel = channel(target, ca_file)
        self._stub = pb_grpc.InferenceServiceStub(self._channel)
        self._guard = (guards or Guards())["ml_inference"]

    async def predict(
        self,
        region_id: str,
        product_type: str,
        features: dict[str, float],
        *,
        routing_key: str = "",
        explain: bool = False,
        model_version: str = "",
    ) -> pb.PredictResponse:
        req = pb.PredictRequest(
            region_id=region_id,
            product_type=product_type,
            row=pb.FeatureRow(features={k: float(v) for k, v in features.items() if v is not None}),
            routing_key=routing_key,
            explain=explain,
            model_version=model_version,
        )
        # Explanations run native TreeSHAP (~10 ms) on top of inference: background callers only.
        timeout = self._guard.policy.timeout * (10 if explain else 1)

        async def call():
            try:
                return await self._stub.Predict(req, timeout=timeout)
            except grpc.aio.AioRpcError as exc:
                if exc.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                    raise ConnectionError(f"inference {exc.code().name}: {exc.details()}") from exc
                raise

        return await self._guard.call(call, timeout)

    async def status(self) -> pb.ModelStatusResponse:
        return await self._stub.GetModelStatus(pb.ModelStatusRequest(), timeout=2.0)

    async def close(self) -> None:
        await self._channel.close()
