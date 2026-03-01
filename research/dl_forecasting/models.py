"""Forecasters compared in the issue #29 study.

* SeasonalNaive     same hour last week -- the floor every model must beat
* DirectXGBoost     one XGBoost regressor (L1 objective) per reported horizon on lag / calendar
                    features: the production strategy (src/ml/training/xgb_trainer.py) moved to
                    the hourly grain
* LSTMForecaster    2-layer LSTM encoder over the history, MLP decoder conditioned on the future
                    calendar -> all H hours at once (multi-output, no recursion)
* TransformerForecaster
                    encoder-only Transformer over [12 h history patches ; H future query
                    tokens]; the future tokens carry only calendar features and a learned
                    "unknown demand" embedding, and their outputs are the forecast

Both networks predict the level-normalised demand (see data.py) through a softplus, and are
trained with L1 loss, which targets the median and lines up with the WMAPE we report.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np
import xgboost as xgb

from research.dl_forecasting.data import Windows

try:  # torch is a research-only dependency (requirements-research.txt)
    import torch
    from torch import nn
except ImportError:  # pragma: no cover - exercised only where torch is absent
    torch = None
    nn = None


# ------------------------------------------------------------------------------------ baselines
class SeasonalNaive:
    name = "seasonal_naive"

    def predict(self, w: Windows) -> np.ndarray:
        # history[:, L - 168 + h - 1] is the same hour one week before target t0 + h
        lookback = w.hist.shape[1]
        horizon = w.y.shape[1]
        if lookback < 168:
            raise ValueError("seasonal naive needs a lookback of at least 168 hours")
        idx = [lookback - 168 + h for h in range(horizon)]
        return w.hist[:, idx, 0]


def xgb_features(w: Windows, h: int) -> np.ndarray:
    """Features for target hour t0 + h (1-based). Everything is known at t0."""
    y = w.hist[:, :, 0]
    L = y.shape[1]
    cols = [
        y[:, -1],
        y[:, -2],
        y[:, -3],
        y[:, -6:].mean(1),
        y[:, -24:].mean(1),
        y[:, L - 24 + h - 1] if h <= 24 else y[:, -24],  # same hour yesterday
        y[:, L - 168 + h - 1],  # same hour last week
        w.hist[:, -1, 1],  # event score now
        w.hist[:, -6:, 1].mean(1),
        w.hist[:, -1, 2],  # temperature now
        *w.fut[:, h - 1, :].T,  # calendar of the target hour
        w.region.astype("float32"),
    ]
    return np.column_stack(cols).astype("float32")


class DirectXGBoost:
    name = "xgboost_direct"

    def __init__(self, horizons: list[int], n_estimators: int = 600, seed: int = 7):
        self.horizons = horizons
        self.params = dict(
            n_estimators=n_estimators,
            max_depth=6,
            learning_rate=0.05,
            subsample=0.9,
            colsample_bytree=0.8,
            min_child_weight=5.0,
            objective="reg:absoluteerror",
            tree_method="hist",
            early_stopping_rounds=40,
            random_state=seed,
            n_jobs=4,
            verbosity=0,
        )
        self.models: dict[int, xgb.XGBRegressor] = {}

    def fit(self, train: Windows, val: Windows) -> DirectXGBoost:
        for h in self.horizons:
            m = xgb.XGBRegressor(**self.params)
            m.fit(
                xgb_features(train, h),
                train.y[:, h - 1],
                eval_set=[(xgb_features(val, h), val.y[:, h - 1])],
                verbose=False,
            )
            self.models[h] = m
        return self

    def predict(self, w: Windows) -> np.ndarray:
        """[N, H] with NaN for horizons that have no model."""
        out = np.full(w.y.shape, np.nan, dtype="float32")
        for h, m in self.models.items():
            out[:, h - 1] = np.maximum(m.predict(xgb_features(w, h)), 0.0)
        return out

    def n_params(self) -> int:
        """Leaves across all trees: the closest analogue of a parameter count."""
        total = 0
        for m in self.models.values():
            df = m.get_booster().trees_to_dataframe()
            total += int((df["Feature"] == "Leaf").sum())
        return total


# ------------------------------------------------------------------------------------ networks
if torch is not None:

    class LSTMForecaster(nn.Module):
        name = "lstm"

        def __init__(self, n_hist: int, n_fut: int, horizon: int, n_regions: int, hidden=64):
            super().__init__()
            self.region = nn.Embedding(n_regions, 8)
            self.encoder = nn.LSTM(n_hist + 8, hidden, num_layers=2, batch_first=True, dropout=0.1)
            self.decoder = nn.Sequential(
                nn.Linear(hidden + horizon * n_fut + 8, 128),
                nn.GELU(),
                nn.Dropout(0.1),
                nn.Linear(128, horizon),
            )

        def forward(self, hist, fut, region):
            e = self.region(region)
            x = torch.cat([hist, e[:, None, :].expand(-1, hist.shape[1], -1)], dim=-1)
            _, (h, _) = self.encoder(x)
            z = torch.cat([h[-1], fut.flatten(1), e], dim=-1)
            return nn.functional.softplus(self.decoder(z))

    class TransformerForecaster(nn.Module):
        """History is cut into ``patch``-hour patches (PatchTST): 168 h -> 14 tokens instead of
        168, which cuts attention cost ~100x and lets each token see a half-day shape."""

        name = "transformer"

        def __init__(
            self,
            n_hist: int,
            n_fut: int,
            horizon: int,
            n_regions: int,
            lookback: int,
            d_model: int = 64,
            heads: int = 4,
            layers: int = 2,
            patch: int = 12,
        ):
            super().__init__()
            if lookback % patch:
                raise ValueError("lookback must be a multiple of the patch length")
            self.horizon, self.patch = horizon, patch
            self.hist_proj = nn.Linear(n_hist * patch, d_model)
            self.fut_proj = nn.Linear(n_fut, d_model)
            self.unknown = nn.Parameter(torch.zeros(d_model))  # "demand not observed yet"
            self.pos = nn.Parameter(torch.randn(lookback // patch + horizon, d_model) * 0.02)
            self.region = nn.Embedding(n_regions, d_model)
            layer = nn.TransformerEncoderLayer(
                d_model, heads, dim_feedforward=2 * d_model, dropout=0.1, batch_first=True
            )
            self.encoder = nn.TransformerEncoder(layer, layers, enable_nested_tensor=False)
            self.head = nn.Linear(d_model, 1)

        def forward(self, hist, fut, region):
            b, length, f = hist.shape
            patches = hist.reshape(b, length // self.patch, self.patch * f)
            tokens = torch.cat([self.hist_proj(patches), self.fut_proj(fut) + self.unknown], dim=1)
            tokens = tokens + self.pos[None, : tokens.shape[1]] + self.region(region)[:, None, :]
            z = self.encoder(tokens)[:, -self.horizon :]
            return nn.functional.softplus(self.head(z).squeeze(-1))


@dataclass
class TrainResult:
    epochs: int
    best_val_l1: float
    seconds: float


def _tensors(w: Windows):
    return (
        torch.from_numpy(w.hist),
        torch.from_numpy(w.fut),
        torch.from_numpy(w.region),
        torch.from_numpy(w.y),
    )


def train_network(
    model,
    train: Windows,
    val: Windows,
    epochs: int = 30,
    batch_size: int = 256,
    lr: float = 1e-3,
    patience: int = 4,
    seed: int = 7,
) -> TrainResult:
    """AdamW + L1, early stopping on validation L1; restores the best weights."""
    torch.manual_seed(seed)
    gen = torch.Generator().manual_seed(seed)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, factor=0.5, patience=1)
    loss_fn = nn.L1Loss()
    th, tf, tr, ty = _tensors(train)
    vy = torch.from_numpy(val.y)
    best, best_state, bad, t0, ran = float("inf"), None, 0, time.perf_counter(), 0
    for ep in range(1, epochs + 1):
        ran = ep
        model.train()
        perm = torch.randperm(len(ty), generator=gen)
        for i in range(0, len(perm), batch_size):
            b = perm[i : i + batch_size]
            opt.zero_grad()
            loss = loss_fn(model(th[b], tf[b], tr[b]), ty[b])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        val_l1 = loss_fn(predict_network(model, val, as_tensor=True), vy).item()
        sched.step(val_l1)
        if val_l1 < best - 1e-4:
            best, bad = val_l1, 0
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        else:
            bad += 1
            if bad >= patience:
                break
    if best_state is not None:
        model.load_state_dict(best_state)
    return TrainResult(ran, best, time.perf_counter() - t0)


def predict_network(model, w: Windows, batch_size: int = 1024, as_tensor: bool = False):
    model.eval()
    th, tf, tr, _ = _tensors(w)
    outs = []
    with torch.inference_mode():
        for i in range(0, len(th), batch_size):
            sl = slice(i, i + batch_size)
            outs.append(model(th[sl], tf[sl], tr[sl]))
    out = torch.cat(outs)
    return out if as_tensor else out.numpy()


def n_params(model) -> int:
    return sum(p.numel() for p in model.parameters())
