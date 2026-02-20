from src.streaming.topics import dlq_name, load_topic_specs


def test_required_topics_exist_with_spec_settings():
    specs = {s.name: s for s in load_topic_specs()}
    for name in [
        "user-events",
        "supply-events",
        "external-events",
        "demand-signals",
        "pricing-decisions",
    ]:
        s = specs[name]
        assert s.partitions == 12
        assert s.replication_factor == 3
        assert s.config["min.insync.replicas"] == "2"
        assert s.config["retention.ms"] == str(7 * 24 * 3600 * 1000) or name == "system-events"
        assert s.config["compression.type"] == "snappy"


def test_every_topic_has_a_dead_letter_twin_with_same_partitioning():
    specs = {s.name: s for s in load_topic_specs()}
    primaries = [s for s in specs.values() if not s.dead_letter]
    assert primaries
    for s in primaries:
        dlq = specs[dlq_name(s.name)]
        assert dlq.dead_letter and dlq.partitions == s.partitions
        assert (
            int(dlq.config["retention.ms"]) > int(s.config["retention.ms"])
            or s.name == "system-events"
        )


def test_min_isr_never_exceeds_replication_factor():
    for s in load_topic_specs():
        assert int(s.config["min.insync.replicas"]) <= s.replication_factor
