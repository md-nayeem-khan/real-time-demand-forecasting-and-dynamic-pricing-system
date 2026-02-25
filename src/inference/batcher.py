"""Dynamic micro-batching for ONNX inference (issue #11).

Concurrent requests are queued and run as ONE ``session.run`` of up to ``max_batch`` rows, or
whatever arrived within ``max_wait`` of the first row -- whichever comes first. Issue #10 measured
that a batch of 32 costs barely more than a batch of 1 (tree ensembles are memory-bound), so under
load throughput rises ~10-20x while a lone request waits at most ``max_wait`` (2 ms by default).

Where the batch runs: inline on the event loop by default. A batch of the demand model takes
1-2 ms, less than a hop to a worker thread, and a 200-request burst measured 200/200 inline vs
up to 69 timeouts with the hop. ``offload=True`` (INFERENCE_OFFLOAD_THREAD) moves it to a thread
(ORT releases the GIL) for models large enough that blocking the loop would cost more.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from src.common import metrics


@dataclass
class _Item:
    row: np.ndarray
    future: asyncio.Future


class MicroBatcher:
    def __init__(
        self,
        run: Callable[[np.ndarray], np.ndarray],
        *,
        max_batch: int = 32,
        max_wait: float = 0.002,
        label: str = "model",
        max_queue: int = 10_000,
        offload: bool = True,
    ):
        if max_batch < 1 or max_wait < 0:
            raise ValueError("max_batch >= 1 and max_wait >= 0 required")
        self._run = run
        self.offload = offload
        self.max_batch = max_batch
        self.max_wait = max_wait
        self.label = label
        self._queue: asyncio.Queue[_Item] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task | None = None
        self.batches_run = 0
        self.rows_run = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(
                self._loop(), name=f"batcher-{self.label}"
            )

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        while not self._queue.empty():  # fail anything still queued instead of hanging callers
            item = self._queue.get_nowait()
            if not item.future.done():
                item.future.set_exception(RuntimeError("batcher stopped"))

    async def submit(self, row: np.ndarray) -> np.ndarray:
        """Returns the model output row for ``row`` (shape [H])."""
        self.start()
        fut = asyncio.get_running_loop().create_future()
        try:
            self._queue.put_nowait(_Item(row, fut))
        except asyncio.QueueFull as exc:  # back-pressure: shed instead of queueing forever
            raise RuntimeError("inference queue full") from exc
        return await fut

    def _drain(self, items: list[_Item]) -> None:
        while len(items) < self.max_batch and not self._queue.empty():
            items.append(self._queue.get_nowait())

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            items = [await self._queue.get()]
            self._drain(items)  # under load the batch fills from the backlog with no waiting
            deadline = loop.time() + self.max_wait
            while len(items) < self.max_batch:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:  # light load: linger up to max_wait for company, then go
                    items.append(await asyncio.wait_for(self._queue.get(), remaining))
                except TimeoutError:
                    break
                self._drain(items)
            live = [it for it in items if not it.future.cancelled()]  # caller timed out already
            if not live:
                continue
            X = np.stack([it.row for it in live]).astype(np.float32, copy=False)
            started = time.perf_counter()
            try:
                # Offload to a worker thread (ORT releases the GIL) so the loop keeps accepting
                # requests; inline is cheaper where the thread hop costs more than the model.
                out = await asyncio.to_thread(self._run, X) if self.offload else self._run(X)
            except Exception as exc:  # noqa: BLE001 -- surfaced to every caller of the batch
                for it in live:
                    if not it.future.done():
                        it.future.set_exception(exc)
                continue
            # Pure model time for the whole batch (all horizons in one ONNX call); the request
            # histogram ml_inference_request_duration_seconds adds queueing + batching wait.
            metrics.INFERENCE_LATENCY.labels(self.label, "all").observe(
                time.perf_counter() - started
            )
            self.batches_run += 1
            self.rows_run += len(live)
            metrics.INFERENCE_BATCH_SIZE.labels(self.label).observe(len(live))
            for i, it in enumerate(live):
                if not it.future.done():
                    it.future.set_result(out[i])
