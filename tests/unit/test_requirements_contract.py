"""The service image installs only requirements.txt. A third-party import that exists in the dev
venv (pulled in by ML deps) but not there crashes the container at start-up, and unit tests, which
run in the full venv, cannot see it. So walk the *import graph* from each service entrypoint and
check every third-party module reached is declared.

(A directory scan is not enough: `regions.py` imported a dataclass from `engineering.py`, which
imports pandas, and only following the edge from the entrypoint shows that.)
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Entrypoints that run in the slim service image (Dockerfile.api / compose commands).
ENTRYPOINTS = [
    "src.ingestion.main",
    "src.features.quality.service",
    "src.streaming.lag_exporter",
    "src.streaming.topics",
    "scripts.create_topics",
    "scripts.migrate",
    "scripts.clickhouse_migrate",
    "scripts.seed_dev_data",
    "scripts.register_connectors",
]
IMPORT_TO_DIST = {"yaml": "pyyaml", "dateutil": "python-dateutil", "jwt": "pyjwt"}
FIRST_PARTY = {"src", "scripts", "tests", "feature_repo"}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> set[str]:
    out = set()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-"):
            out.add(_norm(re.split(r"[<>=!~\[; ]", line, maxsplit=1)[0]))
    return out


def _module_file(mod: str) -> Path | None:
    base = ROOT.joinpath(*mod.split("."))
    for cand in (base.with_suffix(".py"), base / "__init__.py"):
        if cand.exists():
            return cand
    return None


def _imported_modules(path: Path) -> set[str]:
    """Absolute module names imported anywhere in the file (function-level imports included:
    they run in the container too)."""
    mods: set[str] = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods.add(n.module)
            mods |= {f"{n.module}.{a.name}" for a in n.names}  # `from pkg import submodule`
    return mods


def _closure() -> tuple[dict[str, set[str]], set[str]]:
    """third-party top-level module -> the first-party files that import it; plus modules visited."""
    third: dict[str, set[str]] = {}
    seen: set[str] = set()
    todo = list(ENTRYPOINTS)
    while todo:
        mod = todo.pop()
        if mod in seen:
            continue
        seen.add(mod)
        f = _module_file(mod)
        if f is None:
            continue
        for imp in _imported_modules(f):
            top = imp.split(".")[0]
            if top in FIRST_PARTY:
                todo.append(imp)
            elif top not in sys.stdlib_module_names:
                third.setdefault(top, set()).add(f.relative_to(ROOT).as_posix())
    return third, seen


def test_service_import_closure_is_covered_by_requirements_txt():
    declared = _declared()
    third, _ = _closure()
    missing = {}
    for mod, files in third.items():
        dist = _norm(IMPORT_TO_DIST.get(mod, mod))
        # namespace packages: opentelemetry -> opentelemetry-api / -sdk ..., confluent_kafka, etc.
        if not any(r == dist or r.startswith(dist + "-") for r in declared):
            missing[mod] = sorted(files)
    assert (
        not missing
    ), f"reachable from a service entrypoint but not in requirements.txt: {missing}"


def test_closure_actually_reaches_the_modules_that_matter():
    """Guards the guard: if the walker silently stopped following edges the test above is vacuous."""
    _, seen = _closure()
    assert {"src.features.regions", "src.features.store", "src.common.metrics"} <= seen
    third, _ = _closure()
    assert {"numpy", "redis", "confluent_kafka", "fastapi"} <= set(third)


def test_service_image_does_not_reach_pandas_or_ml_libraries():
    third, _ = _closure()
    heavy = {"pandas", "xgboost", "sklearn", "mlflow", "prophet", "onnx", "optuna", "scipy"}
    assert not heavy & set(third), {m: third[m] for m in heavy & set(third)}
