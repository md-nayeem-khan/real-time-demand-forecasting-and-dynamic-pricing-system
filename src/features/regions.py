from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

REGIONS_FILE = Path(__file__).resolve().parents[2] / "config" / "regions.yaml"


@dataclass(frozen=True)
class RegionMeta:
    """Static facts about a pricing region. Lives here (not in engineering.py) so the services can
    load regions without importing pandas, which only the training image installs."""

    region_id: str
    latitude: float
    longitude: float
    timezone: str = "UTC"
    tier: str = "standard"


def load_region_rows(path: Path | str = REGIONS_FILE) -> list[dict]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))["regions"]


def load_regions(path: Path | str = REGIONS_FILE) -> list[RegionMeta]:
    return [
        RegionMeta(r["region_id"], r["latitude"], r["longitude"], r["timezone"], r["tier"])
        for r in load_region_rows(path)
    ]
