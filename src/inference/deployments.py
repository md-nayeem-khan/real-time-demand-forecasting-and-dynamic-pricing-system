"""Mirror rollout transitions into PostgreSQL (model_deployments + config_audit) for audit.

The live routing state is in Redis (fast, shared); PostgreSQL keeps the durable, queryable
history: which version served which share of traffic, when, and why it changed.
"""

from __future__ import annotations

import json

from src.common.config import Settings
from src.common.logging import get_logger
from src.inference.rollout import RolloutState

log = get_logger(__name__)

_UPSERT = """
INSERT INTO model_deployments (model_name, model_version, artifact_uri, stage, traffic_pct, deployed_by, metrics)
VALUES (:name, :version, :uri, :stage, :pct, :actor, '{}'::jsonb)
ON CONFLICT ON CONSTRAINT uq_model_version
DO UPDATE SET stage = EXCLUDED.stage, traffic_pct = EXCLUDED.traffic_pct, deployed_at = now()
"""
_AUDIT = """
INSERT INTO config_audit (actor, change_type, entity_type, entity_id, after, reason)
VALUES (:actor, :ctype, 'model_rollout', :name, CAST(:after AS jsonb), :reason)
"""


class PostgresDeploymentRecorder:
    def __init__(self, engine, registry_uri: str):
        self.engine = engine
        self.registry_uri = registry_uri.rstrip("/")

    def __call__(self, state: RolloutState, action: str) -> None:
        import sqlalchemy as sa

        rows = []
        # Demote first: the partial unique index allows only ONE champion per model.
        for v in {state.previous} - {state.champion, state.canary, None}:
            rows.append((v, "retired", 0))
        if action in ("rollback",) and state.history:
            aborted = state.history[-2]["canary"] if len(state.history) > 1 else None
            if aborted:
                rows.append((aborted, "retired", 0))
        if state.canary:
            rows.append((state.canary, "canary", int(round(state.canary_percent))))
        if state.champion:
            rows.append((state.champion, "champion", int(round(100 - state.canary_percent))))
        ctype = "rollback" if action.startswith("rollback") else "update"
        with self.engine.begin() as conn:
            for version, stage, pct in rows:
                conn.execute(
                    sa.text(_UPSERT),
                    {
                        "name": state.model_name,
                        "version": version,
                        "uri": f"{self.registry_uri}/{version}",
                        "stage": stage,
                        "pct": pct,
                        "actor": state.updated_by,
                    },
                )
            conn.execute(
                sa.text(_AUDIT),
                {
                    "actor": state.updated_by or "system",
                    "ctype": ctype,
                    "name": state.model_name,
                    "after": json.dumps(
                        {
                            "action": action,
                            "champion": state.champion,
                            "canary": state.canary,
                            "canary_percent": state.canary_percent,
                            "revision": state.revision,
                        }
                    ),
                    "reason": state.last_change_reason,
                },
            )


def make_recorder(s: Settings) -> PostgresDeploymentRecorder | None:
    if s.environment == "test":
        return None
    import sqlalchemy as sa

    engine = sa.create_engine(s.database_url, pool_pre_ping=True, pool_size=2, max_overflow=0)
    return PostgresDeploymentRecorder(engine, s.model_registry_uri)
