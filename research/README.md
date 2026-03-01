# Research prototypes

Code that answers a question; it is not production code. Nothing under `research/` is imported by
a service, deployed, or counted in the coverage gate. Prototypes reuse production modules (the
synthetic data generator, the surge algorithm, the metrics), so their conclusions transfer.

| Prototype | Question | Write-up | Run |
|---|---|---|---|
| [dl_forecasting](dl_forecasting) | Do LSTM / Transformer models beat XGBoost for 1–24 h forecasts? | [docs/research/deep-learning-forecasting.md](../docs/research/deep-learning-forecasting.md) | `python -m research.dl_forecasting.benchmark` (~22 min CPU; `--quick` < 1 min) |
| [rl_pricing](rl_pricing) | Can a learning policy price better than the rule engine, safely? | [docs/research/rl-pricing.md](../docs/research/rl-pricing.md) | `python -m research.rl_pricing.simulate` (~5 min; `--quick` seconds) |

Setup: `pip install -r requirements-dev.txt -r requirements-research.txt` (PyTorch CPU build; only
the deep-learning benchmark needs it). Reports go to `reports/research/` (git-ignored). Unit
tests: `tests/unit/test_research_*.py`. The PyTorch tests skip when torch is not installed, as in
CI.

Rules for this folder:

* Every prototype answers a question written down in an issue, and ends with a write-up that
  gives a recommendation.
* Seeds are fixed, so results are reproducible.
* Promoting a prototype means rewriting it into `src/` behind the normal gates (tests, coverage,
  validation, rollout), never importing it from here.
