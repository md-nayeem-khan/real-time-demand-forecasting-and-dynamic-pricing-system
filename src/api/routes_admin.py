"""Admin endpoints (issues #13, #15, #16, FR-9): rules, seasonal adjustments, overrides / kill
switch, experiments and their reports, resilience status. Every change is written with an audit
row (config_audit) and propagated to every pod within ~1 s (rule cache invalidation)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from src.api.schemas import (
    ERRORS,
    ExperimentIn,
    ExperimentPatch,
    OverrideIn,
    OverrideOut,
    RevokeIn,
    RuleIn,
    RuleOut,
    RulePatch,
    SeasonalIn,
    TransitionIn,
)
from src.api.security import require
from src.experiments.models import Experiment
from src.experiments.report import build_report, render_markdown
from src.pricing.models import Override, PricingRule, SeasonalAdjustment
from src.pricing.rules import NotFound, RuleError, VersionConflict, new_override
from src.security.auth import Principal

router = APIRouter(prefix="/api/v1/admin", tags=["admin"], responses=ERRORS)


def _c(request: Request):
    return request.app.state.container


def _rule_out(r: PricingRule) -> RuleOut:
    d = r.to_dict()
    return RuleOut(**d)


def _ov_out(o: Override) -> OverrideOut:
    d = asdict(o)
    d["created_at"] = datetime.fromtimestamp(o.created_at, UTC)
    d["expires_at"] = datetime.fromtimestamp(o.expires_at, UTC)
    return OverrideOut(**d)


async def _changed(request: Request) -> None:
    await _c(request).rules.invalidate()


# ------------------------------------------------------------------------------------ rules
@router.get("/rules", response_model=list[RuleOut], summary="List pricing rules")
async def list_rules(request: Request, _: Principal = Depends(require("rules:read"))):
    return [_rule_out(r) for r in await asyncio.to_thread(_c(request).rule_repo.list_rules)]


@router.post("/rules", response_model=RuleOut, status_code=201, summary="Create a pricing rule")
async def create_rule(
    body: RuleIn, request: Request, p: Principal = Depends(require("rules:write"))
):
    data = body.model_dump(exclude={"reason"})
    try:
        rule = PricingRule.from_dict({**data, "id": None, "version": 1, "created_by": p.subject})
    except (TypeError, ValueError) as exc:
        raise RuleError(str(exc)) from exc
    out = await asyncio.to_thread(_c(request).rule_repo.create_rule, rule, p.subject, body.reason)
    await _changed(request)
    return _rule_out(out)


@router.get("/rules/{rule_id}", response_model=RuleOut, summary="Get a pricing rule")
async def get_rule(rule_id: int, request: Request, _: Principal = Depends(require("rules:read"))):
    return _rule_out(await asyncio.to_thread(_c(request).rule_repo.get_rule, rule_id))


@router.patch(
    "/rules/{rule_id}",
    response_model=RuleOut,
    summary="Update a rule (optimistic concurrency: 409 if expected_version is stale)",
)
async def update_rule(
    rule_id: int, body: RulePatch, request: Request, p: Principal = Depends(require("rules:write"))
):
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version", "reason"})
    if not changes:
        raise RuleError("nothing to change")
    out = await asyncio.to_thread(
        _c(request).rule_repo.update_rule,
        rule_id,
        changes,
        body.expected_version,
        p.subject,
        body.reason,
    )
    await _changed(request)
    return _rule_out(out)


@router.delete("/rules/{rule_id}", status_code=204, summary="Delete (soft) a rule")
async def delete_rule(
    rule_id: int,
    request: Request,
    expected_version: Annotated[int, Query(ge=1)],
    reason: Annotated[str | None, Query(max_length=500)] = None,
    p: Principal = Depends(require("rules:write")),
):
    await asyncio.to_thread(
        _c(request).rule_repo.delete_rule, rule_id, expected_version, p.subject, reason
    )
    await _changed(request)


@router.get("/rules/{rule_id}/history", summary="Every version of a rule (who, when, why)")
async def rule_history(
    rule_id: int, request: Request, _: Principal = Depends(require("rules:read"))
) -> list[dict]:
    return await asyncio.to_thread(_c(request).rule_repo.rule_history, rule_id)


# ------------------------------------------------------------------------------------ seasonal
@router.get("/seasonal", summary="Active seasonal base-price adjustments")
async def list_seasonal(
    request: Request, _: Principal = Depends(require("rules:read"))
) -> list[dict]:
    from src.pricing.rules import _seasonal_dict

    return [_seasonal_dict(a) for a in await asyncio.to_thread(_c(request).rule_repo.list_seasonal)]


@router.post("/seasonal", status_code=201, summary="Create a seasonal adjustment")
async def create_seasonal(
    body: SeasonalIn, request: Request, p: Principal = Depends(require("rules:write"))
) -> dict:
    from src.pricing.rules import _seasonal_dict

    d = body.model_dump()
    d["days_of_week"] = tuple(d["days_of_week"]) if d["days_of_week"] is not None else None
    try:
        adj = SeasonalAdjustment(**d)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc
    out = await asyncio.to_thread(_c(request).rule_repo.create_seasonal, adj, p.subject)
    await _changed(request)
    return _seasonal_dict(out)


@router.delete("/seasonal/{adj_id}", status_code=204, summary="Deactivate a seasonal adjustment")
async def delete_seasonal(
    adj_id: int, request: Request, p: Principal = Depends(require("rules:write"))
):
    await asyncio.to_thread(_c(request).rule_repo.delete_seasonal, adj_id, p.subject)
    await _changed(request)


# ------------------------------------------------------------------------------------ overrides
@router.get(
    "/overrides", response_model=list[OverrideOut], summary="Overrides (live only by default)"
)
async def list_overrides(
    request: Request, include_inactive: bool = False, _: Principal = Depends(require("rules:read"))
):
    repo = _c(request).rule_repo
    return [_ov_out(o) for o in await asyncio.to_thread(repo.list_overrides, not include_inactive)]


@router.post(
    "/overrides",
    response_model=OverrideOut,
    status_code=201,
    summary="Freeze or pin surge (kill switch = scope global + freeze; global needs a second approver)",
)
async def create_override(
    body: OverrideIn, request: Request, p: Principal = Depends(require("overrides:write"))
):
    ov = new_override(
        body.scope, body.kind, body.reason, p.subject,
        region_id=body.region_id, product_type=body.product_type, multiplier=body.multiplier,
        ttl_seconds=body.ttl_minutes * 60,
    )  # fmt: skip
    out = await asyncio.to_thread(_c(request).rule_repo.create_override, ov)
    await _changed(request)
    return _ov_out(out)


@router.post(
    "/overrides/{override_id}/approve",
    response_model=OverrideOut,
    summary="Approve a pending override",
)
async def approve_override(
    override_id: str, request: Request, p: Principal = Depends(require("overrides:write"))
):
    out = await asyncio.to_thread(_c(request).rule_repo.approve_override, override_id, p.subject)
    await _changed(request)
    return _ov_out(out)


@router.post(
    "/overrides/{override_id}/revoke", response_model=OverrideOut, summary="End an override now"
)
async def revoke_override(
    override_id: str,
    body: RevokeIn,
    request: Request,
    p: Principal = Depends(require("overrides:write")),
):
    out = await asyncio.to_thread(
        _c(request).rule_repo.revoke_override, override_id, p.subject, body.reason
    )
    await _changed(request)
    return _ov_out(out)


# ------------------------------------------------------------------------------------ experiments
def _ts(v: datetime | None) -> float | None:
    return v.timestamp() if v is not None else None


@router.get("/experiments", summary="List experiments")
async def list_experiments(
    request: Request, _: Principal = Depends(require("experiments:read"))
) -> list[dict]:
    return [
        e.to_dict() for e in await asyncio.to_thread(_c(request).experiment_repo.list_experiments)
    ]


@router.post("/experiments", status_code=201, summary="Create a draft experiment")
async def create_experiment(
    body: ExperimentIn, request: Request, p: Principal = Depends(require("experiments:write"))
) -> dict:
    d = body.model_dump()
    d["start_at"], d["end_at"] = _ts(body.start_at), _ts(body.end_at)
    d["created_by"] = p.subject
    try:
        exp = Experiment.from_dict(d)
    except (TypeError, ValueError) as exc:
        raise RuleError(str(exc)) from exc
    return (await asyncio.to_thread(_c(request).experiment_repo.create, exp, p.subject)).to_dict()


@router.get("/experiments/{experiment_id}", summary="Get an experiment")
async def get_experiment(
    experiment_id: str, request: Request, _: Principal = Depends(require("experiments:read"))
) -> dict:
    return (await asyncio.to_thread(_c(request).experiment_repo.get, experiment_id)).to_dict()


@router.patch("/experiments/{experiment_id}", summary="Edit a draft experiment")
async def update_experiment(
    experiment_id: str,
    body: ExperimentPatch,
    request: Request,
    p: Principal = Depends(require("experiments:write")),
) -> dict:
    changes = body.model_dump(exclude_unset=True)
    for k in ("start_at", "end_at"):
        if k in changes:
            changes[k] = _ts(getattr(body, k))
    out = await asyncio.to_thread(
        _c(request).experiment_repo.update, experiment_id, changes, p.subject
    )
    return out.to_dict()


ACTIONS = {"start": "running", "pause": "paused", "resume": "running", "stop": "completed"}


@router.post("/experiments/{experiment_id}/{action}", summary="start | pause | resume | stop")
async def transition_experiment(
    experiment_id: str,
    action: Literal["start", "pause", "resume", "stop"],
    request: Request,
    body: TransitionIn | None = None,
    p: Principal = Depends(require("experiments:write")),
) -> dict:
    c = _c(request)
    out = await asyncio.to_thread(
        c.experiment_repo.transition,
        experiment_id,
        ACTIONS[action],
        p.subject,
        body.reason if body else None,
    )
    await asyncio.to_thread(c.assigner.refresh)  # this pod at once; others within refresh_seconds
    if action == "stop":
        exp = out
        totals = await c.events.totals(exp.experiment_id, [v.name for v in exp.variants])
        await asyncio.to_thread(
            c.experiment_repo.save_report, experiment_id, build_report(exp, totals)
        )
    return out.to_dict()


@router.get(
    "/experiments/{experiment_id}/report",
    summary="Automated significance report (JSON or Markdown)",
)
async def experiment_report(
    experiment_id: str,
    request: Request,
    format: Literal["json", "markdown"] = "json",
    _: Principal = Depends(require("experiments:read")),
):
    c = _c(request)
    exp = await asyncio.to_thread(c.experiment_repo.get, experiment_id)
    totals = await c.events.totals(exp.experiment_id, [v.name for v in exp.variants])
    report = build_report(exp, totals)
    if format == "markdown":
        return PlainTextResponse(render_markdown(report), media_type="text/markdown")
    return report


# ------------------------------------------------------------------------------------ ops
@router.get("/resilience", summary="Circuit-breaker state per dependency")
async def resilience(request: Request, _: Principal = Depends(require("ops:read"))) -> dict:
    c = _c(request)
    snap = c.rules.snapshot
    return {
        "breakers": c.guards.snapshot(),
        "rules": {
            "source": snap.source if snap else "defaults_file",
            "fingerprint": c.rules.fingerprint,
            "age_seconds": round(c.engine.clock() - snap.loaded_at, 1) if snap else None,
        },
    }


# ------------------------------------------------------------------------------------ privacy (#19)
privacy_router = APIRouter(prefix="/api/v1/privacy", tags=["privacy"], responses=ERRORS)


class PrivacyRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["access", "erasure"]
    user_id: str = Field(min_length=1, max_length=128)
    contact: str | None = Field(
        default=None, max_length=320, description="Where to send the result (stored encrypted)"
    )


class ServiceUnavailable(RuntimeError):
    pass


def _privacy(request: Request):
    svc = _c(request).privacy
    if svc is None:
        raise ServiceUnavailable(
            "privacy service not configured (database unavailable at start-up)"
        )
    return svc


@privacy_router.post("/requests", status_code=201, summary="Open a GDPR access or erasure request")
async def create_privacy_request(
    body: PrivacyRequestIn, request: Request, p: Principal = Depends(require("privacy:write"))
) -> dict:
    svc = _privacy(request)
    r = await asyncio.to_thread(svc.create, body.kind, body.user_id, p.subject, body.contact)
    return r.public()


@privacy_router.get("/requests", summary="Open / overdue requests")
async def list_privacy_requests(
    request: Request,
    status: Literal["received", "completed", "rejected"] | None = None,
    overdue: bool = Query(False, description="Only open requests past their 30-day deadline"),
    _: Principal = Depends(require("privacy:write")),
) -> list[dict]:
    svc = _privacy(request)
    rows = (
        await asyncio.to_thread(svc.overdue)
        if overdue
        else await asyncio.to_thread(svc.store.list, status)
    )
    return [r.public() for r in rows]


@privacy_router.post(
    "/requests/{request_id}/process", summary="Execute: export (access) or delete (erasure)"
)
async def process_privacy_request(
    request_id: str, request: Request, p: Principal = Depends(require("privacy:write"))
) -> dict:
    from src.compliance.privacy import (
        AlreadyProcessed,
        PrivacyError,
        RequestNotFound,
        SourcesFailed,
    )

    svc = _privacy(request)
    try:
        done, export = await svc.aprocess(request_id, p.subject)
    except RequestNotFound as exc:
        raise NotFound(str(exc)) from exc
    except AlreadyProcessed as exc:
        raise VersionConflict(str(exc)) from exc
    except SourcesFailed as exc:
        raise ServiceUnavailable(str(exc)) from exc  # 503 + Retry-After: the request stays open
    except PrivacyError as exc:
        raise RuleError(str(exc)) from exc
    out = done.public()
    if export is not None:
        out["export"] = export  # JSON (Art. 20: structured, machine-readable)
    return out


@privacy_router.get("/audit/verify", summary="Verify the tamper-evident compliance audit chain")
async def verify_audit_chain(
    request: Request, _: Principal = Depends(require("audit:read"))
) -> dict:
    svc = _privacy(request)
    res = await asyncio.to_thread(svc.audit.verify)
    return asdict(res)
