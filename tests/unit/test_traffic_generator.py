import random
from datetime import UTC, datetime

from scripts.generate_traffic import demand_multiplier, generate_batch
from src.features.regions import load_region_rows
from src.ingestion.models import EventIn


def test_every_generated_event_passes_api_validation():
    rng, regions, drivers = random.Random(1), load_region_rows(), {}
    events = generate_batch(rng, datetime(2026, 1, 12, 0, 0, 30, tzinfo=UTC), regions, drivers)
    assert len(events) > 100
    for e in events:
        EventIn.model_validate(e)
    kinds = {e["event_type"] for e in events}
    assert {"booking", "search", "driver_status", "weather"} <= kinds


def test_evening_peak_is_busier_than_night():
    assert demand_multiplier(18.0) > 2 * demand_multiplier(3.0)
