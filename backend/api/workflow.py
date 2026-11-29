"""Persistent, ownership-scoped evidence for the Analysis workflow."""

from __future__ import annotations

import json
import math
import re
import secrets
import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.analyses import _to_out as analysis_out
from backend.api.analyses import own_analysis, reviewable_dataset
from backend.api.analysis_schemas import QueueSetup, setup_status
from backend.api.credit_gate import CreditRoute
from backend.api.current_dataset import is_for_planning, resolve_current_dataset
from backend.api.deps import get_current_user, get_settings, user_rate_limit
from backend.api.evidence_status import (
    GENERATION_KINDS,
    PRECEDENCE,
    SELECTED_DES_ENGINE,
    SELECTED_MC_ENGINE,
    AccountingRequirement,
    ArtifactRef,
    CurrentContext,
    Dependency,
    EvidenceAssessment,
    EvidencePolicy,
    EvidenceRecord,
    EvidenceStatus,
    GenerationRequirement,
    Reason,
    ReasonCode,
    SetupBinding,
    VersionFamily,
    classify,
    job_record,
    job_references,
    recorded_text,
)
from backend.api.plan_breaks import resolve_scenario_plan_setup, setup_digest, setup_with_proposed_breaks
from backend.api.scenarios import setup_fingerprint as _setup_fingerprint
from backend.api.settings import Settings
from backend.db.models import AnalysisProject, Dataset, Job, Scenario, User
from backend.db.session import get_db
from backend.queueing_engine.config import (
    DEFAULT_SERVER_COST_HR,
    DEFAULT_WAIT_COST_HR,
    MC_DEFAULT_FAILURE_THRESHOLD,
)
from backend.queueing_engine.services.break_optimization import (
    DEFAULT_MAX_SHIFT_MINUTES,
    DEFAULT_TARGET_RHO,
    optimize_separate_breaks,
    place_breaks,
    slot_inputs_from_setup,
)
from backend.queueing_engine.services.data_processing import _weighted_wait, compute_kpis
from backend.queueing_engine.services.model_explanations import analyze_segments
from backend.queueing_engine.services.operating_minutes import active_arrival_minutes, format_clock
from backend.queueing_engine.services.separate_optimization import (
    SELECTED_DES_CONTINUOUS_DAY_EXECUTION,
    SELECTED_DES_PER_PERIOD_EXECUTION,
    SEPARATE_DES_ENGINE_VERSION,
    SEPARATE_DES_PER_DATE_DAY_ENGINE_VERSION,
    SEPARATE_DES_V2_ENGINE_VERSION,
    SEPARATE_DES_V3_ENGINE_VERSION,
    _period_current_active,
    _segment_window,
    date_seed,
    des_day_start_minutes,
    evaluate_candidate_with_des,
    full_coverage_min_lanes,
    index_period_queues,
    optimize_separate_schedule,
    per_date_continuous,
    per_date_days,
    period_des_breaks,
    prune_separate_schedule,
    replication_seeds,
    resolve_des_breaks,
    run_routing_day_des,
    separate_engine_version,
    validate_des_replication_config,
)
from backend.queueing_engine.simulation.simulation import (
    CURRENT_PER_DATE_DAYS_COMPACT_EXECUTION,
    canonical_digest,
    mc_simulate_segments,
    simulate_parallel_days_compact,
    simulate_parallel_days_with_trace,
    simulate_segments_with_trace,
    validate_with_simulation,
)
from backend.queueing_engine.statistics.selected_load_uncertainty import (
    ASSUMPTIONS,
    CONFIDENCE_LEVEL,
    ESTIMAND,
    SELECTED_LOAD_METHOD,
    aggregate_assessment_status,
    assess_probability_bounds,
    required_family_size,
    summarize_counts,
    summary_bounds,
)
from backend.queueing_engine.utilization import THRESHOLD_TOLERANCE

router = APIRouter(prefix="/analyses", tags=["workflow"], route_class=CreditRoute)

ENGINE_VERSION = "novaq-2026-09-unified-des-v1"
# C-PD (OD-C4 (i)): written on every separate-lines Current DES job since per-date files run one day per date.
CURRENT_DES_BASIS = "current_break_windows_v5"
# OD-C15 (i): v1 jobs (C-PD before the compact result) are a known earlier basis. OD-K63-2 (i): v2 jobs (closed
# lanes labelled with the bare segment id, K-A6-3) are too. v3 jobs predate Current's uploaded break windows (PR58).
# D2 (owner 2026-11-17): v4 jobs predate the fixed-horizon accounting (busy time where it occurs, Wq over the
# customers who started service), and so does every v3 job: the K-PR58-4 no-break exemption is removed.
CURRENT_DES_BASIS_HISTORICAL = frozenset(
    {"per_date_days_v1", "per_date_days_v2", "per_date_days_v3", "current_break_windows_v4"})
CURRENT_DES_BASIS_KEY = "current_des_basis"
# C-PD-C day detail (spec 2026-11-02 §6.7). Final EN text of W3 and W2 (spec §9.1, owner delegation 2026-11-03).
CURRENT_DAY_DETAIL_EXECUTION = "current_per_date_day_detail"
CURRENT_DAY_DETAIL_NOT_FOUND_DETAIL = "This date is not in the latest Current run. Run Current again."  # W3, 404
CURRENT_DAY_DETAIL_MISMATCH_DETAIL = (  # W2, 409
    "This date of the Current run can't be rebuilt exactly, so it isn't shown. Run Current again."
)
# OD-C7 (iii): a per-date Current result over the stored-result cap is refused with its own reason. Final EN text of
# W1 (spec §9.1, owner delegation 2026-11-03); the frontend reads "{dates} dates". .format() also receives
# size_bytes and limit_bytes, which str.format ignores when the text does not name them.
CURRENT_PER_DATE_TOO_LARGE_DETAIL = (
    "This Current run is too large to save: it covers {dates} dates. Upload a file with fewer dates."
)
WORKFLOW_KINDS = {
    "workflow_selection",
    "workflow_des",
    "workflow_des_current",
    "workflow_mc",
    "workflow_mc_current",
    "workflow_validation",
    "workflow_validation_current",
    "workflow_decision",
}

# G5 (spec 2026-09-26 §8): generation enforcement. While it is False every generation check in this
# module is skipped and the evidence policy enables no generation kind, so behaviour is exactly that
# of Steps 1–5 and G1–G4. It is read at call time, never captured at import, so tests can switch it
# on. Turning it on for the application is G9's decision.
GENERATION_ENFORCEMENT_ENABLED = False


def _generation_enforced() -> bool:
    return GENERATION_ENFORCEMENT_ENABLED is True


def _recorded_generation(value: Any) -> str | None:
    """A recorded generation token as stored, or None when none is recorded.

    Only non-blank text is a token. None, blank text and any value that is not text (which no code
    writes) are not one: they never match a live token (null is never 0 or ""), and a refusal
    reports them as unrecorded rather than as a replaced record.
    """
    return value if isinstance(value, str) and value.strip() else None


class SelectionRequest(BaseModel):
    scenario_id: int


class WorkflowDesRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    sim_hours: float = Field(default=24.0, gt=0, le=168)
    queue_overload_threshold: int = Field(default=20, ge=1)
    max_events: int = Field(default=3000, ge=1, le=3000)
    seed: int | None = 42
    carryover: bool = True


class WorkflowMcRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    num_trials: int = Field(default=2000, ge=1, le=100000)
    failure_threshold: float = Field(default=MC_DEFAULT_FAILURE_THRESHOLD, gt=0, le=1)
    failure_rate_cap: float = Field(default=0.05, gt=0, le=1)
    seed: int | None = 42


class SelectedMcRequest(WorkflowMcRequest):
    """Selected-plan MC: an omitted failure threshold means the plan's target."""

    failure_threshold: float | None = Field(default=None, gt=0, le=1)  # type: ignore[assignment]


def _resolve_mc_failure_threshold(payload: SelectedMcRequest, target: float | None) -> tuple[float, str]:
    """The selected-plan MC threshold and its source, for shared and separate plans alike.

    A threshold sent in the request wins ("user"); otherwise the plan's target ("plan_target");
    otherwise NovaQ's default ("default"). Spec 2026-10-29-shared-mc-plan-target-threshold.md §4.
    """
    if "failure_threshold" in payload.model_fields_set and payload.failure_threshold is not None:
        return float(payload.failure_threshold), "user"
    if target is not None and 0 < target <= 1:
        return target, "plan_target"
    return MC_DEFAULT_FAILURE_THRESHOLD, "default"


def _shared_plan_target(scenario: Scenario) -> float | None:
    """A shared plan's target: the one target every row recorded, else the saved calculation option."""
    rows = (scenario.results_json or {}).get("results")
    if isinstance(rows, list) and rows:
        targets = {_json_number(((row.get("effective_constraints") or {}) if isinstance(row, dict) else {})
                                .get("target_utilization")) for row in rows}
        if len(targets) == 1:
            (target,) = targets
            if target is not None and 0 < target <= 1:
                return target
    options = ((scenario.settings_json or {}).get("calculation") or {}).get("options") or {}
    target = _json_number(options.get("target_utilization")) if isinstance(options, dict) else None
    return target if target is not None and 0 < target <= 1 else None


class WorkflowValidationRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    des_sim_hours: float = Field(default=24.0, gt=0, le=168)
    mc_trials: int = Field(default=2000, ge=1, le=100000)
    mc_failure_threshold: float = Field(default=MC_DEFAULT_FAILURE_THRESHOLD, gt=0, le=1)
    mc_failure_rate_cap: float = Field(default=0.05, gt=0, le=1)
    seed: int | None = 42


class SeparateOptimizeDesConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    replications: StrictInt | None = None
    base_seed: StrictInt | None = None
    duration_hours: float | None = Field(default=None, gt=0)
    max_events: StrictInt | None = None


class SeparateOptimizeRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    dataset_id: int | None = None
    target_utilization: float = Field(default=0.70, ge=0.40, le=0.90)
    server_cost_per_hr: float = Field(default=DEFAULT_SERVER_COST_HR, gt=0)
    customer_waiting_cost: float = Field(default=DEFAULT_WAIT_COST_HR, ge=0)
    min_active_lanes: int | None = Field(default=None, ge=1)
    max_active_lanes: int | None = Field(default=None, ge=1)
    lambda_multiplier: float = Field(default=1.0, gt=0)
    des: SeparateOptimizeDesConfig = Field(default_factory=SeparateOptimizeDesConfig)


class SeparateBreakOptimizeDesConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    replications: StrictInt = Field(default=5, ge=1, le=20)
    base_seed: StrictInt = 42


class SeparateBreakOptimizeRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    dataset_id: int | None = None
    target_rho: float = Field(default=DEFAULT_TARGET_RHO, gt=0, le=1)
    max_shift_minutes: StrictInt = Field(default=DEFAULT_MAX_SHIFT_MINUTES, ge=0, le=240, multiple_of=15)
    des: SeparateBreakOptimizeDesConfig = Field(default_factory=SeparateBreakOptimizeDesConfig)


class SeparateBreakApplyRequest(BaseModel):
    """Re-run placement server-side; break times are never taken from the client."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    target_rho: float = Field(gt=0, le=1)
    max_shift_minutes: StrictInt = Field(ge=0, le=240, multiple_of=15)
    setup_hash: str = Field(min_length=1, max_length=128)
    dataset_id: StrictInt


def _finite_non_negative(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0
    )


def _scenario_rows(scenario: Scenario) -> list[dict[str, Any]]:
    results = scenario.results_json or {}
    rows = results.get("results", results.get("comparison"))
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise HTTPException(status_code=422, detail="Scenario has no optimization results.")
    return rows


def _operationally_complete(rows: list[dict[str, Any]]) -> bool:
    return all(
        isinstance(row.get("c_current"), int)
        and row["c_current"] > 0
        and _finite_non_negative(row.get("rho_current"))
        and row.get("optimized_stable") is True
        and isinstance(row.get("c_optimal"), int)
        and row["c_optimal"] > 0
        and _finite_non_negative(row.get("rho_optimal"))
        and _finite_non_negative(row.get("Wq_optimal"))
        and _finite_non_negative(row.get("Lq_optimal"))
        for row in rows
    )


UNSUPPORTED_SEPARATE_SNAPSHOT = "not a supported Separate optimization snapshot"
# B13 (OD-B13-1 Option B): a per-date plan saved before B13 was judged with each period run alone for
# 24 hours. It is historical and must be recalculated; representative-day plans keep their version.
HISTORICAL_PER_DATE_SNAPSHOT = (
    "calculated with the earlier per-date method, where each period ran alone for 24 hours; "
    "run Suggested plans again to judge each date as one continuous day")
# U10 F16: plans saved before every replication's cost was counted (engine v2/v3) are historical.
HISTORICAL_COST_SNAPSHOT = (
    "calculated before every simulated repeat's cost was counted in the plan's cost; "
    "run Suggested plans again")
_HISTORICAL_SNAPSHOTS = (HISTORICAL_PER_DATE_SNAPSHOT, HISTORICAL_COST_SNAPSHOT)


def _separate_schedule_problem(scenario: Scenario, setup: dict[str, Any] | None = None) -> str | None:
    """Return None when a saved Separate plan is complete and selectable.

    Requires a supported schema-v2 snapshot, a COMPLETE schedule, and every
    period OPTIMAL with an estimated optimum lane count. Anything else is
    reported as a reason instead of becoming selectable. ``setup`` is the analysis's Setup, which
    names the engine version a plan for it must carry (B13); without it the v2 rule applies.
    """
    calc = (scenario.settings_json or {}).get("calculation") or {}
    expected = separate_engine_version(setup) if setup is not None else SEPARATE_DES_ENGINE_VERSION
    if calc.get("schema_version") != 2:
        return UNSUPPORTED_SEPARATE_SNAPSHOT
    if calc.get("engine_version") != expected:
        if (calc.get("engine_version") == SEPARATE_DES_V2_ENGINE_VERSION
                and expected == SEPARATE_DES_PER_DATE_DAY_ENGINE_VERSION):
            return HISTORICAL_PER_DATE_SNAPSHOT
        if calc.get("engine_version") in (SEPARATE_DES_V2_ENGINE_VERSION, SEPARATE_DES_V3_ENGINE_VERSION):
            return HISTORICAL_COST_SNAPSHOT
        return UNSUPPORTED_SEPARATE_SNAPSHOT
    schedule = (scenario.results_json or {}).get("schedule")
    if not isinstance(schedule, dict) or schedule.get("overall") != "COMPLETE":
        return "schedule is not COMPLETE"
    periods = schedule.get("periods")
    if not isinstance(periods, list) or not periods:
        return "schedule has no periods"
    for period in periods:
        label = period.get("time", "?") if isinstance(period, dict) else "?"
        if not isinstance(period, dict) or period.get("overall") != "OPTIMAL":
            return f"period {label} is not OPTIMAL"
        lanes = period.get("optimal_active_lanes")
        if isinstance(lanes, bool) or not isinstance(lanes, int) or lanes < 1:
            return f"period {label} has no optimal lane count"
        if (period.get("optimum") or {}).get("estimated_optimal") is not True:
            return f"period {label} lacks an estimated optimum"
    return None


SETUP_STALE_DETAIL = "Setup changed since this evidence was produced. Rerun Simulation."
# G5 refusals under generation enforcement (spec 2026-09-26 §8; texts approved 2026-09-29).
SCENARIO_PROVENANCE_DETAIL = "Scenario provenance is incomplete; recalculate and save a new plan."
SELECTED_PLAN_REPLACED_DETAIL = "The selected plan was replaced; select it again in Compare."
SELECTION_GENERATION_UNRECORDED_DETAIL = (
    "The selection has no recorded generation identity and cannot be verified; "
    "select the plan again in Compare."
)
# G6 (decision D2, texts approved 2026-09-29): a Decision is produced only under a selection whose
# recorded dataset generation is the verified dataset row's.
SELECTION_DATASET_GENERATION_UNRECORDED_DETAIL = (
    "The selection has no recorded dataset generation identity and cannot be verified; "
    "select the plan again in Compare."
)
SELECTION_DATASET_GENERATION_MISMATCH_DETAIL = (
    "The selection's recorded dataset generation does not match the verified dataset; "
    "select the plan again in Compare."
)


def _job_setup_current(job: Job | None, analysis: AnalysisProject) -> bool:
    """True only when the job recorded the analysis's current Setup (fail-closed)."""
    if job is None:
        return False
    return (job.params_json or {}).get("setup_hash") == _setup_fingerprint(
        analysis.queue_setup_json
    )


def _require_setup_current(analysis: AnalysisProject, *jobs: Job) -> None:
    if not all(_job_setup_current(job, analysis) for job in jobs):
        raise HTTPException(status_code=409, detail=SETUP_STALE_DETAIL)


_SETUP_QUEUE_TYPE: dict[Any, str] = {"separate_queues": "separate", "shared_queue": "shared"}


def _legacy_snapshot_queue_type(snapshot: dict[str, Any]) -> str:
    """Queue type a legacy (non-v2) snapshot was calculated for.

    "separate" if any input segment is a separate-queue / parallel M/G/1 row,
    else "shared". It must equal the analysis's current queue_structure
    (separate_queues -> separate, shared_queue -> shared); any other
    structure, including unknown, is not verifiable.
    """
    segments = snapshot.get("input_segments") or []
    separate = any(
        isinstance(row, dict)
        and (row.get("queue_structure") == "separate_queues" or row.get("model_id") == "parallel_mg1")
        for row in segments
    )
    return "separate" if separate else "shared"


def _scenario_setup_problem(scenario: Scenario, analysis: AnalysisProject) -> str | None:
    """Return why a saved Scenario cannot describe the current Setup, if it cannot."""
    snapshot = (scenario.settings_json or {}).get("calculation") or {}
    setup = analysis.queue_setup_json or {}
    if snapshot.get("schema_version") == 2:
        if snapshot.get("setup_hash") != _setup_fingerprint(setup):
            return "stale for the current Setup"
        try:
            resolve_scenario_plan_setup(setup, snapshot)
        except ValueError as exc:
            return str(exc)
        return None
    if _legacy_snapshot_queue_type(snapshot) != _SETUP_QUEUE_TYPE.get(setup.get("queue_structure")):
        return "not verifiable for the current Setup queue structure"
    return None


def _own_verified_scenario(
    db: Session, user: User, analysis: AnalysisProject, scenario_id: int
) -> Scenario:
    return _own_verified_scenario_and_dataset(db, user, analysis, scenario_id)[0]


def _own_verified_scenario_and_dataset(
    db: Session, user: User, analysis: AnalysisProject, scenario_id: int
) -> tuple[Scenario, Dataset]:
    """The verified scenario and the dataset row it was verified against.

    Evidence built on the scenario records that row's generation (G3), so it is returned rather
    than read again. Eligibility is decided by ``_scenario_evidence``; this raises its first
    failure, with the status and detail each check has always had.
    """
    evidence = _scenario_evidence(db, user, analysis, scenario_id)
    if evidence.refusal is not None:
        raise HTTPException(status_code=422, detail=evidence.refusal)
    # No failed check means both rows were read and resolved.
    assert evidence.scenario is not None and evidence.dataset is not None
    return evidence.scenario, evidence.dataset


SCENARIO_UNVERIFIED_DETAIL = "Select a verified Scenario from this Analysis."
SCENARIO_DATASET_UNAVAILABLE_DETAIL = "Scenario source Dataset is unavailable."


@dataclass(frozen=True)
class ScenarioEvidence:
    """Whether a saved scenario can be the analysis's selected current scenario (spec §4.1, 4c).

    ``reasons`` holds every failed check, headline status first. ``refusal`` is the detail the
    selection chokepoint raises: the first failure in the chokepoint's own check order, which is
    not the §4.1 precedence when several checks fail. Both are empty exactly when the scenario is
    CURRENT.
    """

    status: EvidenceStatus
    reasons: tuple[Reason, ...]
    refusal: str | None
    scenario: Scenario | None
    dataset: Dataset | None


def _scenario_evidence(
    db: Session, user: User, analysis: AnalysisProject, scenario_id: int
) -> ScenarioEvidence:
    """Every check ``_own_verified_scenario_and_dataset`` applies, without raising.

    The one source of scenario eligibility: the chokepoint raises ``refusal`` and the scenario
    responses report ``status`` and ``reasons``. Checks run in the chokepoint's order. A check
    that reads a record an earlier check could not establish (the scenario in scope, its dataset
    resolved) is skipped, so no reason describes a record that was not read.
    """
    failures: list[tuple[Reason, str]] = []
    subject = str(ArtifactRef("scenario", scenario_id))

    def fail(code: ReasonCode, reason_subject: str, detail: str) -> None:
        failures.append((Reason(code, reason_subject, detail), detail))

    scenario = db.get(Scenario, scenario_id)
    if scenario is None:
        fail(ReasonCode.DEPENDENCY_MISSING, subject, SCENARIO_UNVERIFIED_DETAIL)
        return _scenario_evidence_result(failures, None, None)
    if scenario.user_id != user.id or scenario.analysis_id != analysis.id:
        fail(ReasonCode.OUT_OF_SCOPE, subject, SCENARIO_UNVERIFIED_DETAIL)
        return _scenario_evidence_result(failures, scenario, None)
    if scenario.dataset_id is None:
        fail(ReasonCode.DATASET_UNRECORDED, subject, SCENARIO_UNVERIFIED_DETAIL)
    if not (scenario.settings_json or {}).get("calculation"):
        fail(ReasonCode.VERSION_UNRECORDED, subject, SCENARIO_UNVERIFIED_DETAIL)
    if scenario.dataset_id is None or failures:
        return _scenario_evidence_result(failures, scenario, None)
    dataset_subject = str(ArtifactRef("dataset", scenario.dataset_id))
    dataset = db.get(Dataset, scenario.dataset_id)
    if dataset is None:
        fail(ReasonCode.DEPENDENCY_MISSING, dataset_subject, SCENARIO_DATASET_UNAVAILABLE_DETAIL)
    elif dataset.user_id != user.id or dataset.analysis_id != analysis.id:
        fail(ReasonCode.DEPENDENCY_OUT_OF_SCOPE, dataset_subject, SCENARIO_DATASET_UNAVAILABLE_DETAIL)
    elif not (dataset.validation_report_json or {}).get("ok"):
        # The resolver never makes a dataset without an ok validation report current.
        fail(ReasonCode.DATASET_NOT_CURRENT, dataset_subject, SCENARIO_DATASET_UNAVAILABLE_DETAIL)
    resolved = dataset if not failures else None
    snapshot = (scenario.settings_json or {}).get("calculation") or {}
    if snapshot.get("schema_version") == 2:
        problem = _separate_schedule_problem(scenario, analysis.queue_setup_json or {})
        if problem is not None:
            code = (ReasonCode.VERSION_UNSUPPORTED if problem == UNSUPPORTED_SEPARATE_SNAPSHOT
                    else ReasonCode.VERSION_HISTORICAL if problem in _HISTORICAL_SNAPSHOTS
                    else ReasonCode.CALCULATION_UNSUPPORTED)
            fail(code, subject, f"Separate plan is not selectable: {problem}.")
        if resolved is not None:
            stale = _dataset_staleness(db, user, analysis, scenario.dataset_id)
            if stale is not None:
                fail(stale, subject, "Separate plan is stale for the current dataset.")
        if _scenario_setup_problem(scenario, analysis) is not None:
            fail(ReasonCode.SETUP_CHANGED, subject, "Separate plan is stale for the current Setup.")
    else:
        if _scenario_setup_problem(scenario, analysis) is not None:
            fail(ReasonCode.SETUP_QUEUE_TYPE_MISMATCH, subject,
                 "Scenario is not verifiable for the current Setup queue structure.")
        try:
            complete = _operationally_complete(_scenario_rows(scenario))
        except HTTPException as exc:
            fail(ReasonCode.RESULT_INCOMPLETE, subject, str(exc.detail))
        else:
            if not complete:
                fail(ReasonCode.RESULT_INCOMPLETE, subject, "Scenario comparison evidence is incomplete.")
        # Step 4: a schema-1 snapshot is evidence of the dataset it was calculated on. It is checked
        # last so that a missing dataset, a changed Setup or incomplete evidence keeps reporting its
        # own reason instead of being reported as staleness. The current dataset comes from the one
        # resolver (backend.api.current_dataset, via _current_valid_dataset_id); nothing here infers
        # identity from queue types or from matching results.
        if resolved is not None:
            stale = _dataset_staleness(db, user, analysis, scenario.dataset_id)
            if stale is not None:
                fail(stale, subject, "Scenario is stale for the current dataset.")
    if resolved is not None:
        generation = _dataset_generation_problem(scenario, resolved)
        if generation is not None:
            fail(generation, dataset_subject, SCENARIO_PROVENANCE_DETAIL)
    return _scenario_evidence_result(failures, scenario, resolved)


def _scenario_evidence_result(
    failures: list[tuple[Reason, str]], scenario: Scenario | None, dataset: Dataset | None
) -> ScenarioEvidence:
    if not failures:
        return ScenarioEvidence(EvidenceStatus.CURRENT, (), None, scenario, dataset)
    # §4.1: the headline is the first status in precedence order; the sort is stable, so reasons
    # of one status keep the chokepoint's order.
    reasons = tuple(sorted((reason for reason, _ in failures), key=lambda item: PRECEDENCE.index(item.status)))
    return ScenarioEvidence(reasons[0].status, reasons, failures[0][1], scenario, dataset)


def _dataset_staleness(
    db: Session, user: User, analysis: AnalysisProject, dataset_id: int
) -> ReasonCode | None:
    current = _current_valid_dataset_id(db, user, analysis)
    if dataset_id == current:
        return None
    return ReasonCode.NO_CURRENT_DATASET if current is None else ReasonCode.DATASET_NOT_CURRENT


def _dataset_generation_problem(scenario: Scenario, dataset: Dataset) -> ReasonCode | None:
    """G5 (spec 2026-09-26 §8): under enforcement a scenario is eligible only when the dataset
    generation its save verified is present and is the live row's.

    Checked last on both schema branches, so every existing refusal keeps its own reason. A NULL
    binding (every scenario saved before G2) is never treated as a match. Off, nothing is checked.
    """
    if not _generation_enforced():
        return None
    recorded = _recorded_generation(scenario.dataset_generation)
    if recorded is None:
        return ReasonCode.GENERATION_UNRECORDED
    if recorded != dataset.generation:
        return ReasonCode.GENERATION_MISMATCH
    return None


def _evidence_fields(status: EvidenceStatus, reasons: tuple[Reason, ...]) -> dict[str, Any]:
    return {
        "evidence_status": status.value,
        "evidence_reasons": [
            {"code": reason.code.value, "subject": reason.subject, "detail": reason.detail}
            for reason in reasons
        ],
    }


def scenario_evidence_fields(db: Session, user: User, scenario: Scenario) -> dict[str, Any]:
    """4c: a saved scenario's eligibility in its own analysis, as the scenario responses report it."""
    analysis = db.get(AnalysisProject, scenario.analysis_id) if scenario.analysis_id is not None else None
    if analysis is None:
        reason = Reason(ReasonCode.ANALYSIS_UNRECORDED, str(ArtifactRef("scenario", scenario.id)),
                        SCENARIO_UNVERIFIED_DETAIL)
        return _evidence_fields(reason.status, (reason,))
    evidence = _scenario_evidence(db, user, analysis, scenario.id)
    return _evidence_fields(evidence.status, evidence.reasons)


def _attach_recorded_service(segment: dict[str, Any], dataset: Dataset) -> None:
    """U10 F2: a shared plan period's recorded service durations, from its dataset row with the same label.

    Only customer-record uploads carry them. Nothing is attached when the label is missing or not
    unique, so the DES then refuses M/G/c instead of assuming a service-time distribution.
    """
    matches = [row for row in dataset.normalized_json or []
               if isinstance(row, dict) and str(row.get("time", "")) == str(segment.get("time", ""))]
    if len(matches) == 1 and isinstance(matches[0].get("service_samples_hours"), list):
        segment["service_time_source"] = matches[0].get("service_time_source")
        segment["service_samples_hours"] = matches[0]["service_samples_hours"]


def _is_separate_input(row: dict[str, Any]) -> bool:
    return row.get("model_id") == "parallel_mg1" or row.get("queue_structure") == "separate_queues"


def _segments_for(
    scenario: Scenario, dataset: Dataset | None = None, *, service_dataset: Dataset | None = None,
) -> list[dict[str, Any]]:
    """The plan's model inputs per period with its staffing; ``service_dataset`` only adds shared recorded durations."""
    rows = _scenario_rows(scenario)
    snapshot = (scenario.settings_json or {}).get("calculation") or {}
    source = snapshot.get("input_segments")
    if not isinstance(source, list) or len(source) != len(rows):
        raise HTTPException(status_code=422, detail="Scenario calculation inputs are incomplete.")
    segments: list[dict[str, Any]] = []
    for source_row, result_row in zip(source, rows):
        if not isinstance(source_row, dict):
            raise HTTPException(status_code=422, detail="Scenario calculation inputs are invalid.")
        segment = dict(source_row)
        segment["time"] = str(result_row.get("time", source_row.get("time", "Unknown")))
        segment["c"] = int(result_row["c_optimal"])
        if not _is_separate_input(source_row) and (dataset or service_dataset) is not None:
            _attach_recorded_service(segment, cast(Dataset, dataset or service_dataset))
        if _is_separate_input(source_row):
            if dataset is None:
                raise HTTPException(status_code=422, detail="Parallel M/G/1 DES source Dataset is unavailable.")
            segment_id = str(source_row.get("segment_id", ""))
            queue_id = str(source_row.get("queue_id", ""))
            evidence = next(
                (
                    row for row in (dataset.normalized_json or [])
                    if str(row.get("segment_id", "")) == segment_id
                    and str(row.get("queue_id", "")) == queue_id
                ),
                None,
            )
            if evidence is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Missing persisted empirical service evidence for {segment_id}/{queue_id}.",
                )
            for field in (
                "segment_id",
                "queue_id",
                "queue_structure",
                "model_id",
                "server_id",
                "service_time_source",
                "service_samples_hours",
            ):
                if field in evidence:
                    segment[field] = evidence[field]
            if segment.get("c") != 1:
                raise HTTPException(status_code=422, detail="Parallel M/G/1 DES requires one dedicated server per queue.")
        segments.append(segment)
    return segments


def _validation_rows(scenario: Scenario, dataset: Dataset) -> list[dict[str, Any]]:
    """U10 F2: each saved plan row with the model inputs it was calculated with.

    Result rows carry no variance, K or theta, so without these the check would simulate every
    plan as M/M/c. They come from the calculation snapshot, as for the standalone DES.
    """
    rows = _scenario_rows(scenario)
    source = ((scenario.settings_json or {}).get("calculation") or {}).get("input_segments")
    if not isinstance(source, list) or len(source) != len(rows):
        raise HTTPException(status_code=422, detail="Scenario calculation inputs are incomplete.")
    merged: list[dict[str, Any]] = []
    for source_row, row in zip(source, rows):
        item = dict(row)
        if isinstance(source_row, dict):
            item.update({key: source_row[key] for key in ("variance", "K", "theta") if source_row.get(key) is not None})
            if not _is_separate_input(source_row):
                _attach_recorded_service(item, dataset)
        merged.append(item)
    return merged


def _current_valid_dataset_id(db: Session, user: User, analysis: AnalysisProject) -> int | None:
    """Latest successfully processed dataset id, or None when absent (backend.api.current_dataset)."""
    return resolve_current_dataset(db, owner_id=user.id, analysis_id=analysis.id).dataset_id


def _current_dataset(db: Session, user: User, analysis: AnalysisProject) -> Dataset:
    dataset_id = _current_valid_dataset_id(db, user, analysis)
    if dataset_id is None:
        raise HTTPException(
            status_code=404,
            detail="This Analysis has no successfully processed dataset.",
        )
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:  # pragma: no cover - defensive against concurrent deletion
        raise HTTPException(
            status_code=404,
            detail="This Analysis has no successfully processed dataset.",
        )
    return dataset


def _current_segments_for(
    analysis: AnalysisProject, dataset: Dataset
) -> list[dict[str, Any]]:
    records = dataset.normalized_json or []
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=422, detail="This Analysis has no Current evidence.")
    segments: list[dict[str, Any]] = []
    for row in records:
        if not isinstance(row, dict):
            raise HTTPException(status_code=422, detail="Current dataset records are invalid.")
        segment = dict(row)
        segment["time"] = str(row.get("time", row.get("segment_id", "Unknown")))
        if segment.get("model_id") == "parallel_mg1" or segment.get("queue_structure") == "separate_queues":
            try:
                c_value = int(segment.get("c", 1))
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=422,
                    detail="Parallel M/G/1 DES requires one dedicated server per queue.",
                ) from None
            segment["c"] = c_value
            if segment.get("c") != 1:
                raise HTTPException(status_code=422, detail="Parallel M/G/1 DES requires one dedicated server per queue.")
        segments.append(segment)
    _ = analysis
    return segments


def _validate_current_des_date_scope(analysis: AnalysisProject, segments: list[dict[str, Any]]) -> None:
    """Refuse date identities the Current continuous separate DES cannot preserve.

    The existing engine matches segment/queue, without a date key. Validation
    must happen before it can silently choose a date or stitch different days;
    it never filters, replaces or reorders the records passed to that engine.
    """
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues" or not per_date_continuous(setup):
        return
    period_rows: dict[str, list] = {}
    for row in segments:
        period_rows.setdefault(row["time"], []).append(row)
    try:
        days = per_date_days(setup, list(period_rows), period_rows)
        if len(days) != 1:
            raise ValueError("Current DES requires one unambiguous calendar date.")
        _check_current_day_identities(setup, days, period_rows)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Current dataset records are invalid.") from None


def _check_current_day_identities(
    setup: dict[str, Any], days: list[tuple[str, list[tuple[str, str]]]], period_rows: dict[str, list]
) -> None:
    """Raise ValueError for a calendar-invalid date, an unknown operating segment or a repeated
    (date, segment, queue) identity in ``per_date_days`` output (bounded guard d8f89da6; also used by C-PD)."""
    configured = {_segment_window(segment)[0] for segment in setup.get("segments") or []
                  if isinstance(segment, dict)}
    identities: set[tuple[str, str, str]] = set()
    for calendar_date, periods in days:
        datetime.fromisoformat(calendar_date)  # The shared grouper checks label shape, not calendar validity.
        for label, segment_id in periods:
            if segment_id not in configured:
                raise ValueError("Unknown operating segment.")
            for row in period_rows[label]:
                identity = (calendar_date, segment_id, str(row.get("queue_id")))
                if identity in identities:
                    raise ValueError("Duplicate date/segment/queue identity.")
                identities.add(identity)


def _job_matches(job: Job, analysis_id: int, scenario_id: int | None = None) -> bool:
    params = job.params_json or {}
    if params.get("analysis_id") != analysis_id:
        return False
    return scenario_id is None or params.get("scenario_id") == scenario_id


def _latest_job(
    db: Session,
    user: User,
    kind: str,
    analysis_id: int,
    scenario_id: int | None = None,
) -> Job | None:
    jobs = db.execute(
        select(Job)
        .where(Job.user_id == user.id, Job.kind == kind, Job.status == "completed")
        .order_by(Job.id.desc())
    ).scalars()
    return next(
        (job for job in jobs if _job_matches(job, analysis_id, scenario_id)),
        None,
    )


def _job_out(job: Job | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "params": job.params_json or {},
        "result": job.result_json,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
    }


def _encoded_size(result: dict[str, Any]) -> int:
    """Bytes of a result as stored: the size rule ``_save_job`` applies to ``result_jsonb_max_bytes``."""
    return len(json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf-8"))


def _save_job(
    db: Session,
    user: User,
    kind: str,
    analysis: AnalysisProject,
    scenario: Scenario | None,
    params: dict[str, Any],
    result: dict[str, Any],
    settings: Settings,
    dataset: Dataset,
) -> Job:
    """Persist workflow evidence with the identity of every row it was computed from.

    ``dataset`` is the dataset row the computation read: the Current dataset for a Current kind,
    and for a scenario-bound kind the row the scenario was verified against.
    """
    if kind not in WORKFLOW_KINDS:
        raise ValueError("Unknown workflow evidence kind.")
    if scenario is not None and scenario.dataset_id != dataset.id:
        raise ValueError("Workflow evidence must record the dataset its scenario was verified against.")
    if scenario is not None and _generation_enforced():
        # G5 (spec 2026-09-26 §7): under enforcement, evidence is never stored for a scenario whose
        # verified dataset generation is not the row being stamped.
        binding = _recorded_generation(scenario.dataset_generation)
        if binding is None or binding != dataset.generation:
            raise HTTPException(status_code=409, detail=SCENARIO_PROVENANCE_DETAIL)
    if _encoded_size(result) > settings.result_jsonb_max_bytes:
        raise HTTPException(
            status_code=413,
            detail="Workflow evidence is too large. Reduce the playback event cap.",
        )
    now = datetime.now(timezone.utc)
    if scenario is None:
        scenario_id: int | None = None
        resolved_dataset_id: int | None = dataset.id
    else:
        scenario_id = scenario.id
        resolved_dataset_id = scenario.dataset_id
    job = Job(
        user_id=user.id,
        kind=kind,
        status="completed",
        params_json={
            "analysis_id": analysis.id,
            "scenario_id": scenario_id,
            "dataset_id": resolved_dataset_id,
            "engine_version": ENGINE_VERSION,
            **params,
            "setup_hash": _setup_fingerprint(analysis.queue_setup_json),
            # G3: the generation of each row read, written after the caller's params so no caller
            # value can replace it. A Current kind reads no scenario and records null.
            "scenario_generation": scenario.generation if scenario is not None else None,
            "dataset_generation": dataset.generation,
        },
        result_json=result,
        tenant_id=user.tenant_id,
        finished_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _selected_scenario(
    db: Session, user: User, analysis: AnalysisProject
) -> tuple[Scenario | None, Job | None]:
    scenario, _, selection = _selected_scenario_and_dataset(db, user, analysis)
    return scenario, selection


def _selected_scenario_and_dataset(
    db: Session, user: User, analysis: AnalysisProject
) -> tuple[Scenario | None, Dataset | None, Job | None]:
    """The selected verified scenario with the dataset row it was verified against, if any."""
    selection = _latest_job(db, user, "workflow_selection", analysis.id)
    if selection is None:
        return None, None, None
    scenario_id = (selection.params_json or {}).get("scenario_id")
    if not isinstance(scenario_id, int):
        return None, None, selection
    try:
        scenario, dataset = _own_verified_scenario_and_dataset(db, user, analysis, scenario_id)
    except HTTPException:
        return None, None, selection
    if _selection_binding_problem(selection, scenario) is not None:
        return None, None, selection
    return scenario, dataset, selection


def _selection_binding_problem(selection: Job, scenario: Scenario) -> str | None:
    """G5 (spec 2026-09-26 §8): why a selection does not bind to the scenario row it names.

    Under enforcement a selection binds only to the generation it recorded, so a scenario saved
    later under the same id is not the one selected. None when it binds, or when enforcement is off.
    """
    if not _generation_enforced():
        return None
    recorded = _recorded_generation((selection.params_json or {}).get("scenario_generation"))
    if recorded is None:
        return SELECTION_GENERATION_UNRECORDED_DETAIL
    if recorded != scenario.generation:
        return SELECTED_PLAN_REPLACED_DETAIL
    return None


def _selection_evidence(
    db: Session, user: User, analysis: AnalysisProject, selection: Job | None
) -> dict[str, Any] | None:
    """4f/5e: why the recorded selection does or does not yield the selected scenario.

    It makes the same two decisions ``_selected_scenario_and_dataset`` makes, from the same
    functions, so a withheld scenario always has a reason here and a returned one is CURRENT. Only
    the scenario id, status and reasons are exposed: no scenario or result payload is restored.
    """
    if selection is None:
        return None
    subject = str(ArtifactRef("job:workflow_selection", selection.id))
    scenario_id = (selection.params_json or {}).get("scenario_id")
    if not isinstance(scenario_id, int):
        reason = Reason(ReasonCode.REFERENCE_UNRECORDED, subject, "The selection records no scenario id.")
        return {"scenario_id": None, **_evidence_fields(reason.status, (reason,))}
    evidence = _scenario_evidence(db, user, analysis, scenario_id)
    status, reasons = evidence.status, evidence.reasons
    if evidence.refusal is None and evidence.scenario is not None:
        problem = _selection_binding_problem(selection, evidence.scenario)
        if problem is not None:
            code = (ReasonCode.GENERATION_UNRECORDED if problem == SELECTION_GENERATION_UNRECORDED_DETAIL
                    else ReasonCode.GENERATION_MISMATCH)
            reason = Reason(code, subject, problem)
            status, reasons = reason.status, (reason,)
    return {"scenario_id": scenario_id, **_evidence_fields(status, reasons)}


def _require_selection_dataset_generation(selection: Job | None, dataset: Dataset) -> None:
    """G6 (spec 2026-09-26 G-T7, decision D2): under enforcement a Decision is produced only when the
    selection's recorded dataset generation is the verified dataset row's.

    The selection binding above checks only the scenario token. A Decision records its selection,
    so one produced under a selection whose dataset token is unrecorded or different would be
    stored and then never served. Both Decision endpoints call this last, immediately before
    persisting, so every existing refusal keeps its status and message. Off, nothing is checked.
    """
    if not _generation_enforced():
        return
    params = (selection.params_json if selection is not None else None) or {}
    recorded = _recorded_generation(params.get("dataset_generation"))
    if recorded is None:
        raise HTTPException(status_code=409, detail=SELECTION_DATASET_GENERATION_UNRECORDED_DETAIL)
    if recorded != dataset.generation:
        raise HTTPException(status_code=409, detail=SELECTION_DATASET_GENERATION_MISMATCH_DETAIL)


# ── D7 + Step 5: persisted evidence must resolve to live, in-scope dependencies ──

_NOT_CONSULTED = "<not consulted on the persisted-evidence path>"


def _current_evidence_policy(*, selected_context: bool = False, setup: dict[str, Any] | None = None) -> EvidencePolicy:
    """The version knowledge applied to persisted workflow evidence: recorded job identity only.

    D7 (Step 3) and Step 5 are dataset-identity and dependency-integrity rules. The recorded
    workflow engine version belongs to the separately authorized versioning phase, so
    ``workflow_engine`` stays unset.

    ``current_des_accounting`` is set by C-PD (owner decision OD-C4 (i), 2026-11-02): a
    ``workflow_des_current`` job with separate-lines rows is current only when its params record
    ``current_des_basis = CURRENT_DES_BASIS`` (``"current_break_windows_v5"``), which ``run_des_current``
    writes on every separate-lines run: per-date files are simulated one day per date and stored compactly
    for two or more dates (C-PD-C, OD-C15 (i)), closed lanes are dated (K-A6-3, OD-K63-2 (i)), new
    service pauses in the Setup's uploaded break windows (PR58), and busy time and Wq use the fixed-horizon
    accounting (D2, owner 2026-11-17). ``per_date_days_v1``, ``per_date_days_v2``, ``per_date_days_v3`` and
    ``current_break_windows_v4`` are historical whatever the Setup (D2 removed the K-PR58-4 no-break
    exemption); ``setup`` is accepted for its callers and no longer consulted. Separate-lines Current DES
    jobs with no marker (main's guard era) are not Current either. Historical jobs need one rerun. The hook
    applies to no other kind and to no shared-lines result (``evidence_status.job_record``).

    ``job_engine`` and ``selected_des_basis`` name the values the backend actually records
    (``workflow.py`` writes exactly two ``params.engine`` values and two ``result.execution``
    values). Listing them is a statement of recorded fact, not a new version policy: it makes a
    job carrying an *unrecognized* engine or basis fail closed, and changes nothing for the
    jobs the current code writes.

    The scenario families stay sentinels. Step 5 resolves a scenario reference for existence,
    scope, chronology and its own dataset identity, and deliberately applies no engine or schema
    rule to it (that is plan Step 9); ``_scenario_evidence_record`` therefore records no version
    requirement, so these families are never read. A caller that did reach one would fail closed
    instead of passing silently.

    G5: ``generation_kinds`` enables both generation-bearing kinds only while
    ``GENERATION_ENFORCEMENT_ENABLED`` is on. Off, it stays empty and no token is consulted.
    """
    sentinel = VersionFamily.of(_NOT_CONSULTED, current={_NOT_CONSULTED})
    accounting_current = {CURRENT_DES_BASIS}
    return EvidencePolicy(
        scenario_schema=sentinel,
        separate_plan_engine=sentinel,
        schema1_engine=sentinel,
        job_kind=VersionFamily.of("workflow job kind", current=WORKFLOW_KINDS),
        job_engine=VersionFamily.of(
            "selected-plan job engine", current={SELECTED_DES_ENGINE, SELECTED_MC_ENGINE}),
        selected_des_basis=VersionFamily.of(
            "selected-plan DES basis",
            current={SELECTED_DES_PER_PERIOD_EXECUTION, SELECTED_DES_CONTINUOUS_DAY_EXECUTION}),
        workflow_engine=None,
        current_des_accounting=AccountingRequirement(
            VersionFamily.of("Current DES accounting", current=accounting_current,
                             historical=CURRENT_DES_BASIS_HISTORICAL - accounting_current),
            CURRENT_DES_BASIS_KEY, frozenset({"workflow_des_current"})),
        generation_kinds=GENERATION_KINDS if _generation_enforced() else frozenset(),
        selected_load_method=VersionFamily.of("selected-load method", current={SELECTED_LOAD_METHOD}),
        selected_load_context=selected_context,
    )


def _evidence_context(db: Session, user: User, analysis: AnalysisProject) -> CurrentContext:
    """What is current for this analysis, read from stored rows only."""
    setup = analysis.queue_setup_json or {}
    resolution = resolve_current_dataset(db, owner_id=user.id, analysis_id=analysis.id)
    return CurrentContext(
        analysis_id=analysis.id,
        owner_id=user.id,
        current_dataset_id=resolution.dataset_id,
        setup_fingerprint=_setup_fingerprint(analysis.queue_setup_json),
        setup_queue_type=_SETUP_QUEUE_TYPE.get(setup.get("queue_structure")),
    )


def _recorded_id(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dataset_dependency(db: Session, dataset_id: int) -> Dependency:
    """Resolve a job's recorded dataset id. A deleted dataset resolves to nothing.

    The live row's generation is supplied (G5); the classifier consults it only for the kinds
    the policy enables.
    """
    ref = ArtifactRef("dataset", dataset_id)
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        return Dependency(ref, exists=False)
    return Dependency(ref, True, dataset.user_id, dataset.analysis_id, dataset.created_at,
                      generation=dataset.generation)


def _job_dependency(
    db: Session, ref: ArtifactRef, policy: EvidencePolicy, seen: frozenset[int]
) -> Dependency:
    """Resolve one job link. Anything unresolvable is absent, never assumed current."""
    job = db.get(Job, ref.id) if ref.id is not None else None
    if job is None or f"job:{job.kind}" != ref.kind or job.id in seen:
        # A missing row, a link pointing at another kind, or a cycle: fail closed.
        return Dependency(ref, exists=False)
    params = job.params_json or {}
    return Dependency(
        ref, True, job.user_id, _recorded_id(params.get("analysis_id")), job.created_at,
        record=_job_evidence_record(db, job, policy, seen | {job.id}),
    )


def _scenario_evidence_record(db: Session, scenario: Scenario, policy: EvidencePolicy) -> EvidenceRecord:
    """Recorded identity of a saved Scenario, for use as a job's resolved dependency.

    Step 5 asks one question of a referenced scenario: is it a real, in-scope record that could
    have produced the job that names it? So this record carries owner, analysis, creation time,
    the dataset it was calculated on (resolved in turn) and its recorded Setup binding —
    ``setup_hash`` for a schema-2 plan, the snapshot queue type for schema 1, exactly as
    ``_scenario_setup_problem`` reads them.

    It records **no version requirement**. Whether a scenario's recorded engine or schema is
    still current is plan Step 9's decision; asserting one here would retire stored plans under
    a rule this step was not authorized to make. A scenario's own eligibility for selection is
    enforced where it always was, in ``_own_verified_scenario``.

    G5: when the policy enables dataset generations, the record carries the dataset generation the
    scenario's save verified, exactly as stored. It is built here rather than through
    ``evidence_status.scenario_record``, which would add the version requirements refused above.
    """
    snapshot = (scenario.settings_json or {}).get("calculation") or {}
    if snapshot.get("schema_version") == 2:
        setup = SetupBinding("hash", recorded_text(snapshot.get("setup_hash")))
    else:
        setup = SetupBinding("queue_type", _legacy_snapshot_queue_type(snapshot))
    dataset_id = _recorded_id(scenario.dataset_id)
    dependencies = [_dataset_dependency(db, dataset_id)] if dataset_id is not None else []
    generations: tuple[GenerationRequirement, ...] = ()
    if dataset_id is not None and "dataset" in policy.generation_kinds:
        generations = (GenerationRequirement(ArtifactRef("dataset", dataset_id), scenario.dataset_generation),)
    return EvidenceRecord(
        ref=ArtifactRef("scenario", scenario.id), owner_id=scenario.user_id,
        analysis_id=scenario.analysis_id, created_at=scenario.created_at,
        dataset_id=dataset_id, setup=setup, versions=(),
        dependencies=tuple(dependencies), generations=generations,
    )


def _scenario_dependency(db: Session, ref: ArtifactRef, policy: EvidencePolicy) -> Dependency:
    """Resolve a job's recorded scenario id. A deleted scenario resolves to nothing.

    The live row's generation is supplied (G5); the classifier consults it only for the kinds
    the policy enables.
    """
    scenario = db.get(Scenario, ref.id) if ref.id is not None else None
    if scenario is None:
        return Dependency(ref, exists=False)
    return Dependency(
        ref, True, scenario.user_id, scenario.analysis_id, scenario.created_at,
        record=_scenario_evidence_record(db, scenario, policy), generation=scenario.generation,
    )


def _job_evidence_record(
    db: Session, job: Job, policy: EvidencePolicy, seen: frozenset[int]
) -> EvidenceRecord:
    """A stored job's recorded identity with its references resolved against the database.

    The dataset, scenario and job links a job actually records are resolved. A reference of any
    other kind is left unresolved, which the classifier reports as unassessed (fail closed).
    """
    params = job.params_json or {}
    result = job.result_json or {}
    dependencies: list[Dependency] = []
    dataset_id = _recorded_id(params.get("dataset_id"))
    if dataset_id is not None:
        dependencies.append(_dataset_dependency(db, dataset_id))
    for ref in job_references(job.kind, params, result, policy=policy).refs:
        if ref.kind.startswith("job:"):
            dependencies.append(_job_dependency(db, ref, policy, seen))
        elif ref.kind == "scenario":
            dependencies.append(_scenario_dependency(db, ref, policy))
    return job_record(
        job_id=job.id, kind=job.kind, status=job.status, owner_id=job.user_id,
        created_at=job.created_at, params=params, result=result, policy=policy,
        dependencies=dependencies,
    )


MISSING_DEPENDENCY_DETAIL = (
    "Evidence references a record that no longer exists or is not this Analysis's. "
    "Rerun the affected step."
)
# G5: the refusal when the only cause is an unrecorded generation (text approved 2026-09-29).
# MISSING_DEPENDENCY_DETAIL would claim that a row which may still exist no longer does.
GENERATION_UNRECORDED_DETAIL = (
    "Evidence has no recorded generation identity and cannot be verified. Rerun the affected step."
)


def require_dependencies_current(
    db: Session, user: User, analysis: AnalysisProject, *jobs: Job
) -> None:
    """Refuse a chain whose stored evidence no longer resolves to live, in-scope dependencies.

    The same rule ``_current_evidence`` applies to the workflow slots, so a broken reference
    cannot be rejected on the Simulate page and still support a Decision or a final report.
    """
    context = _evidence_context(db, user, analysis)
    selected_context = False
    if (analysis.queue_setup_json or {}).get("queue_structure") == "separate_queues":
        scenario, _, _ = _selected_scenario_and_dataset(db, user, analysis)
        selected_context = scenario is not None
    policy = _current_evidence_policy(selected_context=selected_context, setup=analysis.queue_setup_json or {})
    for job in jobs:
        assessment = _assess_evidence(db, job, context, policy)
        if not assessment.is_current:
            raise HTTPException(status_code=409, detail=_dependency_refusal_detail(assessment))


def _root_reasons(assessment: EvidenceAssessment) -> list[Reason]:
    """Every reason in an assessment and its upstream assessments, less the derived UPSTREAM_* ones.

    In a fixed order (each assessment's own reasons are sorted), without repeats.
    """
    found = [reason for reason in assessment.reasons if not reason.code.name.startswith("UPSTREAM_")]
    for upstream in assessment.dependencies:
        found += [reason for reason in _root_reasons(upstream) if reason not in found]
    return found


def _root_causes(assessment: EvidenceAssessment) -> set[ReasonCode]:
    return {reason.code for reason in _root_reasons(assessment)}


_GENERATION_CODES = frozenset({ReasonCode.GENERATION_UNRECORDED, ReasonCode.GENERATION_MISMATCH})
_OUT_OF_SCOPE_CODES = frozenset({ReasonCode.OUT_OF_SCOPE, ReasonCode.DEPENDENCY_OUT_OF_SCOPE})
_SUBJECT_LABELS = {
    "job:workflow_selection": "selection",
    "job:workflow_des": "DES run",
    "job:workflow_mc": "Monte Carlo run",
    "job:workflow_validation": "validation run",
    "job:workflow_decision": "Decision",
    "job:workflow_des_current": "Current DES run",
    "job:workflow_mc_current": "Current Monte Carlo run",
    "job:workflow_validation_current": "Current validation run",
}
_SUBJECT = re.compile(r"(?P<kind>\S+) (?:(?P<id>\d+)|\(unrecorded id\))")


def _describe_subject(subject: str) -> str:
    """``dataset 12`` -> ``dataset #12``; ``job:workflow_des 40`` -> ``DES run #40``."""
    match = _SUBJECT.fullmatch(subject)
    if match is None:
        return subject
    label = _SUBJECT_LABELS.get(match["kind"], match["kind"])
    return f"{label} #{match['id']}" if match["id"] is not None else f"{label} (unrecorded id)"


def _named_subjects(reasons: list[Reason], codes: frozenset[ReasonCode]) -> str:
    return ", ".join(dict.fromkeys(_describe_subject(reason.subject) for reason in reasons if reason.code in codes))


def _dependency_refusal_detail(assessment: EvidenceAssessment) -> str:
    """5d: the 409 detail naming the record a refused chain depends on.

    A record that no longer exists, is not this Analysis's, or was created after the evidence that
    cites it is named as such. Only when none is, the chain's other causes are named with the
    classifier's own wording, so a stale dataset or Setup is never called deleted. Generation
    refusals keep their approved texts (G5, G6), and a refusal without a recorded reason keeps
    the generic one.
    """
    reasons = _root_reasons(assessment)
    codes = {reason.code for reason in reasons}
    if codes == {ReasonCode.GENERATION_UNRECORDED}:
        return GENERATION_UNRECORDED_DETAIL
    if not reasons or codes & _GENERATION_CODES:
        return MISSING_DEPENDENCY_DETAIL
    sentences = []
    deleted = _named_subjects(reasons, frozenset({ReasonCode.DEPENDENCY_MISSING}))
    if deleted:
        sentences.append(f"Evidence references records that no longer exist: {deleted}.")
    outside = _named_subjects(reasons, _OUT_OF_SCOPE_CODES)
    if outside:
        sentences.append(f"Evidence references records that are not this Analysis's: {outside}.")
    later = _named_subjects(reasons, frozenset({ReasonCode.DEPENDENCY_CREATED_AFTER}))
    if later:
        sentences.append(f"Evidence references records created after the evidence that cites them: {later}.")
    if not sentences:
        causes = "; ".join(f"{_describe_subject(reason.subject)}: {reason.detail.rstrip('.')}" for reason in reasons)
        sentences.append(f"Evidence is not current: {causes}.")
    return " ".join(sentences) + " Rerun the affected step."


def _assess_evidence(
    db: Session, job: Job, context: CurrentContext, policy: EvidencePolicy
) -> EvidenceAssessment:
    return classify(_job_evidence_record(db, job, policy, frozenset({job.id})), context)


def _evidence_is_current(
    db: Session, job: Job, context: CurrentContext, policy: EvidencePolicy
) -> bool:
    """A stored job is current evidence only on the current dataset with live, in-scope links.

    D7 (Step 3) established this for the Current kinds. Step 5 applies the same resolution to
    every persisted kind, so a reference that is missing, out of scope, unrecorded or newer than
    the job that cites it cannot support a current result through any endpoint.
    """
    return _assess_evidence(db, job, context, policy).is_current


def _current_evidence(
    db: Session, user: User, analysis: AnalysisProject
) -> dict[str, Any]:
    scenario, scenario_dataset, selection = _selected_scenario_and_dataset(db, user, analysis)
    scenario_id = scenario.id if scenario is not None else None
    full_day = _eligible_full_day_run(db, user, analysis, scenario, scenario_dataset)
    context = _evidence_context(db, user, analysis)
    policy = _current_evidence_policy(selected_context=(
        scenario is not None and (analysis.queue_setup_json or {}).get("queue_structure") == "separate_queues"),
        setup=analysis.queue_setup_json or {})

    def current(job: Job | None) -> Job | None:
        """One rule for every slot, scenario-bound and Current-mode alike.

        A matching Setup is not enough. D7 (Step 3) added the recorded dataset; Step 5 adds the
        rest of the chain: the dataset, scenario and linked jobs a job names must still exist,
        be this analysis's and this owner's, and be no newer than the job itself -- an id freed
        by a deletion can be handed to a later record, and evidence computed before that record
        was saved is not evidence about it.
        """
        if job is None:
            return None
        return job if _evidence_is_current(db, job, context, policy) else None

    des = current(_latest_job(db, user, "workflow_des", analysis.id, scenario_id)) if scenario_id else None
    des_current = current(_latest_job(db, user, "workflow_des_current", analysis.id))
    mc_current = current(_latest_job(db, user, "workflow_mc_current", analysis.id))
    mc = current(_latest_job(db, user, "workflow_mc", analysis.id, scenario_id)) if scenario_id else None
    allowance = _shared_arrival_allowance(analysis)
    if mc is not None:
        if allowance:
            if full_day is None or not _arrival_cutoff_check_matches(mc.params_json or {}, full_day):
                mc = None
        elif (mc.params_json or {}).get("arrival_allowance_minutes"):
            mc = None
    validation = (
        current(_latest_job(db, user, "workflow_validation", analysis.id, scenario_id))
        if scenario_id
        else None
    )
    validation_current = current(_latest_job(db, user, "workflow_validation_current", analysis.id))
    selected_id = (selection.params_json or {}).get("scenario_id") if selection else None
    raw_decision = (
        _latest_job(db, user, "workflow_decision", analysis.id, selected_id)
        if isinstance(selected_id, int)
        else None
    )
    decision = raw_decision if scenario_id else None
    decision_stale = False
    if raw_decision is not None and not _evidence_is_current(db, raw_decision, context, policy):
        # Step 5: a Decision whose recorded selection, DES, MC or validation reference no longer
        # resolves is not a current Decision, whatever its Setup hash says.
        decision = None
        # `decision_stale` asks for the selected plan's Decision to be generated again. With no
        # eligible selected scenario there is no plan to generate one for, so the flag keeps its
        # established meaning (a changed Setup) instead of asking for a regeneration that could
        # never clear it.
        decision_stale = scenario_id is not None or not _job_setup_current(raw_decision, analysis)
    if decision is not None:
        stored = decision.result_json or {}
        references = stored.get("evidence_ids") or {}
        if stored.get("basis") == FULL_DAY_BASIS:
            # OD-UX-13: current while its selection, Many variations job and full-day run are today's,
            # and the run is no newer than the Decision (an id freed by a deletion can be reused).
            decision_stale = (
                references.get("selection") != (selection.id if selection else None)
                or references.get("mc") != (mc.id if mc else None)
                or full_day is None
                or references.get("continuous") != full_day.id
                or full_day.created_at > decision.created_at
                or (bool(allowance) and stored.get("arrival_run_token")
                    != (full_day.params_json or {}).get("arrival_run_token"))
            )
        else:
            decision_stale = (
                references.get("selection") != (selection.id if selection else None)
                or references.get("des") != (des.id if des else None)
                or references.get("validation") != (validation.id if validation else None)
                # "Full-day run first": with an eligible full-day run a new Decision would use it.
                or full_day is not None
                or bool(allowance)
            )
        if decision_stale:
            decision = None
    return {
        "analysis_id": analysis.id,
        "selection": _job_out(selection),
        "selection_evidence": _selection_evidence(db, user, analysis, selection),
        "scenario": {
            "id": scenario.id,
            "name": scenario.name,
            "dataset_id": scenario.dataset_id,
            "provenance": "verified_snapshot",
            # The page routes a schema-v2 Separate plan to its own view.
            "settings": scenario.settings_json or {},
        } if scenario else None,
        "des": _job_out(des),
        "des_current": _job_out(des_current),
        "mc": _job_out(mc),
        "mc_current": _job_out(mc_current),
        "validation": _job_out(validation),
        "validation_current": _job_out(validation_current),
        "decision": _job_out(decision),
        "decision_stale": decision_stale,
        # OD-UX-13: which checks a new Decision uses, so the page runs the right ones.
        "decision_basis": FULL_DAY_BASIS if full_day is not None or allowance else PERIOD_BASIS,
        "full_day_run_id": full_day.id if full_day is not None else None,
        **({"arrival_allowance_minutes": allowance} if allowance else {}),
    }


def current_decision_for_report(
    db: Session, user: User, analysis_id: int, scenario_id: int
) -> dict[str, Any] | None:
    analysis = own_analysis(db, user, analysis_id)
    evidence = _current_evidence(db, user, analysis)
    scenario = evidence.get("scenario")
    decision = evidence.get("decision")
    if not scenario or scenario.get("id") != scenario_id or not decision:
        return None
    result = decision.get("result")
    return result if isinstance(result, dict) else None


@router.get("/{analysis_id}/workflow")
def get_workflow(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return _current_evidence(db, user, own_analysis(db, user, analysis_id))


def _separate_validation_verdict(
    required_pairs: list[tuple[str, str]],
    mc_rows_by_pair: dict[tuple[str, str], dict[str, Any]],
    failure_cap: float,
    *,
    use_exact_counts: bool = False,
) -> dict[str, Any]:
    """Aggregate per-queue validation verdicts with FAIL > insufficient > PASS.

    Each required (time, queue_id) pair is evaluated only against its own MC
    row. No pooled or averaged failure rate is computed. Missing, unsupported,
    errored, or inadequate rows make the overall evidence insufficient, never
    a pass and never zero.
    Selected-plan callers compare exact MC counts; Current keeps its existing
    display-rate comparison unless explicitly requested otherwise.
    """
    failed: list[tuple[str, str]] = []
    inadequate: list[tuple[str, str]] = []
    rows: list[dict[str, Any]] = []
    for key in required_pairs:
        time_label, queue_id = key
        mc = mc_rows_by_pair.get(key)
        if mc is None:
            inadequate.append(key)
            continue
        failure_rate = mc.get("mc_failure_rate", mc.get("failure_rate"))
        adequate = mc.get("mc_failure_rate_adequate", mc.get("failure_rate_adequate"))
        comparison_rate = failure_rate
        if use_exact_counts:
            failures, trials = mc.get("failure_count"), mc.get("trials_completed")
            if (isinstance(failures, int) and not isinstance(failures, bool)
                    and isinstance(trials, int) and not isinstance(trials, bool)
                    and trials > 0 and 0 <= failures <= trials):
                comparison_rate = failures / trials
            else:
                comparison_rate = None
        verdict = "pass"
        if (
            mc.get("simulation_supported") is not True
            or not _finite_non_negative(failure_rate)
            or adequate is not True
            or comparison_rate is None
        ):
            verdict = "inadequate"
            inadequate.append(key)
        elif float(cast(int | float, comparison_rate)) > failure_cap:
            verdict = "fail"
            failed.append(key)
        rows.append({
            "time": time_label,
            "queue_id": queue_id,
            "selected_model": mc.get("selected_model"),
            "mc_failure_rate": failure_rate,
            "mc_failure_rate_adequate": adequate,
            "failure_rate_cap": failure_cap,
            "validation_verdict": verdict,
        })
    if failed:
        status = "fail"
    elif inadequate:
        status = "insufficient"
    else:
        status = "pass"
    return {"status": status, "failed": failed, "inadequate": inadequate,
            "total": len(required_pairs), "results": rows}


@router.post("/{analysis_id}/workflow/selection")
def select_scenario(
    analysis_id: int,
    payload: SelectionRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    scenario, dataset = _own_verified_scenario_and_dataset(db, user, analysis, payload.scenario_id)
    job = _save_job(
        db, user, "workflow_selection", analysis, scenario, {},
        {"scenario_id": scenario.id, "scenario_name": scenario.name}, settings, dataset,
    )
    return {"selection": _job_out(job)}


def _require_selection(
    db: Session, user: User, analysis: AnalysisProject
) -> tuple[Scenario, Dataset]:
    scenario, dataset, _ = _selected_scenario_and_dataset(db, user, analysis)
    if scenario is None or dataset is None:
        raise HTTPException(status_code=409, detail="Select a Scenario in Compare first.")
    return scenario, dataset


@router.post(
    "/{analysis_id}/workflow/simulation/des",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_des(
    analysis_id: int,
    payload: WorkflowDesRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    scenario, dataset = _require_selection(db, user, analysis)
    result = simulate_segments_with_trace(
        _segments_for(scenario, dataset),
        sim_hours=payload.sim_hours,
        queue_overload_threshold=payload.queue_overload_threshold,
        max_events=payload.max_events,
        seed=payload.seed,
        carryover=payload.carryover,
        queue_setup=analysis.queue_setup_json,
    )
    result["summary"] = _run_summary(result)
    job = _save_job(
        db, user, "workflow_des", analysis, scenario,
        payload.model_dump(), result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


@router.post(
    "/{analysis_id}/workflow/simulation/des/current",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_des_current(
    analysis_id: int,
    payload: WorkflowDesRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    dataset = _current_dataset(db, user, analysis)
    segments = _current_segments_for(analysis, dataset)
    setup = analysis.queue_setup_json or {}
    separate = setup.get("queue_structure") == "separate_queues"
    per_date_dates: int | None = None
    if (separate and per_date_continuous(setup)
            and all(row.get("service_time_source") == "empirical" for row in segments)):
        # C-PD (OD-C1 (a)) supersedes the bounded single-date guard here (OD-C8 (i)): every date is simulated.
        result, per_date_dates = _run_current_per_date_des(segments, setup, payload)
    else:
        # Outside the C-PD gate the bounded guard (d8f89da6) applies unchanged.
        _validate_current_des_date_scope(analysis, segments)
        result = simulate_segments_with_trace(
            segments,
            sim_hours=payload.sim_hours,
            queue_overload_threshold=payload.queue_overload_threshold,
            max_events=payload.max_events,
            seed=payload.seed,
            carryover=payload.carryover,
            queue_setup=analysis.queue_setup_json,
        )
    result["provenance"] = "CURRENT"
    result["summary"] = _run_summary(result)
    if per_date_dates is not None:
        size = _encoded_size(result)
        if size > settings.result_jsonb_max_bytes:
            # OD-C7 (iii): refused with its own reason before anything is stored; other paths keep _save_job's 413.
            raise HTTPException(status_code=413, detail=CURRENT_PER_DATE_TOO_LARGE_DETAIL.format(
                dates=per_date_dates, size_bytes=size, limit_bytes=settings.result_jsonb_max_bytes))
    params = payload.model_dump()
    if separate:
        # OD-C4 (i): only separate-lines Current DES jobs carrying this marker are Current evidence.
        params = {**params, CURRENT_DES_BASIS_KEY: CURRENT_DES_BASIS}
    job = _save_job(
        db, user, "workflow_des_current", analysis, None,
        params, result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


def _current_per_date_groups(
    segments: list[dict[str, Any]], setup: dict[str, Any]
) -> list[tuple[str, list[dict[str, Any]]]]:
    """The Current records of a per-date separate-lines analysis, one ``(date, records)`` per calendar date.

    Grouping is ``per_date_days`` (the B13 rule for plans); its ValueError names the period, or the date and
    segment (OD-C5 (i)). The bounded guard's identity checks stay in force (OD-C8 (i)): an unknown segment
    would be dropped silently by the engine, and an invalid calendar date or a repeated identity is not one
    day per date; they raise ``_InvalidCurrentRecords``. Records keep their stored order within a date.
    """
    labels = list(dict.fromkeys(str(row.get("time")) for row in segments))
    rows_by_label: dict[str, list] = {label: [] for label in labels}
    for row in segments:
        rows_by_label[str(row.get("time"))].append(row)
    groups = per_date_days(setup, labels, rows_by_label)
    try:
        _check_current_day_identities(setup, groups, rows_by_label)
    except (TypeError, ValueError):
        raise _InvalidCurrentRecords from None
    days = []
    for date, items in groups:
        date_labels = {label for label, _ in items}
        days.append((date, [row for row in segments if str(row.get("time")) in date_labels]))
    return days


class _InvalidCurrentRecords(Exception):
    """Current records that fail the bounded guard's identity checks (HTTP 422 "records are invalid")."""


def _run_current_per_date_des(
    segments: list[dict[str, Any]], setup: dict[str, Any], payload: WorkflowDesRequest
) -> tuple[dict[str, Any], int]:
    """C-PD option (a): a per-date separate-lines Current run simulates each calendar date as its own day.

    A date without records for a configured segment, an unreadable period or invalid records refuse the
    whole run with HTTP 422 and nothing is stored (OD-C5 (i), OD-C8 (i)). Date ``i`` uses
    ``date_seed(seed, i)``, so one date keeps the request's seed.

    C-PD-C: one date keeps the full C-PD result (OD-C10 (i)). Two or more dates are stored compactly
    (OD-C9 C-rows) with per-date fingerprints; each date's detail is regenerated on request from
    ``seed_used`` (OD-C11 (i)). A null request seed is replaced by a server-drawn seed recorded as
    ``result.seed_used``; ``params.seed`` keeps the request's value (OD-C12 (i)). Returns the result and
    the number of dates.
    """
    try:
        days = _current_per_date_groups(segments, setup)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except _InvalidCurrentRecords:
        raise HTTPException(status_code=422, detail="Current dataset records are invalid.") from None
    if len(days) < 2:
        return simulate_parallel_days_with_trace(
            days, setup, payload.sim_hours, [date_seed(payload.seed, index) for index in range(len(days))],
            payload.max_events,
        ), len(days)
    seed_used = payload.seed if payload.seed is not None else secrets.randbelow(2**31)
    result = simulate_parallel_days_compact(
        days, setup, payload.sim_hours, [date_seed(seed_used, index) for index in range(len(days))],
        payload.max_events,
    )
    if result.get("execution") == CURRENT_PER_DATE_DAYS_COMPACT_EXECUTION:
        result["seed_used"] = seed_used
    return result, len(days)


def _strict_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@router.get(
    "/{analysis_id}/workflow/simulation/des/current/days/{date}",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def get_des_current_day(
    analysis_id: int,
    date: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """C-PD-C day detail (spec 2026-11-02 §6.7): one date of the current compact Current DES run, regenerated.

    The job is the one GET workflow serves as ``des_current`` (latest completed, and current by
    ``_evidence_is_current``). Its date is re-simulated from the stored dataset, Setup, ``sim_hours``,
    ``max_events`` and ``date_seed(seed_used, index)``, and served only when its rows, trace and day totals
    match the stored fingerprints (OD-C13 (i): otherwise 409, nothing served). Nothing is stored.
    """
    analysis = own_analysis(db, user, analysis_id)
    job = _latest_job(db, user, "workflow_des_current", analysis.id)
    if job is None or not _evidence_is_current(db, job, _evidence_context(db, user, analysis),
                                               _current_evidence_policy(setup=analysis.queue_setup_json or {})):
        raise HTTPException(status_code=404, detail=CURRENT_DAY_DETAIL_NOT_FOUND_DETAIL)
    stored = job.result_json or {}
    params = job.params_json or {}
    raw_days = stored.get("days")
    stored_days: list[Any] = raw_days if isinstance(raw_days, list) else []
    index = next((i for i, day in enumerate(stored_days) if isinstance(day, dict) and day.get("date") == date), None)
    if stored.get("execution") != CURRENT_PER_DATE_DAYS_COMPACT_EXECUTION or index is None:
        raise HTTPException(status_code=404, detail=CURRENT_DAY_DETAIL_NOT_FOUND_DETAIL)
    stored_day = stored_days[index]
    seed_used = _strict_int(stored.get("seed_used"))
    max_events = _strict_int(params.get("max_events"))
    sim_hours = params.get("sim_hours")
    dataset_id = _recorded_id(params.get("dataset_id"))
    dataset = db.get(Dataset, dataset_id) if dataset_id is not None else None
    if (seed_used is None or max_events is None or dataset is None
            or not isinstance(sim_hours, (int, float)) or isinstance(sim_hours, bool)):
        raise HTTPException(status_code=409, detail=CURRENT_DAY_DETAIL_MISMATCH_DETAIL)
    setup = analysis.queue_setup_json or {}
    try:
        groups = _current_per_date_groups(_current_segments_for(analysis, dataset), setup)
    except (ValueError, _InvalidCurrentRecords, HTTPException):
        raise HTTPException(status_code=409, detail=CURRENT_DAY_DETAIL_MISMATCH_DETAIL) from None
    if index >= len(groups) or groups[index][0] != date:
        raise HTTPException(status_code=409, detail=CURRENT_DAY_DETAIL_MISMATCH_DETAIL)
    detail = simulate_parallel_days_with_trace(
        [groups[index]], setup, float(sim_hours), [date_seed(seed_used, index)], max_events)
    fresh = (detail.get("days") or [{}])[0]
    if (any(row.get("simulation_supported") is not True for row in detail["results"])
            or canonical_digest(detail["results"]) != stored_day.get("rows_digest")
            or canonical_digest(detail["trace"]) != stored_day.get("trace_digest")
            or any(fresh.get(key) != stored_day.get(key)
                   for key in ("arrivals", "served", "customer_conservation"))
            or detail["event_count"] != stored_day.get("event_count")
            or detail["truncated"] != stored_day.get("truncated")):
        raise HTTPException(status_code=409, detail=CURRENT_DAY_DETAIL_MISMATCH_DETAIL)
    response = {key: value for key, value in detail.items() if key not in {"execution", "days"}}
    response.update({
        "execution": CURRENT_DAY_DETAIL_EXECUTION,
        "date": date,
        "job_id": job.id,
        "days": [stored_day],
        "summary": _run_summary(detail),
    })
    return response


@router.post(
    "/{analysis_id}/workflow/simulation/mc",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_mc(
    analysis_id: int,
    payload: SelectedMcRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    scenario, dataset = _require_selection(db, user, analysis)
    # Spec 2026-10-29: an omitted threshold means the shared plan's target, as for separate plans.
    failure_threshold, threshold_source = _resolve_mc_failure_threshold(payload, _shared_plan_target(scenario))
    segments = _segments_for(scenario, service_dataset=dataset)
    cutoff_evidence: dict[str, Any] = {}
    if _shared_arrival_allowance(analysis):
        run = _eligible_full_day_run(db, user, analysis, scenario, dataset)
        if run is None:
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        segments, cutoff_evidence = _arrival_cutoff_mc_segments(segments, run)
    result = {
        "results": mc_simulate_segments(
            segments,
            num_trials=payload.num_trials,
            failure_threshold=failure_threshold,
            failure_rate_cap=payload.failure_rate_cap,
            seed=payload.seed,
        )
    }
    job = _save_job(
        db, user, "workflow_mc", analysis, scenario,
        {**payload.model_dump(), "failure_threshold": failure_threshold,
         "failure_threshold_source": threshold_source, **cutoff_evidence},
        result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


@router.post(
    "/{analysis_id}/workflow/simulation/mc/current",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_mc_current(
    analysis_id: int,
    payload: WorkflowMcRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    dataset = _current_dataset(db, user, analysis)
    segments = _current_segments_for(analysis, dataset)
    result: dict[str, Any] = {
        "results": mc_simulate_segments(
            segments,
            num_trials=payload.num_trials,
            failure_threshold=payload.failure_threshold,
            failure_rate_cap=payload.failure_rate_cap,
            seed=payload.seed,
        )
    }
    result["provenance"] = "CURRENT"
    job = _save_job(
        db, user, "workflow_mc_current", analysis, None,
        payload.model_dump(), result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


@router.post(
    "/{analysis_id}/workflow/simulation/validation",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_validation(
    analysis_id: int,
    payload: WorkflowValidationRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    scenario, dataset = _require_selection(db, user, analysis)
    frame = validate_with_simulation(
        pd.DataFrame(_validation_rows(scenario, dataset)),
        des_sim_hours=payload.des_sim_hours,
        mc_trials=payload.mc_trials,
        mc_failure_threshold=payload.mc_failure_threshold,
        failure_rate_cap=payload.mc_failure_rate_cap,
        seed=payload.seed,
    )
    rows = frame.astype(object).where(pd.notna(frame), None).to_dict("records")
    result = {"results": rows}
    job = _save_job(
        db, user, "workflow_validation", analysis, scenario,
        payload.model_dump(), result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


CURRENT_MC_STALE_DETAIL = "Current Monte Carlo evidence is stale for this dataset. Rerun Current Monte Carlo."
# G5: the refusal for a Current MC job with no recorded dataset generation (approved 2026-09-29).
CURRENT_MC_GENERATION_UNRECORDED_DETAIL = (
    "Current Monte Carlo evidence has no recorded generation identity and cannot be verified "
    "against the current dataset. Rerun Current Monte Carlo."
)


@router.post(
    "/{analysis_id}/workflow/simulation/validation/current",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_validation_current(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Validate the current separate-queue operation from persisted MC evidence.

    No optimized scenario is required or fabricated: required rows are the
    Current analytical (time, queue_id) entities and verdicts aggregate from
    the persisted Current-MC rows with FAIL > insufficient > PASS precedence.
    """
    analysis = own_analysis(db, user, analysis_id)
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues":
        raise HTTPException(
            status_code=422,
            detail="Current validation is only supported for separate-queue analyses.",
        )
    dataset = _current_dataset(db, user, analysis)
    mc_job = _latest_job(db, user, "workflow_mc_current", analysis.id)
    if mc_job is None:
        raise HTTPException(
            status_code=404,
            detail="Run Current Monte Carlo before validating the current operation.",
        )
    mc_params = mc_job.params_json or {}
    if mc_params.get("dataset_id") != dataset.id:
        raise HTTPException(status_code=409, detail=CURRENT_MC_STALE_DETAIL)
    _require_setup_current(analysis, mc_job)
    failure_cap = mc_params.get("failure_rate_cap")
    if (
        not isinstance(failure_cap, (int, float))
        or isinstance(failure_cap, bool)
        or not math.isfinite(float(failure_cap))
    ):
        raise HTTPException(
            status_code=422,
            detail="Current Monte Carlo evidence has no usable failure cap.",
        )
    if _generation_enforced():
        # G5 (spec 2026-09-26 §8; token check only, decided 2026-09-29): a matching dataset id is not
        # enough under enforcement, because a replacement row can hold the same id. Checked last, so
        # every earlier refusal keeps its own status and message.
        recorded = _recorded_generation(mc_params.get("dataset_generation"))
        if recorded is None:
            raise HTTPException(status_code=409, detail=CURRENT_MC_GENERATION_UNRECORDED_DETAIL)
        if recorded != dataset.generation:
            raise HTTPException(status_code=409, detail=CURRENT_MC_STALE_DETAIL)
    frame, _, _ = analyze_segments(
        dataset.normalized_json or [],
        setup,
        dataset.validation_report_json or {},
    )
    required = [
        (str(row.get("time", "")), str(row.get("queue_id", "")))
        for _, row in frame.iterrows()
        if isinstance(row.get("queue_id"), str) and row.get("queue_id").strip()
    ]
    mc_rows = ((mc_job.result_json or {}).get("results") or [])
    mc_by_pair = {
        (str(row.get("time", "")), str(row.get("queue_id", ""))): row
        for row in mc_rows
        if isinstance(row, dict) and isinstance(row.get("queue_id"), str)
    }
    verdict = _separate_validation_verdict(required, mc_by_pair, float(failure_cap))
    result: dict[str, Any] = {
        "results": verdict.pop("results"),
        "verdict": verdict,
        "mc_job_id": mc_job.id,
        "provenance": "CURRENT",
    }
    job = _save_job(
        db, user, "workflow_validation_current", analysis, None,
        {"mc_job_id": mc_job.id}, result, settings, dataset,
    )
    return {"evidence": _job_out(job)}


def _cost_totals(rows: list[dict[str, Any]]) -> tuple[float, float] | None:
    current = [row.get("cost_current") for row in rows]
    optimal = [row.get("cost_optimal") for row in rows]
    if not all(_finite_non_negative(value) for value in [*current, *optimal]):
        return None
    return (
        sum(float(cast(int | float, value)) for value in current),
        sum(float(cast(int | float, value)) for value in optimal),
    )


def _today_overloaded_periods(rows: list[dict[str, Any]]) -> list[str]:
    """Periods whose missing today cost means today's staffing cannot keep up (spec 2026-10-13).

    Non-empty only when every plan cost is finite and every missing today cost is in a period
    the optimizer marked ``current_stable`` false (rho >= 1: no finite waiting cost). Any other
    gap leaves the cost comparison missing.
    """
    if not all(_finite_non_negative(row.get("cost_optimal")) for row in rows):
        return []
    gaps = [row for row in rows if not _finite_non_negative(row.get("cost_current"))]
    if not gaps or any(row.get("current_stable") is not False for row in gaps):
        return []
    return [str(row.get("time", "")) for row in gaps]


# OD-UX-13 (spec 2026-10-13-od-ux-13-full-day-decision.md): a shared Decision from the full-day run.
# The kind is backend.api.shared_continuous.JOB_KIND; that module imports this one, so it is named here.
FULL_DAY_RUN_KIND = "shared_continuous_preview"


def _shared_arrival_allowance(analysis: AnalysisProject) -> int:
    if (analysis.queue_setup_json or {}).get("queue_structure") != "shared_queue":
        return 0
    return analysis.shared_arrival_allowance_minutes or 0
FULL_DAY_BASIS = "full_day_run"
PERIOD_BASIS = "period_by_period"


def _eligible_full_day_run(
    db: Session, user: User, analysis: AnalysisProject, scenario: Scenario | None, dataset: Dataset | None,
) -> Job | None:
    """The latest full-day run of the selected plan on its dataset and the current Setup, if any.

    Its recorded scenario id and generation, dataset id and generation and Setup hash must all be
    today's; its service model then follows the plan's own data (shared_continuous._assess).
    """
    if scenario is None or dataset is None:
        return None
    setup_hash = _setup_fingerprint(analysis.queue_setup_json)
    allowance = _shared_arrival_allowance(analysis)
    jobs = db.execute(
        select(Job)
        .where(Job.user_id == user.id, Job.kind == FULL_DAY_RUN_KIND, Job.status == "completed")
        .order_by(Job.id.desc())
    ).scalars()
    for job in jobs:
        params = job.params_json or {}
        if params.get("arrival_allowance_minutes", 0) != allowance:
            continue
        if allowance and (params.get("closing_policy") != analysis.shared_closing_policy
                          or not params.get("arrival_run_token")):
            continue
        if (params.get("analysis_id") == analysis.id and params.get("plan") == "suggested"
                and params.get("scenario_id") == scenario.id
                and params.get("scenario_generation") == scenario.generation
                and params.get("dataset_id") == dataset.id
                and params.get("dataset_generation") == dataset.generation
                and params.get("setup_hash") == setup_hash):
            return job
    return None


def _arrival_cutoff_check_matches(params: Mapping[str, Any], run: Job) -> bool:
    run_params = run.params_json or {}
    return (
        params.get("arrival_continuous_run_id") == run.id
        and params.get("arrival_run_token") == run_params.get("arrival_run_token")
        and params.get("arrival_allowance_minutes") == run_params.get("arrival_allowance_minutes")
        and params.get("arrival_cutoff_minute") == run_params.get("arrival_cutoff_minute")
        and params.get("arrival_rate_basis") == "full_period_average"
    )


def _arrival_cutoff_mc_segments(segments: list[dict[str, Any]], run: Job
                                ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert admitted volume to a full-period average rate for the existing sensitivity model."""
    params = run.params_json or {}
    inputs = ((run.result_json or {}).get("provenance") or {}).get("inputs") or {}
    cutoff = inputs.get("arrival_cutoff_minute")
    labels = params.get("period_labels") or {}
    if type(cutoff) is not int or cutoff != params.get("arrival_cutoff_minute"):
        raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
    periods: dict[str, tuple[int, int, Any]] = {}
    for period in inputs.get("demand_periods") or []:
        if not isinstance(period, dict):
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        label = labels.get(period.get("period_id"))
        start, end = period.get("start_minute"), period.get("end_minute")
        if not isinstance(label, str) or label in periods or type(start) is not int or type(end) is not int:
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        if end - start != 60:
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        periods[label] = start, end, period.get("arrival_rate_per_hour")
    if len(periods) != len(segments):
        raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
    adjusted: list[dict[str, Any]] = []
    for segment in segments:
        span = periods.get(segment["time"])
        if span is None or segment["lambda"] != span[2]:
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        start, end, arrival_rate = span
        active = active_arrival_minutes(start, end, cutoff)
        adjusted.append({**segment, "lambda": float(arrival_rate) * active / (end - start)})
    return adjusted, {
        "arrival_continuous_run_id": run.id,
        "arrival_run_token": params["arrival_run_token"],
        "arrival_allowance_minutes": params["arrival_allowance_minutes"],
        "arrival_cutoff_minute": cutoff,
        "arrival_rate_basis": "full_period_average",
    }


def _full_day_periods(rows: list[dict[str, Any]], run: Job, mc: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Each plan period judged by the day run and by Many variations (OD-UX-13 rule).

    Day run: the mean over the repeats of the period's simulated utilization must be at most the
    plan's recorded target (the separate-lanes aggregate rule). Many variations: the separate-lanes
    verdict (unsupported, non-finite or inadequate is insufficient; above the cap fails). A period
    fails if either part fails, is insufficient if either part is, and passes otherwise.
    """
    labels = (run.params_json or {}).get("period_labels") or {}
    by_label: dict[str, dict[str, Any]] = {}
    for segment in ((run.result_json or {}).get("period_utilization") or {}).get("segments") or []:
        label = labels.get(segment.get("segment_id")) if isinstance(segment, dict) else None
        if isinstance(label, str):
            by_label[label] = segment
    mc_rows = {str(row.get("time", "")): row for row in ((mc or {}).get("result") or {}).get("results") or []
               if isinstance(row, dict)}
    cap = ((mc or {}).get("params") or {}).get("failure_rate_cap")
    periods = []
    for row in rows:
        label = str(row.get("time", ""))
        target = (row.get("effective_constraints") or {}).get("target_utilization")
        mean = ((by_label.get(label) or {}).get("summary") or {}).get("mean")
        if not _finite_non_negative(mean) or not _finite_non_negative(target):
            day = "insufficient"
        else:
            day = ("fail" if float(cast(int | float, mean)) > float(cast(int | float, target)) + THRESHOLD_TOLERANCE
                   else "pass")
        mc_row = mc_rows.get(label) or {}
        rate = mc_row.get("failure_rate")
        if (mc_row.get("simulation_supported") is not True or not _finite_non_negative(rate)
                or mc_row.get("failure_rate_adequate") is not True or not _finite_non_negative(cap)):
            variations = "insufficient"
        else:
            variations = "fail" if float(cast(int | float, rate)) > float(cast(int | float, cap)) else "pass"
        parts = (day, variations)
        periods.append({
            "time": label, "day_run_utilization": mean, "target_utilization": target, "day_run": day,
            "variations_failure_rate": rate, "variations_failure_cap": cap, "variations": variations,
            "verdict": "fail" if "fail" in parts else "insufficient" if "insufficient" in parts else "pass",
        })
    return periods


def _derive_full_day_decision(
    analysis: AnalysisProject, scenario: Scenario, evidence: dict[str, Any], run: Job,
) -> dict[str, Any]:
    """The shared Decision from the full-day run and Many variations (OD-UX-13). Same outcomes and cost rule."""
    rows = _scenario_rows(scenario)
    mc = evidence.get("mc")
    missing: list[str] = []
    if analysis.setup_status not in {"ready", "ready_for_aggregate"}:
        missing.append("completed Setup")
    totals = _cost_totals(rows)
    overloaded = _today_overloaded_periods(rows) if totals is None else []
    if totals is None and not overloaded:
        missing.append("a complete modeled cost comparison")
    if not ((run.result_json or {}).get("period_utilization") and (run.params_json or {}).get("period_labels")):
        missing.append("a full-day run with results by period (run the full day again)")
    if mc is None:
        missing.append("a completed Many variations run for the selected plan")
    run_params = run.params_json or {}
    cutoff = run_params.get("arrival_cutoff_minute")
    cost_basis = "Modeled plan costs use the saved plan’s arrival rates over complete periods."
    evidence_ids = {
        "selection": evidence["selection"]["id"] if evidence.get("selection") else None,
        "des": None, "mc": mc["id"] if mc else None, "validation": None, "continuous": run.id,
    }
    common = {
        "basis": FULL_DAY_BASIS, "scenario_id": scenario.id, "scenario_name": scenario.name,
        "dataset_id": scenario.dataset_id, "evidence_ids": evidence_ids,
        "provenance_warning": (
            "Analytical estimates and simulated results are decision support, not observed future outcomes."),
        **({"arrival_allowance_minutes": run_params["arrival_allowance_minutes"],
            "arrival_cutoff_minute": cutoff, "modeled_cost_basis": cost_basis,
            "arrival_run_token": run_params["arrival_run_token"]}
           if cutoff is not None else {}),
    }
    if missing:
        return {
            "status": "insufficient_evidence",
            "headline": "Insufficient evidence to make a management recommendation.",
            "recommendation": "Complete the missing workflow evidence before making an adoption decision.",
            "rationale": [f"Missing: {item}." for item in missing], "missing_evidence": missing, **common,
        }
    periods = _full_day_periods(rows, run, mc)
    failed = [period["time"] for period in periods if period["verdict"] == "fail"]
    unsettled = [period["time"] for period in periods if period["verdict"] == "insufficient"]
    if totals is not None:
        current_cost: float | None = totals[0]
        optimal_cost = totals[1]
        savings: float | None = totals[0] - totals[1]
    else:
        current_cost, savings = None, None
        optimal_cost = math.fsum(float(row["cost_optimal"]) for row in rows)
    server_delta = sum(int(row["c_optimal"]) - int(row["c_current"]) for row in rows)
    facts: dict[str, Any] = {
        "current_modeled_cost": current_cost, "selected_modeled_cost": optimal_cost, "modeled_savings": savings,
        "server_delta": server_delta, "validation_intervals": len(periods), "failed_intervals": len(failed),
        "failed_periods": failed, "insufficient_periods": unsettled, "failure_rate_cap": (mc or {}).get("params", {}).get("failure_rate_cap"),
        "periods": periods, "full_day_run": {
            "id": run.id, "replications": run_params.get("replications"),
            "closing_policy": run_params.get("closing_policy"), "service_model": run_params.get("service_model"),
            **({"arrival_allowance_minutes": run_params["arrival_allowance_minutes"],
                "arrival_cutoff_minute": cutoff} if cutoff is not None else {}),
        },
    }
    if overloaded:
        facts["today_overloaded_periods"] = overloaded
    total = len(periods)
    checks = "the full-day run and Many variations"
    if failed:
        status, headline = "revise", f'Do not adopt Scenario "{scenario.name}" yet.'
        recommendation = (f"Revise and re-test the plan because {len(failed)} of {total} periods did not pass "
                          f"{checks}: {', '.join(failed)}.")
    elif unsettled:
        status, headline = "insufficient_evidence", "Insufficient evidence to make a management recommendation."
        recommendation = f"The checks cannot tell yet for: {', '.join(unsettled)}."
    elif savings is None:
        status, headline = "conditional", f'Consider Scenario "{scenario.name}" conditionally.'
        recommendation = (f"All {total} periods passed {checks}, but the cost change cannot be calculated: in "
                          f"{', '.join(overloaded)}, customers arrive faster than the current staff can serve them "
                          "(ρ ≥ 1), so today's waiting cost has no finite value.")
    elif savings >= 0:
        status, headline = "adopt", f'Adopt Scenario "{scenario.name}".'
        recommendation = (f"All {total} periods passed {checks} and modeled cost decreases by "
                          f"PHP {savings:,.2f} per modeled cycle.")
    else:
        status, headline = "conditional", f'Consider Scenario "{scenario.name}" conditionally.'
        recommendation = (f"All {total} periods passed {checks}, but modeled cost increases by "
                          f"PHP {abs(savings):,.2f} per modeled cycle.")
    if cutoff is not None:
        recommendation += " " + cost_basis
    return {
        "status": status, "headline": headline, "recommendation": recommendation,
        "rationale": [
            f"Selected Scenario: {scenario.name} (ID {scenario.id}).",
            f"Net server change across intervals: {server_delta:+d}.",
            (f"Full-day run {run.id}: {run_params.get('replications')} repeats, closing rule "
             f"{run_params.get('closing_policy')}, {run_params.get('service_model')} service times."),
            f"Periods: {total - len(failed) - len(unsettled)} of {total} passed.",
            *([f"Arrivals stop at {format_clock(cutoff)}. Many variations uses the average admitted demand "
               "over each complete period."] if cutoff is not None else []),
            *([f"Today's staffing cannot keep up (ρ ≥ 1) in: {', '.join(overloaded)}."] if overloaded else []),
        ],
        "missing_evidence": [], "facts": facts, **common,
    }


def _derive_decision(
    analysis: AnalysisProject,
    scenario: Scenario | None,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    missing: list[str] = []
    if analysis.setup_status not in {"ready", "ready_for_aggregate"}:
        missing.append("completed Setup")
    if scenario is None:
        missing.append("a verified Scenario selected in Compare")
    des = evidence.get("des")
    validation = evidence.get("validation")
    if des is None:
        missing.append("a completed DES and Live Playback run")
    if validation is None:
        missing.append("a completed Scenario Validation run")

    rows = _scenario_rows(scenario) if scenario is not None else []
    totals = _cost_totals(rows) if rows else None
    overloaded = _today_overloaded_periods(rows) if rows and totals is None else []
    if scenario is not None and totals is None and not overloaded:
        missing.append("a complete modeled cost comparison")

    expected_times = [str(row.get("time", "")) for row in rows]
    des_rows = ((des or {}).get("result") or {}).get("results", [])
    if des is not None and (
        [str(row.get("time", "")) for row in des_rows] != expected_times
        or any(row.get("simulation_supported") is not True or row.get("error") for row in des_rows)
    ):
        missing.append("supported, error-free DES evidence for every interval")

    validation_rows = ((validation or {}).get("result") or {}).get("results", [])

    def _evidence_key(row: dict[str, Any]) -> tuple[str, str | None]:
        queue_id = row.get("queue_id")
        return (
            str(row.get("time", "")),
            queue_id if isinstance(queue_id, str) else None,
        )

    if validation is not None and (
        [_evidence_key(row) for row in validation_rows] != [_evidence_key(row) for row in rows]
    ):
        missing.append("validation evidence for every interval")

    evidence_ids = {
        "selection": evidence["selection"]["id"] if evidence.get("selection") else None,
        "des": des["id"] if des else None,
        "mc": evidence["mc"]["id"] if evidence.get("mc") else None,
        "validation": validation["id"] if validation else None,
    }
    if missing:
        return {
            "status": "insufficient_evidence",
            "headline": "Insufficient evidence to make a management recommendation.",
            "recommendation": "Complete the missing workflow evidence before making an adoption decision.",
            "rationale": [f"Missing: {item}." for item in missing],
            "missing_evidence": missing,
            "scenario_id": scenario.id if scenario else None,
            "scenario_name": scenario.name if scenario else None,
            "dataset_id": scenario.dataset_id if scenario else None,
            "evidence_ids": evidence_ids,
            "provenance_warning": (
                "Analytical estimates and simulated results are decision support, "
                "not observed future outcomes."
            ),
        }

    assert scenario is not None and (totals is not None or overloaded) and validation is not None
    failure_cap_value = (validation.get("params") or {}).get("mc_failure_rate_cap")
    assert isinstance(failure_cap_value, (int, float)) and not isinstance(
        failure_cap_value, bool
    )
    failure_cap = float(failure_cap_value)

    def row_passes(row: dict[str, Any]) -> bool:
        failure_rate = row.get("mc_failure_rate")
        if not _finite_non_negative(failure_rate):
            return False
        return (
            row.get("simulation_supported") is True
            and not row.get("validation_reason")
            and row.get("sim_status") not in {"ERROR", "Critical", "Unstable"}
            and float(cast(int | float, failure_rate)) <= failure_cap
            and row.get("mc_failure_rate_adequate") is True
        )

    failed = [row for row in validation_rows if not row_passes(row)]
    if totals is not None:
        current_cost: float | None = totals[0]
        optimal_cost = totals[1]
        savings: float | None = totals[0] - totals[1]
    else:  # today's staffing cannot keep up somewhere: no finite today cost, so no saving (spec 2026-10-13)
        current_cost, savings = None, None
        optimal_cost = math.fsum(float(row["cost_optimal"]) for row in rows)
    server_delta = sum(int(row["c_optimal"]) - int(row["c_current"]) for row in rows)
    facts: dict[str, Any] = {
        "current_modeled_cost": current_cost,
        "selected_modeled_cost": optimal_cost,
        "modeled_savings": savings,
        "server_delta": server_delta,
        "validation_intervals": len(validation_rows),
        "failed_intervals": len(failed),
        "failure_rate_cap": failure_cap,
    }
    if overloaded:
        facts["today_overloaded_periods"] = overloaded
    if failed:
        status = "revise"
        headline = f'Do not adopt Scenario "{scenario.name}" yet.'
        recommendation = (
            f"Revise and re-test the plan because {len(failed)} of "
            f"{len(validation_rows)} validation intervals did not pass."
        )
    elif savings is None:
        status = "conditional"
        headline = f'Consider Scenario "{scenario.name}" conditionally.'
        recommendation = (
            f"All {len(validation_rows)} validation intervals passed, but the cost change cannot be "
            f"calculated: in {', '.join(overloaded)}, customers arrive faster than the current staff "
            "can serve them (ρ ≥ 1), so today's waiting cost has no finite value."
        )
    elif savings >= 0:
        status = "adopt"
        headline = f'Adopt Scenario "{scenario.name}".'
        recommendation = (
            f"All {len(validation_rows)} validation intervals passed and modeled "
            f"cost decreases by PHP {savings:,.2f} per modeled cycle."
        )
    else:
        status = "conditional"
        headline = f'Consider Scenario "{scenario.name}" conditionally.'
        recommendation = (
            f"All {len(validation_rows)} validation intervals passed, but modeled "
            f"cost increases by PHP {abs(savings):,.2f} per modeled cycle."
        )
    return {
        "status": status,
        "headline": headline,
        "recommendation": recommendation,
        "rationale": [
            f"Selected Scenario: {scenario.name} (ID {scenario.id}).",
            f"Net server change across intervals: {server_delta:+d}.",
            (
                f"Validation: {len(validation_rows) - len(failed)} of "
                f"{len(validation_rows)} intervals passed."
            ),
            *([f"Today's staffing cannot keep up (ρ ≥ 1) in: {', '.join(overloaded)}."] if overloaded else []),
        ],
        "missing_evidence": [],
        "scenario_id": scenario.id,
        "scenario_name": scenario.name,
        "dataset_id": scenario.dataset_id,
        "evidence_ids": evidence_ids,
        "facts": facts,
        "provenance_warning": (
            "Analytical estimates and simulated results are decision support, "
            "not observed future outcomes."
        ),
    }


@router.post(
    "/{analysis_id}/workflow/optimize/separate",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_separate_optimize(
    analysis_id: int,
    payload: SeparateOptimizeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Optimize staffing period-by-period for a separate-queue analysis.

    Queue structure branches here: shared-queue analyses are rejected so the
    shared optimizer path is never forced through separate logic. Periods
    group persisted dataset rows by time label with current lanes resolved
    from the authoritative queue setup; every candidate ranking uses
    DES_REPLICATIONS evidence. Trace payloads are pruned for transfer.
    """
    analysis = own_analysis(db, user, analysis_id)
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues":
        raise HTTPException(
            status_code=422,
            detail="Separate optimization requires a separate_queues analysis.",
        )
    if payload.dataset_id is not None:
        dataset = db.get(Dataset, payload.dataset_id)
        if dataset is None or dataset.user_id != user.id or dataset.analysis_id != analysis.id:
            raise HTTPException(status_code=404, detail="Dataset not found in this Analysis.")
        if not is_for_planning(dataset):
            raise HTTPException(status_code=422, detail={"code": "dataset_not_for_planning"})
    else:
        dataset = _current_dataset(db, user, analysis)
    records = dataset.normalized_json or []
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=422, detail="This Analysis has no Current evidence.")
    try:
        des_settings = validate_des_replication_config(
            {key: value for key, value in payload.des.model_dump().items() if value is not None}
        )
        # The request's cost rates price every candidate, not the config defaults.
        des_settings["server_cost"] = payload.server_cost_per_hr
        des_settings["waiting_cost"] = payload.customer_waiting_cost
        full_coverage_min_lanes(setup, payload.min_active_lanes)
        schedule = optimize_separate_schedule(
            setup,
            records,
            target=payload.target_utilization,
            server_cost=payload.server_cost_per_hr,
            waiting_cost=payload.customer_waiting_cost,
            max_lanes=payload.max_active_lanes,
            lambda_multiplier=payload.lambda_multiplier,
            des_settings=des_settings,
            full_coverage=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # B13: the engine version a plan saved from this schedule must carry (additive response field).
    return {"schedule": prune_separate_schedule(schedule), "engine_version": separate_engine_version(setup)}


@router.post(
    "/{analysis_id}/workflow/optimize/separate/breaks",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_separate_break_optimize(
    analysis_id: int,
    payload: SeparateBreakOptimizeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Propose moved break start times for a separate-queue analysis.

    Read-only: the Setup is never written. Placement lowers the day's peak
    15-minute utilization; the existing continuous-day routing DES runs the
    current and proposed break schedules under identical seeds.
    """
    analysis = own_analysis(db, user, analysis_id)
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues":
        raise HTTPException(status_code=422, detail="Break optimization is available for separate queues.")
    if payload.dataset_id is not None:
        dataset = db.get(Dataset, payload.dataset_id)
        if dataset is None or dataset.user_id != user.id or dataset.analysis_id != analysis.id:
            raise HTTPException(status_code=404, detail="Dataset not found in this Analysis.")
        if not is_for_planning(dataset):
            raise HTTPException(status_code=422, detail={"code": "dataset_not_for_planning"})
    else:
        dataset = _current_dataset(db, user, analysis)
    records = dataset.normalized_json or []
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=422, detail="This Analysis has no Current evidence.")
    try:
        result = optimize_separate_breaks(
            setup,
            records,
            target=payload.target_rho,
            max_shift_minutes=payload.max_shift_minutes,
            replications=payload.des.replications,
            base_seed=payload.des.base_seed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**result, "setup_hash": _setup_fingerprint(analysis.queue_setup_json), "dataset_id": dataset.id}


BREAK_SETUP_STALE_DETAIL = "Setup changed since this proposal was made. Run the break optimizer again."
BREAK_DATA_STALE_DETAIL = "The data changed since this proposal was made. Run the break optimizer again."
BREAK_NOTHING_DETAIL = "Nothing to apply: no break moves."


@router.post(
    "/{analysis_id}/workflow/optimize/separate/breaks/apply",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def apply_separate_breaks(
    analysis_id: int,
    payload: SeparateBreakApplyRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Confirm proposed break times for a Suggested draft, leaving Current Setup unchanged."""
    analysis = own_analysis(db, user, analysis_id)
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues":
        raise HTTPException(status_code=422, detail="Break optimization is available for separate queues.")
    if payload.setup_hash != _setup_fingerprint(analysis.queue_setup_json):
        raise HTTPException(status_code=409, detail=BREAK_SETUP_STALE_DETAIL)
    if payload.dataset_id != _current_valid_dataset_id(db, user, analysis):
        raise HTTPException(status_code=409, detail=BREAK_DATA_STALE_DETAIL)
    dataset = _current_dataset(db, user, analysis)
    records = dataset.normalized_json or []
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=422, detail="This Analysis has no Current evidence.")
    breaks = list(setup.get("breaks") or [])
    data_binding = setup_digest({"generation": dataset.generation, "records": records,
                                 "validation": dataset.validation_report_json})
    try:
        slots, shifts = slot_inputs_from_setup(setup, records)
        placed = place_breaks(slots, shifts, breaks, [str(q) for q in setup.get("queue_ids") or []],
                              target=payload.target_rho, max_shift_minutes=payload.max_shift_minutes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not placed["moves"]:
        raise HTTPException(status_code=409, detail=BREAK_NOTHING_DETAIL)
    try:
        draft = setup_with_proposed_breaks(setup, placed)
    except ValueError as exc:  # pragma: no cover - placement keeps valid clock times
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.refresh(analysis)
    db.refresh(dataset)
    if payload.setup_hash != _setup_fingerprint(analysis.queue_setup_json):
        raise HTTPException(status_code=409, detail=BREAK_SETUP_STALE_DETAIL)
    if (payload.dataset_id != _current_valid_dataset_id(db, user, analysis) or
            setup_digest({"generation": dataset.generation, "records": dataset.normalized_json,
                          "validation": dataset.validation_report_json}) != data_binding):
        raise HTTPException(status_code=409, detail=BREAK_DATA_STALE_DETAIL)
    return {"analysis": analysis_out(analysis), "moves_applied": len(placed["moves"]),
            "plan_setup": draft, "destination": "suggested_plan_draft"}


def _json_number(value: Any) -> float | None:
    """Finite float for API transfer, else None (never NaN/inf, never zero-filled)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _wait_and_line(rows: list[dict[str, Any]]) -> tuple[float | None, int | None]:
    """Weighted mean wait (hours) and the longest line over simulation rows.

    A row's wait is weighted by its ``started`` customers when the row records them (separate-lines Current
    rows, D2: Wq_sim covers the customers who started service), else by ``served``. The wait is unknown (None)
    when any weighted row has no finite wait; rows with no weight carry no wait and are left out. Never
    zero-filled.
    """
    weighted: list[float] = []
    served_total = 0.0
    unknown = False
    longest: int | None = None
    for row in rows:
        line = row.get("max_queue")
        if isinstance(line, (int, float)) and not isinstance(line, bool) and math.isfinite(line):
            longest = int(line) if longest is None else max(longest, int(line))
        started = row.get("started")
        weight = started if isinstance(started, (int, float)) and not isinstance(started, bool) else row.get("served")
        if not isinstance(weight, (int, float)) or isinstance(weight, bool) or weight <= 0:
            continue
        wait = _json_number(row.get("Wq_sim"))
        if wait is None:
            unknown = True
            continue
        weighted.append(wait * weight)
        served_total += weight
    wait_hours = None if unknown or served_total == 0 else math.fsum(weighted) / served_total
    return wait_hours, longest


def _run_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Day and per-period totals for a stored DES run, added up on the server (B12 pattern).

    A continuous day (one execution over the operating hours) reports customers; a run that
    simulates each period on its own for ``sim_hours`` reports only the served-weighted wait and
    the longest line, because adding its customer counts would not describe one day.
    """
    continuous = "admitted" in result and "in_system_at_close" in result
    if isinstance(result.get("periods"), list):
        groups = [(str(p.get("time")), [r for r in p.get("results") or [] if isinstance(r, dict)])
                  for p in result["periods"] if isinstance(p, dict)]
    else:
        groups = []
        for row in result.get("results") or []:
            if not isinstance(row, dict):
                continue
            label = str(row.get("time"))
            if not groups or groups[-1][0] != label:
                groups.append((label, []))
            groups[-1][1].append(row)
    periods = []
    for label, rows in groups:
        wait_hours, longest = _wait_and_line(rows)
        periods.append({
            "time": label, "average_wait_hours": wait_hours, "longest_line": longest,
            "arrivals": _sum_all(r.get("arrivals") for r in rows) if continuous else None,
            "served": _sum_all(r.get("served") for r in rows) if continuous else None,
        })
    wait_hours, longest = _wait_and_line([r for _, rows in groups for r in rows])
    return {
        "basis": "continuous_day" if continuous else "per_period",
        "average_wait_hours": wait_hours,
        "longest_line": longest,
        "arrivals": result.get("admitted") if continuous else None,
        "served": result.get("served") if continuous else None,
        "in_system_at_close": result.get("in_system_at_close") if continuous else None,
        "periods": periods,
    }


def _sum_all(values: Any) -> float | None:
    """Sum only when every value is present; a single missing value voids the total."""
    nums = [_json_number(value) for value in values]
    if not nums or any(value is None for value in nums):
        return None
    return math.fsum(value for value in nums if value is not None)


# A period's observed wait is flagged only when it is BOTH this many times the
# modeled wait AND at least this many minutes longer (presentation only).
OBSERVED_WAIT_FLAG_RATIO = 2.0
OBSERVED_WAIT_FLAG_MIN_GAP_MINUTES = 5.0


def _observed_wait_summary(
    records: list[Any], validation: dict[str, Any], frame: pd.DataFrame
) -> dict[str, Any]:
    """Per-period modeled vs observed wait (hours) for Current presentation.

    Modeled is the lambda-weighted analytical wait of the period's Current
    rows (the figure Current/Comparison display). Observed comes from the
    persisted event-upload derived_statistics, weighting queues by arrival
    count (lambda x hours x observation days). Aggregate uploads carry no
    statistics, so nothing is observed: never zero-filled. Any statistic that
    does not match a Current record leaves that period's observed wait unknown.
    """
    base = {"ratio": OBSERVED_WAIT_FLAG_RATIO,
            "min_gap_minutes": OBSERVED_WAIT_FLAG_MIN_GAP_MINUTES}
    stats = validation.get("derived_statistics")
    if not isinstance(stats, list) or not stats:
        return {"available": False, "periods": [], "flagged_any": False,
                "day_modeled_wait": None, "day_observed_wait": None, **base}
    days = 1.0
    if validation.get("period_basis") == "representative_day":
        days_value = _json_number(validation.get("observation_days"))
        days = days_value if days_value is not None and days_value > 0 else float("nan")
    lambdas: dict[tuple[str, str | None], Any] = {}
    for record in records:
        if isinstance(record, dict):
            queue = record.get("queue_id")
            lambdas[(str(record.get("time")), queue if isinstance(queue, str) else None)] = record.get("lambda")
    by_period: dict[str, list[tuple[float, float] | None]] = {}
    for stat in stats:
        if not isinstance(stat, dict):
            continue
        label = str(stat.get("time"))
        queue = stat.get("queue_id")
        lam = _json_number(lambdas.get((label, queue if isinstance(queue, str) else None)))
        minutes = _json_number(stat.get("duration_minutes"))
        wait = _json_number(stat.get("mean_waiting_time_hours"))
        entry = None
        if lam is not None and minutes is not None and wait is not None and math.isfinite(days):
            entry = (lam * (minutes / 60.0) * days, wait)
        by_period.setdefault(label, []).append(entry)
    order: list[str] = []
    if not frame.empty and "time" in frame:
        for value in frame["time"]:
            if str(value) not in order:
                order.append(str(value))
    periods = []
    for label in order:
        modeled = _weighted_wait(frame[frame["time"].astype(str) == label])
        entries = by_period.get(label)
        observed = None
        if entries and all(entry is not None for entry in entries):
            pairs = [entry for entry in entries if entry is not None]
            weight = math.fsum(w for w, _ in pairs)
            if weight > 0:
                observed = math.fsum(w * m for w, m in pairs) / weight
        modeled = _json_number(modeled)
        flagged = (
            observed is not None
            and modeled is not None
            and observed > OBSERVED_WAIT_FLAG_RATIO * modeled
            and (observed - modeled) * 60.0 > OBSERVED_WAIT_FLAG_MIN_GAP_MINUTES
        )
        periods.append({"time": label, "modeled_wait": modeled,
                        "observed_wait": observed, "flagged": flagged})
    all_entries = [entry for entries in by_period.values() for entry in entries]
    day_observed = None
    if all_entries and all(entry is not None for entry in all_entries):
        day_pairs = [entry for entry in all_entries if entry is not None]
        day_weight = math.fsum(w for w, _ in day_pairs)
        if day_weight > 0:
            day_observed = math.fsum(w * m for w, m in day_pairs) / day_weight
    return {"available": True, "periods": periods,
            "flagged_any": any(period["flagged"] for period in periods),
            "day_modeled_wait": _json_number(_weighted_wait(frame)) if not frame.empty else None,
            "day_observed_wait": day_observed, **base}


@router.get("/{analysis_id}/workflow/observed-wait")
def observed_wait(
    analysis_id: int,
    dataset_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Modeled vs observed wait per period (read-only presentation).

    B3: ``dataset_id`` reads any processed file of the analysis; omitted, the current planning file.
    """
    analysis = own_analysis(db, user, analysis_id)
    if dataset_id is not None:
        dataset = reviewable_dataset(db, user, analysis, dataset_id)
    else:
        dataset = _current_dataset(db, user, analysis)
    validation = dataset.validation_report_json or {}
    frame, _, _ = analyze_segments(
        dataset.normalized_json or [], analysis.queue_setup_json or {}, validation)
    return {"analysis_id": analysis.id, "dataset_id": dataset.id,
            **_observed_wait_summary(dataset.normalized_json or [], validation, frame)}


@router.get("/{analysis_id}/workflow/comparison/separate")
def separate_comparison(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Compare Current evidence with saved Separate optimal plans.

    Read-only over persisted evidence: the current dataset/setup plus
    immutable schema-v2 schedules. Nothing is reoptimized and no DES, MC,
    or validation runs. Stale or incomplete plans are flagged, never
    silently compared or made selectable by this payload.
    """
    analysis = own_analysis(db, user, analysis_id)
    setup = analysis.queue_setup_json or {}
    if setup.get("queue_structure") != "separate_queues":
        raise HTTPException(
            status_code=422,
            detail="Separate comparison requires a separate_queues analysis.",
        )
    dataset = _current_dataset(db, user, analysis)
    records = dataset.normalized_json or []
    frame, _, _ = analyze_segments(records, setup, dataset.validation_report_json or {})
    kpis = compute_kpis(frame)
    observed = _observed_wait_summary(records, dataset.validation_report_json or {}, frame)
    observed_by_time = {period["time"]: period for period in observed["periods"]}
    order: list[str] = []
    grouped: dict[str, list] = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        label = str(row.get("time", row.get("segment_id", "Unknown")))
        grouped.setdefault(label, []).append(row)
        if label not in order:
            order.append(label)
    current_periods = []
    for label in order:
        sub = frame[frame["time"] == label] if not frame.empty else frame
        lambdas = [_json_number(row.get("lambda")) for _, row in sub.iterrows()]
        finite_lambdas = [value for value in lambdas if value is not None]
        rhos = [_json_number(row.get("rho")) for _, row in sub.iterrows()]
        finite_rhos = [value for value in rhos if value is not None]
        current_periods.append({
            "time": label,
            "active_lanes": _period_current_active(setup, grouped[label]),
            "lambda_total": math.fsum(finite_lambdas) if finite_lambdas else None,
            "wait_mean": _weighted_wait(sub),
            "observed_wait": (observed_by_time.get(label) or {}).get("observed_wait"),
            "observed_flag": bool((observed_by_time.get(label) or {}).get("flagged")),
            "util_max": max(finite_rhos) if finite_rhos else None,
        })
    plans = []
    items = db.execute(
        select(Scenario)
        .where(Scenario.user_id == user.id, Scenario.analysis_id == analysis.id)
        .order_by(Scenario.id.asc())
    ).scalars()
    for scenario in items:
        calc = (scenario.settings_json or {}).get("calculation") or {}
        if calc.get("schema_version") != 2:
            plans.append({
                "scenario_id": scenario.id, "name": scenario.name,
                "dataset_id": scenario.dataset_id, "target": None,
                "evaluation_method": None, "replications": None, "base_seed": None,
                "overall": None, "stale": scenario.dataset_id != dataset.id,
                "wait_basis_kind": None,
                "valid": False, "valid_reason": "not a Separate optimization snapshot",
                "periods": [], "totals": None,
            })
            continue
        schedule = (scenario.results_json or {}).get("schedule") or {}
        setup_problem = _scenario_setup_problem(scenario, analysis)
        stale = scenario.dataset_id != dataset.id or setup_problem is not None
        problem = _separate_schedule_problem(scenario, analysis.queue_setup_json or {})
        if setup_problem is not None:
            problem = setup_problem
        if scenario.dataset_id != dataset.id:
            problem = "stale for the current dataset"
        detail_periods = []
        for period in schedule.get("periods") or []:
            if not isinstance(period, dict):
                continue
            optimum = period.get("optimum") or {}
            evidence = optimum.get("evidence") or {}
            waiting = evidence.get("waiting_time") or {}
            total = (evidence.get("costs") or {}).get("total") or {}
            waiting_cost = (evidence.get("costs") or {}).get("waiting") or {}
            detail_periods.append({
                "time": period.get("time"),
                "current_active_lanes": period.get("current_active_lanes"),
                "optimal_active_lanes": period.get("optimal_active_lanes"),
                "adjustment": period.get("adjustment"),
                "peak_util": _json_number(optimum.get("candidate_utilization")),
                "wait_mean": _json_number(waiting.get("mean")),
                "wait_ci": ([_json_number(waiting.get("ci_lower")),
                             _json_number(waiting.get("ci_upper"))]
                            if waiting.get("ci_lower") is not None
                            or waiting.get("ci_upper") is not None else None),
                "waiting_cost_mean": _json_number(waiting_cost.get("mean")),
                "total_cost_mean": _json_number(total.get("mean")),
                "total_cost_ci": ([_json_number(total.get("ci_lower")),
                                   _json_number(total.get("ci_upper"))]
                                  if total.get("ci_lower") is not None
                                  or total.get("ci_upper") is not None else None),
                "status": period.get("overall"),
            })
        weights = []
        for period, detail in zip(schedule.get("periods") or [], detail_periods):
            evidence = ((period.get("optimum") or {}).get("evidence") or {}) if isinstance(period, dict) else {}
            weights.append(_json_number(evidence.get("total_lambda")))
        lane_ints = [v for v in (d["optimal_active_lanes"] for d in detail_periods)
                     if isinstance(v, int) and not isinstance(v, bool)]
        lane_total = (math.fsum(lane_ints)
                      if detail_periods and len(lane_ints) == len(detail_periods) else None)
        weighted: list[tuple[float, float]] = []
        for weight, detail in zip(weights, detail_periods):
            w = _json_number(weight)
            m = _json_number(detail["wait_mean"])
            if w is not None and m is not None:
                weighted.append((w, m))
        wait_denom = math.fsum(w for w, _ in weighted)
        wait_mean = (math.fsum(w * m for w, m in weighted) / wait_denom
                     if wait_denom > 0 else None)
        peaks = [p for p in (_json_number(d["peak_util"]) for d in detail_periods)
                 if p is not None]
        totals = {
            "lane_periods": lane_total,
            "wait_mean": wait_mean,
            "peak_util": max(peaks) if peaks else None,
            "waiting_cost_mean": _sum_all(d["waiting_cost_mean"] for d in detail_periods),
            "total_cost_mean": _sum_all(d["total_cost_mean"] for d in detail_periods),
        }
        des = schedule.get("des") or {}
        plans.append({
            "scenario_id": scenario.id, "name": scenario.name,
            "dataset_id": scenario.dataset_id,
            "target": _json_number((calc.get("options") or {}).get(
                "target_utilization", (scenario.settings_json or {}).get("target_utilization"))),
            "evaluation_method": schedule.get("evaluation_method"),
            "replications": des.get("replications"),
            "base_seed": des.get("base_seed"),
            "overall": schedule.get("overall"),
            "wait_basis_kind": "simulation",
            "stale": stale,
            "valid": problem is None,
            "valid_reason": problem,
            "periods": detail_periods,
            "totals": totals,
        })
    selection = _latest_job(db, user, "workflow_selection", analysis.id)
    selected_id = (selection.params_json or {}).get("scenario_id") if selection else None
    return {
        "analysis_id": analysis.id,
        "queue_structure": "separate_queues",
        "current": {
            "dataset_id": dataset.id,
            "periods": current_periods,
            "wait_mean": _json_number(kpis.get("avg_waiting_time")),
            "wait_basis": "lambda-weighted analytical mean over Current rows",
            "wait_basis_kind": "analytical",
            "observed_wait_available": observed["available"],
            "observed_wait_flagged_any": observed["flagged_any"],
            "observed_wait_ratio": observed["ratio"],
            "observed_wait_min_gap_minutes": observed["min_gap_minutes"],
            "util_max": _json_number(kpis.get("max_utilization")),
            "waiting_cost": _json_number(kpis.get("total_waiting_cost")),
            "waiting_cost_basis": "Lq-based Current basis; excludes server cost",
            "total_cost": None,
            "total_cost_reason": "Current evidence has no server-cost basis; savings are not computed.",
        },
        "plans": plans,
        "selected_scenario_id": selected_id if isinstance(selected_id, int) else None,
    }


class SelectedDesRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    seed: int | None = 42
    # Paired replications whose mean routed arrivals set the Monte Carlo
    # lane loads (bounded like the break optimizer's DES replications).
    load_replications: StrictInt = Field(default=20, ge=1, le=20)


class SelectedPlanError(ValueError):
    """Selected-plan simulation cannot be built or executed honestly."""


def _selected_schedule_options(scenario: Scenario) -> dict[str, Any]:
    snapshot = (scenario.settings_json or {}).get("calculation") or {}
    options = snapshot.get("options") or {}
    if not isinstance(options, dict):
        raise SelectedPlanError("Selected scenario has no optimization options.")
    return options


def _require_selected_separate_plan(
    db: Session, user: User, analysis: AnalysisProject
) -> dict[str, Any]:
    """Resolve the selected schema-v2 plan into runnable simulation inputs.

    The selection job points at exactly one scenario; that scenario must
    verify (complete, current dataset) and its persisted per-period active
    lane IDs must resolve against the CURRENT setup. Anything else blocks
    with an exact reason — never a silent substitution.
    """
    selection = _latest_job(db, user, "workflow_selection", analysis.id)
    if selection is None:
        raise HTTPException(
            status_code=409,
            detail="Select a saved optimal plan in Comparison before running optimized simulation.",
        )
    scenario_id = (selection.params_json or {}).get("scenario_id")
    if not isinstance(scenario_id, int):
        raise HTTPException(
            status_code=409,
            detail="Select a saved optimal plan in Comparison before running optimized simulation.",
        )
    try:
        scenario, dataset = _own_verified_scenario_and_dataset(db, user, analysis, scenario_id)
    except HTTPException as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=f"Selected plan is not runnable: {exc.detail}",
        ) from exc
    try:
        setup = resolve_scenario_plan_setup(
            analysis.queue_setup_json or {}, (scenario.settings_json or {}).get("calculation") or {},
        )
    except ValueError as exc:
        raise SelectedPlanError(str(exc)) from exc
    if setup.get("queue_structure") != "separate_queues":
        raise SelectedPlanError("Selected-plan simulation requires a separate_queues analysis.")
    if setup.get("separate_queue_closure_policy", "drain_existing") != "drain_existing":
        raise SelectedPlanError("Selected-plan simulation requires the drain_existing closure policy.")
    configured = {str(queue_id) for queue_id in setup.get("queue_ids", [])}
    schedule = (scenario.results_json or {}).get("schedule") or {}
    for period in schedule.get("periods") or []:
        optimum = (period or {}).get("optimum") or {}
        active = optimum.get("active_queue_ids") or []
        if len(active) != optimum.get("active_lane_count"):
            raise SelectedPlanError(
                f"Period {period.get('time', '?')} active IDs do not match its optimal lane count.")
        unknown = [queue_id for queue_id in active if str(queue_id) not in configured]
        if unknown:
            raise SelectedPlanError(
                f"Period {period.get('time', '?')} references lanes missing from the current "
                f"setup: {', '.join(str(q) for q in unknown)}. The setup changed since saving.")
    options = _selected_schedule_options(scenario)
    try:
        multiplier = float(options.get("lambda_multiplier", 1.0))
        des_config = validate_des_replication_config(options.get("des") or {})
        target = options.get("target_utilization")
        server_cost = float(options.get("server_cost_per_hr", DEFAULT_SERVER_COST_HR))
        waiting_cost = float(options.get("customer_waiting_cost", DEFAULT_WAIT_COST_HR))
    except (TypeError, ValueError) as exc:
        raise SelectedPlanError(f"Selected scenario options are invalid: {exc}") from exc
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise SelectedPlanError("Selected scenario demand multiplier is invalid.")
    # G5 (spec 2026-09-26 §8, decision D5): the selection must bind to this generation of the
    # scenario. Checked after scenario verification and every plan check above, so each earlier
    # refusal keeps its own status and message.
    binding_problem = _selection_binding_problem(selection, scenario)
    if binding_problem is not None:
        raise HTTPException(status_code=409, detail=binding_problem)
    return {
        "scenario": scenario,
        "schedule": schedule,
        "dataset": dataset,
        "setup": setup,
        "options": options,
        "target": target,
        "server_cost": server_cost,
        "waiting_cost": waiting_cost,
        "multiplier": multiplier,
        "duration_hours": des_config["duration_hours"],
        "max_events": des_config["max_events"],
    }


def _run_selected_plan_des(plan: dict[str, Any], seed: int | None,
                           execute=None) -> dict[str, Any]:
    """Execute each persisted period optimum independently (period-independent
    semantics, matching the optimizer's evidence model: no carryover, no
    cross-period transitions, empty queues at each period start).

    Reuses the proven single-run routing DES evaluator per period — same
    conserved arrivals, same live-system-size routing with seeded fair ties,
    same empirical service sampling. No optimizer calls.

    Representative-day analyses run one continuous day instead
    (``_run_selected_plan_day_des``) with the same output shape.
    """
    setup = plan.get("setup") or {}
    if execute is None and (setup.get("event_period_basis") == "representative_day" or per_date_continuous(setup)):
        return _run_selected_plan_day_des(plan, seed)
    executor = execute or evaluate_candidate_with_des
    scenario = plan["scenario"]
    schedule = plan["schedule"]
    records = plan["dataset"].normalized_json or []
    try:
        des_breaks = resolve_des_breaks(plan.get("setup"))
    except ValueError as exc:
        raise SelectedPlanError(str(exc)) from exc
    periods_out: list[dict[str, Any]] = []
    all_conserved = True
    for index, sched_period in enumerate(schedule.get("periods") or []):
        time_label = str(sched_period.get("time", f"period_{index + 1}"))
        optimum = sched_period.get("optimum") or {}
        active = [str(queue_id) for queue_id in (optimum.get("active_queue_ids") or [])]
        inactive = [str(queue_id) for queue_id in (optimum.get("inactive_queue_ids") or [])]
        by_id = index_period_queues(records, time_label)
        try:
            period_breaks = (period_des_breaks(plan.get("setup"), list(by_id.values()))
                             if des_breaks is not None else None)
        except ValueError as exc:
            raise SelectedPlanError(str(exc)) from exc
        queues_by_id: dict[str, dict] = {}
        for queue_id in active + inactive:
            row = by_id.get(queue_id)
            if row is None:
                raise SelectedPlanError(
                    f"Missing dataset evidence for {time_label}/{queue_id}.")
            scaled = dict(row)
            try:
                lam = float(row.get("lambda", 0.0)) * plan["multiplier"]
            except (TypeError, ValueError) as exc:
                raise SelectedPlanError(
                    f"Invalid arrival rate for {time_label}/{queue_id}.") from exc
            if not math.isfinite(lam) or lam < 0:
                raise SelectedPlanError(
                    f"Invalid arrival rate for {time_label}/{queue_id}.")
            scaled["lambda"] = lam
            queues_by_id[queue_id] = scaled
        seg_seed = (seed + index) if seed is not None else None
        candidate: dict[str, Any] = {"time": time_label, "available_queue_ids": active + inactive,
                                     "active_queue_ids": active, "inactive_queue_ids": inactive}
        if period_breaks is not None:
            candidate["breaks"] = period_breaks
        result = executor(
            candidate,
            queues_by_id, duration_hours=plan["duration_hours"], seed=seg_seed,
            target=plan["target"], server_cost=plan["server_cost"],
            waiting_cost=plan["waiting_cost"], max_events=plan["max_events"])
        if result.get("status") in ("INVALID_INPUT", "UNSUPPORTED"):
            raise SelectedPlanError(
                f"Period {time_label} cannot be simulated: {result.get('reason')}")
        if result.get("status") not in ("FEASIBLE", "INFEASIBLE"):
            raise SelectedPlanError(
                f"Period {time_label} returned unexpected status {result.get('status')!r}.")
        conserved = result.get("customer_conservation") is True
        all_conserved = all_conserved and conserved
        evaluations = result.get("evaluations") or []
        lane_rows = []
        for item in evaluations:
            lane_rows.append({
                "time": time_label,
                "queue_id": item.get("queue_id"),
                "server_id": item.get("server_id"),
                "lambda": _json_number(item.get("lambda")),
                "lambda_routed": _json_number(item.get("lambda_routed_sim")),
                "mu": _json_number(item.get("mu")),
                "c": 1,
                "arrivals": item.get("arrivals"),
                "served": item.get("served"),
                "waiting": item.get("waiting"),
                "in_service": item.get("in_service"),
                "abandoned": None,
                "Wq_sim": _json_number(item.get("Wq")),
                "rho_sim": _json_number(item.get("rho")),
                "max_queue": item.get("max_queue"),
                "active": bool(item.get("active")),
                "simulation_supported": True,
                "error": None,
                "metric_provenance": "simulated",
                "customer_conservation": conserved,
            })
        events = result.get("trace_events") or []
        lane_segments = []
        for item in evaluations:
            lane_segments.append({
                "segment_id": f"{time_label}:{item.get('queue_id')}",
                "time": time_label,
                "queue_id": item.get("queue_id"),
                "lambda": _json_number(item.get("lambda")),
                "mu": _json_number(item.get("mu")),
                "c": 1,
                "selected_model": "Parallel M/G/1 (routing)",
                "simulation_supported": True,
                "error": None,
                "queue_structure": "separate",
                "initial_queue_depth": 0,
                "final_queue_depth": item.get("waiting"),
                "server_id": item.get("server_id"),
            })
        periods_out.append({
            "time": time_label,
            "active_queue_ids": active,
            "inactive_queue_ids": inactive,
            "evaluation_status": result.get("status"),
            "conservation": conserved,
            "total_lambda": _json_number(result.get("total_lambda")),
            "total_cost": _json_number(result.get("total_cost")),
            "server_cost": _json_number(result.get("server_cost")),
            "waiting_cost": _json_number(result.get("waiting_cost")),
            "results": lane_rows,
            "trace": {
                "results": lane_rows,
                "trace": events,
                "trace_hours": plan["duration_hours"],
                "total_hours": plan["duration_hours"],
                "event_count": len(events),
                "truncated": bool(result.get("trace_truncated")),
                "abandonment_supported": False,
                "segments": lane_segments,
            },
        })
    return {
        "provenance": "SELECTED",
        "engine_version": ENGINE_VERSION,
        "execution": "selected-plan routing DES (period-independent, no carryover)",
        "arrival_method": "single conserved Poisson stream at total lambda",
        "routing_policy": "shortest system size with seeded fair ties",
        "service_sampling_method": "empirical per-lane resampling",
        "scenario_id": scenario.id,
        "analysis_id": scenario.analysis_id,
        "dataset_id": scenario.dataset_id,
        "target_utilization": plan["target"],
        "seed": seed,
        "duration_hours": plan["duration_hours"],
        "max_events": plan["max_events"],
        "periods": periods_out,
        "overall_conservation": all_conserved,
        "overall_status": "COMPLETED" if all_conserved else "ERROR",
    }


@router.post(
    "/{analysis_id}/workflow/simulation/des/selected",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_selected_des(
    analysis_id: int,
    payload: SelectedDesRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Run routing-capable DES for the selected immutable Separate plan.

    One request executes the whole persisted schedule (period-independent).
    No optimizer, ranking, or candidate search runs here.
    """
    analysis = own_analysis(db, user, analysis_id)
    try:
        plan = _require_selected_separate_plan(db, user, analysis)
        result = _run_selected_plan_des(plan, payload.seed)
        _attach_mean_routed_loads(plan, payload.seed, payload.load_replications, result)
        result["summary"] = _run_summary(result)
    except SelectedPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    scenario = plan["scenario"]
    job = _save_job(
        db, user, "workflow_des", analysis, scenario,
        {"seed": payload.seed, "engine": "selected-plan-routing-des",
         "periods": len(result["periods"]),
         "load_replications": payload.load_replications, "selected_load_method": SELECTED_LOAD_METHOD},
        result, settings, plan["dataset"],
    )
    return {"evidence": _job_out(job)}


def _selected_required_pairs(schedule: dict[str, Any]) -> list[tuple[str, str]] | None:
    pairs: list[tuple[str, str]] = []
    seen_times: set[str] = set()
    for period in schedule.get("periods") or []:
        if not isinstance(period, dict) or not isinstance(period.get("time"), str):
            return None
        label = period["time"]
        if label in seen_times:
            return None
        seen_times.add(label)
        optimum = period.get("optimum")
        if not isinstance(optimum, dict) or not isinstance(optimum.get("active_queue_ids"), list):
            return None
        pairs.extend((label, queue_id) for queue_id in optimum["active_queue_ids"])
    return pairs if required_family_size(pairs) is not None else None


def _selected_load_metadata(pairs: list[tuple[str, str]] | None, count: Any) -> dict[str, Any]:
    return {"estimand": ESTIMAND, "confidence_level": CONFIDENCE_LEVEL,
            "family_size": len(pairs) if pairs is not None else None, "replications": count,
            "assumptions": list(ASSUMPTIONS), "results": [],
            "reason_codes": [] if pairs is not None else ["invalid_family"]}


def _selected_load_layout(plan: dict[str, Any]) -> dict[str, tuple[float | None, float | None]]:
    """Frozen input horizons/envelopes, following the unchanged execution adapters."""
    setup, schedule = plan.get("setup") or {}, plan["schedule"]
    records = plan["dataset"].normalized_json or []
    periods = schedule.get("periods") or []
    labels = [period.get("time") for period in periods]
    continuous = setup.get("event_period_basis") == "representative_day" or per_date_continuous(setup)
    keys: dict[str, str] = {}
    windows: dict[str, tuple[float, float]] = {}
    origin = None
    if continuous:
        try:
            origin = des_day_start_minutes(setup)
            raw_windows = [_segment_window(segment) for segment in setup.get("segments") or []
                           if isinstance(segment, dict)]
            windows = {key: (low, high) for key, low, high in raw_windows}
            if origin is None or len(windows) != len(raw_windows):
                return {}
            groups = (per_date_days(setup, labels, {label: list(index_period_queues(records, label).values())
                                                   for label in labels})
                      if per_date_continuous(setup) else [("", [(label, label) for label in labels])])
            keys = {label: key for _, items in groups for label, key in items}
        except (ValueError, TypeError, KeyError):
            return {}
    layout = {}
    multiplier = plan.get("multiplier")
    for period in periods:
        label = period.get("time")
        optimum = period.get("optimum") or {}
        active = optimum.get("active_queue_ids") or []
        available = active if continuous else active + (optimum.get("inactive_queue_ids") or [])
        rows = index_period_queues(records, label)
        rates = [rows.get(queue_id, {}).get("lambda") for queue_id in available]
        rate = None
        if (_finite_non_negative(multiplier) and cast(float, multiplier) > 0 and len(set(available)) == len(available)
                and all(_finite_non_negative(value) for value in rates)):
            scaled = [float(cast(float, value)) * cast(float, multiplier) for value in rates]
            total = sum(scaled)  # Same frozen rates/order as the native adapters.
            if math.isfinite(total):
                rate = total
        duration = _json_number(plan.get("duration_hours")) if not continuous else None
        if continuous and origin is not None and keys.get(label) in windows:
            low, high = windows[keys[label]]
            duration = (high - origin) / 60.0 - (low - origin) / 60.0
        envelope = rate * duration if rate is not None and duration is not None else None
        layout[label] = (duration, envelope)
    return layout


def _selected_load_summaries(plan: dict[str, Any], seed: int | None, count: int,
                             runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Read the already executed runs; never change means, traces or RNG calls."""
    pairs = _selected_required_pairs(plan["schedule"])
    assessment = _selected_load_metadata(pairs, count)
    if pairs is None:
        return assessment
    layout = _selected_load_layout(plan)
    expected_execution = (SELECTED_DES_CONTINUOUS_DAY_EXECUTION
                          if (plan.get("setup") or {}).get("event_period_basis") == "representative_day"
                          or per_date_continuous(plan.get("setup")) else SELECTED_DES_PER_PERIOD_EXECUTION)
    conserved: bool | None = True
    if any(run.get("overall_conservation") is False for run in runs):
        conserved = False
    elif any(run.get("overall_conservation") is not True or run.get("overall_status") != "COMPLETED" for run in runs):
        conserved = None
    indexes: list[dict[str, list[dict[str, Any]]]] = []
    for run in runs:
        indexed: dict[str, list[dict[str, Any]]] = {}
        for period in run.get("periods") or []:
            if isinstance(period, dict) and isinstance(period.get("time"), str):
                indexed.setdefault(period["time"], []).append(period)
        indexes.append(indexed)
    for label, queue_id in pairs:
        duration, envelope = layout.get(label, (None, None))
        counts: list[Any] = []
        reasons = []
        for run, indexed in zip(runs, indexes):
            matches = indexed.get(label, [])
            if len(matches) != 1:
                counts.append(None)
                reasons.append("missing_replication_evidence" if not matches else "inconsistent_replication_evidence")
                continue
            period = matches[0]
            actual_duration = (period.get("duration_hours") if expected_execution == SELECTED_DES_CONTINUOUS_DAY_EXECUTION
                               else run.get("duration_hours"))
            if actual_duration != duration or isinstance(actual_duration, bool):
                reasons.append("invalid_duration")
            if run.get("execution") != expected_execution:
                reasons.append("inconsistent_replication_evidence")
            rows = [row for row in period.get("results") or []
                    if isinstance(row, dict) and row.get("queue_id") == queue_id]
            if len(rows) != 1:
                counts.append(None)
                reasons.append("missing_replication_evidence" if not rows else "inconsistent_replication_evidence")
                continue
            row = rows[0]
            counts.append(row.get("arrivals"))
            if (row.get("active") is not True or row.get("simulation_supported") is not True
                    or row.get("customer_conservation") is not True or period.get("conservation") is not True):
                reasons.append("inconsistent_replication_evidence")
        bounded = summarize_counts(counts, duration_hours=duration, envelope_mean=envelope,
                                   replications=count, family_size=len(pairs), base_seed=seed, conserved=conserved)
        if reasons:
            bounded.update(status="insufficient", mean_rate_lower=None, mean_rate_upper=None,
                           reason_codes=list(dict.fromkeys([*reasons, *bounded["reason_codes"]])))
        assessment["results"].append({"time": label, "queue_id": queue_id, **bounded})
    return assessment


def _attach_mean_routed_loads(plan: dict[str, Any], seed: int | None, count: int,
                              stored: dict[str, Any]) -> None:
    """Add each lane's mean routed arrivals over ``count`` paired replications.

    Replication 0 is ``stored`` itself (its trace and playback stay exactly as
    produced); the rest rerun the same plan with the next seeds of
    ``replication_seeds``. A lane absent from a run received no arrivals there.
    Only ``results`` rows gain ``arrivals_mean``/``lambda_routed_mean`` (as
    copies); the stored trace payload is untouched.
    """
    seeds: list[int | None] = (list(replication_seeds(seed, count)) if seed is not None
                               else [None] * count)
    runs = [stored] + [_run_selected_plan_des(plan, extra) for extra in seeds[1:]]
    totals: dict[tuple[str, str], float] = {}
    for run in runs:
        for period in run.get("periods") or []:
            for row in period.get("results") or []:
                key = (str(period.get("time")), str(row.get("queue_id")))
                totals[key] = totals.get(key, 0.0) + float(row.get("arrivals") or 0)
    for period in stored.get("periods") or []:
        duration = period.get("duration_hours") or stored.get("duration_hours") or 0.0
        rows = []
        for row in period.get("results") or []:
            mean = totals.get((str(period.get("time")), str(row.get("queue_id"))), 0.0) / len(runs)
            rows.append({**row, "arrivals_mean": mean,
                         "lambda_routed_mean": (mean / duration) if duration > 0 else None})
        period["results"] = rows
    stored["load_replications"] = {
        "count": count,
        "seeds": seeds,
        "basis": f"mean routed arrivals over {count} paired DES replications",
    }
    stored["selected_load_method"] = SELECTED_LOAD_METHOD
    stored["load_uncertainty"] = _selected_load_summaries(plan, seed, count, runs)


def _run_selected_plan_day_des(plan: dict[str, Any], seed: int | None) -> dict[str, Any]:
    """Execute the selected plan as one continuous day, or one continuous day per date (B13).

    Periods map to their configured operating segments on the DES clock
    (origin = earliest segment start); each period activates its persisted
    optimum lanes; breaks come from the setup at their wall-clock offsets.
    Lane rows keep the period-independent output shape; costs are not
    computed in this mode and stay null.

    A representative day is one run. A per-date plan with operating segments runs each calendar
    date as its own day from empty with its own seed (``date_seed``; ``per_date_days`` groups the periods and
    refuses a date it cannot lay out); each period's ``start_hours`` is on its own date's clock, the
    day totals are added up on the server and listed per date in ``days``.
    """
    scenario = plan["scenario"]
    setup = plan.get("setup") or {}
    records = plan["dataset"].normalized_json or []
    per_date = per_date_continuous(setup)
    labels = [str(p.get("time")) for p in plan["schedule"].get("periods") or []]
    try:
        des_breaks = resolve_des_breaks(setup)
        origin = des_day_start_minutes(setup)
        windows_by_key = {key: (low, high) for key, low, high in
                          (_segment_window(seg) for seg in setup.get("segments") or []
                           if isinstance(seg, dict))}
        groups = (per_date_days(setup, labels, {label: list(index_period_queues(records, label).values())
                                                for label in labels})
                  if per_date else [("", [(label, label) for label in labels])])
    except ValueError as exc:
        raise SelectedPlanError(str(exc)) from exc
    if origin is None:
        raise SelectedPlanError("A representative day needs configured operating segments.")
    optimum = {str(p.get("time")): [str(q) for q in ((p.get("optimum") or {}).get("active_queue_ids") or [])]
               for p in plan["schedule"].get("periods") or []}
    tie_order = [str(q) for q in setup.get("queue_ids", [])]
    periods_out: list[dict[str, Any]] = []
    days_out: list[dict[str, Any]] = []
    admitted_total = served_total = 0
    at_close_total: int | None = 0
    conserved = True
    simulated_hours = 0.0
    for date_index, (date, items) in enumerate(groups):
        windows: list[dict[str, Any]] = []
        for label, key in sorted(items, key=lambda item: windows_by_key.get(item[1], (0.0,))[0]) if per_date else items:
            if key not in windows_by_key:
                raise SelectedPlanError(f"Period {label} does not match a configured operating segment.")
            low, high = windows_by_key[key]
            queues = {}
            for queue_id, row in index_period_queues(records, label).items():
                scaled = dict(row)
                scaled["lambda"] = float(row.get("lambda") or 0.0) * plan["multiplier"]
                queues[queue_id] = scaled
            windows.append({
                "time": label, "start_hours": (low - origin) / 60.0, "end_hours": (high - origin) / 60.0,
                "active_queue_ids": optimum[label],
                "queues_by_id": queues,
            })
        try:
            day = run_routing_day_des(windows, tie_order=tie_order, seed=date_seed(seed, date_index),
                                      max_events=plan["max_events"], breaks=des_breaks)
        except ValueError as exc:
            raise SelectedPlanError(str(exc)) from exc
        day_conserved = day["customer_conservation"] is True
        conserved = conserved and day_conserved
        simulated_hours += day["day_hours"]
        admitted_total += day["admitted"]
        served_total += day["served"]
        at_close = day.get("in_system_at_close")
        at_close_total = None if at_close is None or at_close_total is None else at_close_total + at_close
        if per_date:
            days_out.append({"date": date, "admitted": day["admitted"], "served": day["served"],
                             "in_system_at_close": at_close, "customer_conservation": day_conserved,
                             "day_hours": day["day_hours"]})
        for window, period in zip(sorted(windows, key=lambda w: w["start_hours"]), day["periods"]):
            label = period["time"]
            lane_rows = []
            for lane in period["lanes"]:
                if not lane["active"] and not lane["arrivals"]:
                    continue
                lane_rows.append({
                    "time": label, "queue_id": lane["queue_id"], "server_id": lane["server_id"],
                    "lambda": _json_number(lane["lambda"]),
                    "lambda_routed": _json_number(lane["lambda_routed_sim"]),
                    "mu": None, "c": 1, "arrivals": lane["arrivals"], "served": lane["served"],
                    "waiting": None, "in_service": None, "abandoned": None,
                    "Wq_sim": _json_number(lane["Wq"]), "rho_sim": _json_number(lane["rho"]),
                    "max_queue": lane["max_queue"], "active": bool(lane["active"]),
                    "simulation_supported": True, "error": None,
                    "metric_provenance": "simulated", "customer_conservation": day_conserved,
                })
            events = [e for e in day["trace_events"] if e.get("segment_id") == label]
            periods_out.append({
                "time": label,
                "active_queue_ids": window["active_queue_ids"],
                "inactive_queue_ids": [q for q in tie_order if q not in window["active_queue_ids"]],
                "evaluation_status": "FEASIBLE" if day_conserved else "ERROR",
                "conservation": day_conserved,
                "start_hours": period["start_hours"],
                "duration_hours": period["duration_hours"],
                "total_lambda": _json_number(sum(float(r["lambda"] or 0.0) for r in lane_rows)),
                "total_cost": None, "server_cost": None, "waiting_cost": None,
                "results": lane_rows,
                "trace": {
                    "results": lane_rows, "trace": events,
                    "trace_hours": period["duration_hours"], "total_hours": day["day_hours"],
                    "event_count": len(events), "truncated": bool(day["trace_truncated"]),
                    "abandonment_supported": False,
                    "segments": [{"segment_id": f"{label}:{r['queue_id']}", "time": label,
                                  "queue_id": r["queue_id"], "lambda": r["lambda"], "mu": None, "c": 1,
                                  "selected_model": "Parallel M/G/1 (routing)",
                                  "simulation_supported": True, "error": None,
                                  "queue_structure": "separate", "initial_queue_depth": None,
                                  "final_queue_depth": None, "server_id": r["server_id"]}
                                 for r in lane_rows],
                },
            })
    result: dict[str, Any] = {
        "provenance": "SELECTED",
        "engine_version": ENGINE_VERSION,
        "execution": SELECTED_DES_CONTINUOUS_DAY_EXECUTION,
        "arrival_method": "Poisson stream per period at the period's total lambda",
        "routing_policy": "shortest system size with seeded fair ties",
        "service_sampling_method": "empirical per-lane resampling for the arrival period",
        "scenario_id": scenario.id,
        "analysis_id": scenario.analysis_id,
        "dataset_id": scenario.dataset_id,
        "target_utilization": plan["target"],
        "seed": seed,
        "duration_hours": simulated_hours,
        "max_events": plan["max_events"],
        "periods": periods_out,
        "admitted": admitted_total,
        "served": served_total,
        "in_system_at_close": at_close_total,
        "overall_conservation": conserved,
        "overall_status": "COMPLETED" if conserved else "ERROR",
    }
    if per_date:
        result["days"] = days_out
    return result


def _selected_mc_segments(plan: dict[str, Any], des_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Monte Carlo lane segments at DES-measured operating points.

    Each active lane is evaluated at its mean simulated routed throughput
    over the DES evidence's paired load replications, with service moments
    from its empirical samples — the same Parallel M/G/1
    mathematics as Current MC, applied to the selected schedule's measured
    loads. Inactive lanes have no arrivals and are not evaluated.
    """
    records = plan["dataset"].normalized_json or []
    segments: list[dict[str, Any]] = []
    for period in des_result.get("periods") or []:
        time_label = str(period.get("time", "Unknown"))
        by_id = index_period_queues(records, time_label)
        for row in period.get("results") or []:
            if not row.get("active"):
                continue
            queue_id = row.get("queue_id")
            samples = (by_id.get(str(queue_id)) or {}).get("service_samples_hours") or []
            clean = [float(sample) for sample in samples
                     if isinstance(sample, (int, float)) and not isinstance(sample, bool)
                     and math.isfinite(float(sample)) and float(sample) > 0]
            if not clean:
                raise SelectedPlanError(
                    f"Missing service samples for Monte Carlo lane {time_label}/{queue_id}.")
            mean_service = math.fsum(clean) / len(clean)
            mean_load = _json_number(row.get("lambda_routed_mean"))
            if mean_load is None:
                raise SelectedPlanError(
                    f"Missing mean routed load for Monte Carlo lane {time_label}/{queue_id}.")
            segments.append({
                "time": time_label,
                "queue_id": queue_id,
                "lambda": mean_load,
                "mu": 1.0 / mean_service,
                "variance": statistics.variance(clean) if len(clean) >= 2 else 0.0,
                "c": 1,
                "queue_structure": "separate_queues",
            })
    return segments


def _selected_mc_load_assessment(schedule: dict[str, Any], des_result: dict[str, Any],
                                  mc_rows: list[dict[str, Any]], *,
                                  layout: dict[str, tuple[float | None, float | None]] | None = None) -> dict[str, Any]:
    """Assess persisted sufficient statistics separately from unchanged raw MC rows."""
    pairs = _selected_required_pairs(schedule)
    load = des_result.get("load_replications") or {}
    count = load.get("count") if isinstance(load, dict) else None
    assessment = _selected_load_metadata(pairs, count)
    if pairs is None:
        return assessment
    source = des_result.get("load_uncertainty")
    valid_family = (isinstance(source, dict) and source.get("estimand") == ESTIMAND
                    and source.get("confidence_level") == CONFIDENCE_LEVEL
                    and type(source.get("family_size")) is int and source["family_size"] == len(pairs)
                    and type(source.get("replications")) is int and source["replications"] == count
                    and source.get("assumptions") == list(ASSUMPTIONS)
                    and des_result.get("selected_load_method") == SELECTED_LOAD_METHOD)
    source_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in (source.get("results") or []) if isinstance(source, dict) else []:
        if isinstance(row, dict) and isinstance(row.get("time"), str) and isinstance(row.get("queue_id"), str):
            source_rows.setdefault((row["time"], row["queue_id"]), []).append(row)
    raw_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in mc_rows:
        if isinstance(row, dict) and isinstance(row.get("time"), str) and isinstance(row.get("queue_id"), str):
            raw_rows.setdefault((row["time"], row["queue_id"]), []).append(row)
    for pair in pairs:
        matching = source_rows.get(pair, [])
        raw = raw_rows.get(pair, [])
        measurement = matching[0] if len(matching) == 1 else {}
        bounded = summary_bounds(measurement, replications=count, family_size=len(pairs),
                                 base_seed=des_result.get("seed"), conserved=des_result.get("overall_conservation"))
        reasons = list(bounded["reason_codes"])
        if not valid_family:
            reasons.append("invalid_family")
        if len(matching) != 1:
            reasons.append("missing_replication_evidence" if not matching else "inconsistent_replication_evidence")
        if layout is not None and (measurement.get("duration_hours"), measurement.get("envelope_mean")) != layout.get(pair[0]):
            reasons.append("inconsistent_replication_evidence")
        if len(raw) != 1:
            reasons.append("missing_replication_evidence" if not raw else "inconsistent_replication_evidence")
        propagated = assess_probability_bounds(bounded["mean_rate_lower"], bounded["mean_rate_upper"],
                                                 raw[0] if len(raw) == 1 else {})
        if reasons:
            # Unknown endpoints are missing evidence, not a fabricated arithmetic result.
            extra = [reason for reason in propagated["reason_codes"] if reason != "numeric_failure"]
            propagated.update(status="insufficient", failure_probability_lower=None, failure_probability_upper=None,
                              reason_codes=list(dict.fromkeys([*reasons, *extra])))
        assessment["results"].append({"time": pair[0], "queue_id": pair[1], **bounded, **propagated})
    return assessment


@router.post(
    "/{analysis_id}/workflow/simulation/mc/selected",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_selected_mc(
    analysis_id: int,
    payload: SelectedMcRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Run Monte Carlo for the selected plan at its DES-measured loads.

    Requires a selected-plan DES run for the same scenario first; the MC
    lanes, loads, and identity all derive from that evidence. Existing MC
    trial/threshold/CI semantics are reused unchanged.
    """
    analysis = own_analysis(db, user, analysis_id)
    try:
        plan = _require_selected_separate_plan(db, user, analysis)
    except SelectedPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    scenario = plan["scenario"]
    des_job = _latest_job(db, user, "workflow_des", analysis.id, scenario.id)
    if des_job is None:
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan DES before Monte Carlo for this scenario.",
        )
    des_params = des_job.params_json or {}
    if des_params.get("engine") != "selected-plan-routing-des":
        raise HTTPException(
            status_code=409,
            detail="Latest DES evidence is not a selected-plan run for this scenario.",
        )
    _require_setup_current(analysis, des_job)
    load = (des_job.result_json or {}).get("load_replications")
    if not isinstance(load, dict) or not isinstance(load.get("count"), int):
        raise HTTPException(
            status_code=409,
            detail="Selected-plan DES evidence has no mean routed loads. Rerun selected-plan DES.",
        )
    failure_threshold, threshold_source = _resolve_mc_failure_threshold(payload, _json_number(plan["target"]))
    # OD-G2 (spec 2026-09-26 §8.1): the DES evidence this run consumes must meet the Step 5
    # dependency rules before anything is computed or stored. Checked last, so every earlier
    # refusal keeps its own status and message.
    require_dependencies_current(db, user, analysis, des_job)
    try:
        segments = _selected_mc_segments(plan, des_job.result_json or {})
        rows = mc_simulate_segments(
            segments,
            num_trials=payload.num_trials,
            failure_threshold=failure_threshold,
            seed=payload.seed,
            failure_rate_cap=payload.failure_rate_cap,
        )
    except SelectedPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result = {
        "provenance": "SELECTED",
        "engine_version": ENGINE_VERSION,
        "method": "analytical parameter perturbation at DES-measured lane loads",
        "scenario_id": scenario.id,
        "analysis_id": analysis.id,
        "dataset_id": scenario.dataset_id,
        "des_job_id": des_job.id,
        "results": rows,
        "selected_load_method": SELECTED_LOAD_METHOD,
        "load_uncertainty": _selected_mc_load_assessment(
            plan["schedule"], des_job.result_json or {}, rows, layout=_selected_load_layout(plan)),
    }
    job = _save_job(
        db, user, "workflow_mc", analysis, scenario,
        {**payload.model_dump(), "des_job_id": des_job.id,
         "engine": "selected-plan-measured-mc",
         "failure_threshold": failure_threshold,
         "failure_threshold_source": threshold_source,
         "load_replications": load["count"],
         "load_seeds": load.get("seeds"),
         "lambda_basis": load.get("basis"), "selected_load_method": SELECTED_LOAD_METHOD},
        result, settings, plan["dataset"],
    )
    return {"evidence": _job_out(job)}


def validate_selected_plan(schedule: dict[str, Any], des_result: dict[str, Any],
                           mc_rows: list[dict[str, Any]], failure_cap: float, *,
                           mc_result: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate a selected plan from persisted DES and MC evidence only.

    Required evidence derives from the schedule's persisted active lane IDs
    per period — never from array positions or regenerated subsets. Each
    period reuses the verified FAIL > insufficient > pass verdict over its
    (time, queue_id) pairs; DES runs that are unconserved or unevaluable
    make their period insufficient (errored evidence, never a pass). The
    overall verdict applies the same precedence across all required pairs,
    so one failing period or lane can never be averaged away.
    """
    sched_periods = schedule.get("periods") or []
    required = _selected_required_pairs(schedule)
    computed = _selected_mc_load_assessment(schedule, des_result, mc_rows)
    recorded = (mc_result or {}).get("load_uncertainty")
    family_ok = (required is not None and isinstance(recorded, dict)
                 and (mc_result or {}).get("selected_load_method") == SELECTED_LOAD_METHOD
                 and des_result.get("selected_load_method") == SELECTED_LOAD_METHOD
                 and (mc_result or {}).get("results") == mc_rows
                 and all(recorded.get(key) == computed[key]
                         for key in ("estimand", "confidence_level", "family_size", "replications", "assumptions")))
    computed_by_pair = {(row["time"], row["queue_id"]): row for row in computed["results"]}
    recorded_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in (recorded.get("results") or []) if isinstance(recorded, dict) else []:
        if isinstance(row, dict) and isinstance(row.get("time"), str) and isinstance(row.get("queue_id"), str):
            recorded_by_pair.setdefault((row["time"], row["queue_id"]), []).append(row)
    des_by_time = {str(p.get("time")): p for p in (des_result.get("periods") or [])
                   if isinstance(p, dict)}
    mc_by_pair = {(str(row.get("time", "")), str(row.get("queue_id", ""))): row
                  for row in mc_rows or []
                  if isinstance(row, dict) and isinstance(row.get("queue_id"), str)}
    periods_out: list[dict[str, Any]] = []
    required_pairs: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    inadequate: list[tuple[str, str]] = []
    statuses: list[str] = []
    all_queue_rows: list[dict[str, Any]] = []
    for sched in sched_periods:
        if not isinstance(sched, dict):
            continue
        time_label = str(sched.get("time", "Unknown"))
        optimum = sched.get("optimum") or {}
        active = [str(q) for q in (optimum.get("active_queue_ids") or [])]
        des_period = des_by_time.get(time_label)
        des_lanes = {(str(item.get("queue_id"))): item
                     for item in ((des_period or {}).get("results") or [])
                     if isinstance(item, dict)}
        des_ok = (
            des_period is not None
            and des_period.get("conservation") is True
            and all(q in des_lanes and des_lanes[q].get("simulation_supported") is True
                    for q in active)
        )
        des_reason = None
        if des_period is None:
            des_reason = "No selected-plan DES evidence for this period."
        elif des_period.get("conservation") is not True:
            des_reason = "Selected-plan DES evidence failed customer conservation."
        elif not des_ok:
            des_reason = "Selected-plan DES evidence is missing active lanes."
        pairs = [(time_label, q) for q in active]
        required_pairs.extend(pairs)
        raw_verdict = _separate_validation_verdict(pairs, mc_by_pair, failure_cap, use_exact_counts=True)
        raw_by_id = {row["queue_id"]: row for row in raw_verdict["results"]}
        queue_rows = []
        period_statuses = []
        for pair in pairs:
            queue_id = pair[1]
            item = raw_by_id.get(queue_id, {"time": time_label, "queue_id": queue_id,
                                          "selected_model": None, "mc_failure_rate": None,
                                          "mc_failure_rate_adequate": None, "failure_rate_cap": failure_cap,
                                          "validation_verdict": "missing"})
            raw_status = item["validation_verdict"]
            assessment = dict(computed_by_pair.get(pair, {"status": "insufficient", "reason_codes": ["invalid_family"]}))
            saved = recorded_by_pair.get(pair, [])
            reasons = []
            if not family_ok or len(saved) != 1 or saved[0] != assessment:
                reasons.append("missing_replication_evidence" if not saved else "inconsistent_replication_evidence")
            if not des_ok:
                reasons.append("inconsistent_replication_evidence")
            if raw_status not in ("pass", "fail"):
                reasons.append("raw_mc_inadequate")
            raw = mc_by_pair.get(pair, {})
            if isinstance(raw.get("failure_rate_cap"), bool) or raw.get("failure_rate_cap") != failure_cap:
                reasons.append("unsupported_mc_configuration")
            if reasons:
                assessment.update(status="insufficient", failure_probability_lower=None, failure_probability_upper=None,
                                  reason_codes=list(dict.fromkeys([*reasons, *assessment["reason_codes"]])))
            status = assessment["status"]
            statuses.append(status)
            period_statuses.append(status)
            if status == "fail":
                failed.append(pair)
            elif status != "pass":
                inadequate.append(pair)
            lane = des_lanes.get(queue_id, {})
            queue_rows.append({
                **item,
                "raw_mc_verdict": raw_status,
                "validation_verdict": status if status in ("pass", "fail") else "inadequate",
                "load_assessment": assessment,
                "rho_sim": _json_number(lane.get("rho_sim")),
                "Wq_sim": _json_number(lane.get("Wq_sim")),
                "served": lane.get("served"),
            })
        all_queue_rows.extend(queue_rows)
        periods_out.append({
            "time": time_label,
            "active_queue_ids": active,
            "status": aggregate_assessment_status(period_statuses, family_size=len(pairs)),
            "des_ok": des_ok,
            "des_reason": des_reason,
            "queues": queue_rows,
        })
    overall = {"status": aggregate_assessment_status(statuses, family_size=len(required) if required is not None else 0),
               "failed": failed, "inadequate": inadequate, "total": len(required_pairs), "results": all_queue_rows}
    family = {key: value for key, value in computed.items() if key != "results"}
    family.update(pass_count=statuses.count("pass"), fail_count=statuses.count("fail"),
                  insufficient_count=statuses.count("insufficient"))
    return {"periods": periods_out, "verdict": overall,
            "selected_load_method": SELECTED_LOAD_METHOD, "load_uncertainty": family}


@router.post(
    "/{analysis_id}/workflow/simulation/validation/selected",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def run_selected_validation(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Validate the selected plan from its persisted DES and MC evidence.

    Consumes only evidence already persisted for exactly the selected
    scenario: the DES job, the MC job derived from that DES job, and the
    immutable schedule. Nothing is re-optimized, rerun, or recomputed.
    """
    analysis = own_analysis(db, user, analysis_id)
    try:
        plan = _require_selected_separate_plan(db, user, analysis)
    except SelectedPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    scenario = plan["scenario"]
    des_job = _latest_job(db, user, "workflow_des", analysis.id, scenario.id)
    if des_job is None or (des_job.params_json or {}).get("engine") != "selected-plan-routing-des":
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan DES before validating this scenario.",
        )
    mc_job = _latest_job(db, user, "workflow_mc", analysis.id, scenario.id)
    if mc_job is None or (mc_job.params_json or {}).get("engine") != "selected-plan-measured-mc":
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan Monte Carlo before validating this scenario.",
        )
    if (mc_job.params_json or {}).get("des_job_id") != des_job.id:
        raise HTTPException(
            status_code=409,
            detail="Monte Carlo evidence is stale for the latest selected-plan DES. Rerun Monte Carlo.",
        )
    _require_setup_current(analysis, des_job, mc_job)
    failure_cap = (mc_job.params_json or {}).get("failure_rate_cap")
    if (
        not isinstance(failure_cap, (int, float))
        or isinstance(failure_cap, bool)
        or not math.isfinite(float(failure_cap))
    ):
        raise HTTPException(
            status_code=422,
            detail="Selected Monte Carlo evidence has no usable failure cap.",
        )
    # OD-G2 (spec 2026-09-26 §8.1): the DES and MC evidence this run consumes must meet the Step 5
    # dependency rules before anything is computed or stored. Checked last, so every earlier
    # refusal keeps its own status and message.
    require_dependencies_current(db, user, analysis, des_job, mc_job)
    des_result = des_job.result_json or {}
    mc_rows = ((mc_job.result_json or {}).get("results") or [])
    outcome = validate_selected_plan(
        plan["schedule"], des_result, mc_rows, float(failure_cap), mc_result=mc_job.result_json or {})
    result = {
        "provenance": "SELECTED",
        "engine_version": ENGINE_VERSION,
        "scenario_id": scenario.id,
        "analysis_id": analysis.id,
        "dataset_id": scenario.dataset_id,
        "des_job_id": des_job.id,
        "mc_job_id": mc_job.id,
        "failure_rate_cap": float(failure_cap),
        "periods": outcome["periods"],
        "verdict": outcome["verdict"],
        "selected_load_method": SELECTED_LOAD_METHOD,
        "load_uncertainty": outcome["load_uncertainty"],
    }
    job = _save_job(
        db, user, "workflow_validation", analysis, scenario,
        {"des_job_id": des_job.id, "mc_job_id": mc_job.id,
         "failure_rate_cap": float(failure_cap), "selected_load_method": SELECTED_LOAD_METHOD},
        result, settings, plan["dataset"],
    )
    return {"evidence": _job_out(job)}


def _derive_selected_decision(*, scenario: dict[str, Any], schedule: dict[str, Any],
                              des_result: dict[str, Any],
                              validation_result: dict[str, Any],
                              failure_cap: float) -> dict[str, Any]:
    """Decide a selected Separate plan from persisted evidence only.

    Rule table (from the frozen shared Decision semantics):
      missing/inconsistent evidence            -> INSUFFICIENT EVIDENCE
      validation FAIL                          -> REVISE (failed periods listed)
      validation INSUFFICIENT                  -> INSUFFICIENT EVIDENCE
      validation PASS + conserved DES          -> CONDITIONAL, because the
        adopt/conditional split keys off modeled savings and Separate plans
        have no comparable Current cost basis. ADOPT is unreachable until
        such a basis exists; this is stated in the rationale, never hidden.
    A validation PASS paired with unconserved DES is an evidence
    inconsistency, never a success. Staffing counts are described, never
    recomputed; no replacement schedule is produced.
    """
    name = scenario.get("name", "Unnamed plan")
    periods = schedule.get("periods") or []
    verdict = validation_result.get("verdict") or {}
    status = verdict.get("status")
    failed = verdict.get("failed") or []
    inadequate = verdict.get("inadequate") or []
    total = verdict.get("total")
    failed_times = sorted({str(pair[0]) for pair in failed
                           if isinstance(pair, (list, tuple)) and pair})
    inadequate_times = sorted({str(pair[0]) for pair in inadequate
                               if isinstance(pair, (list, tuple)) and pair})
    lane_delta: int | None = None
    deltas = []
    for period in periods:
        optimal = period.get("optimal_active_lanes")
        current = period.get("current_active_lanes")
        if isinstance(optimal, int) and isinstance(current, list):
            deltas.append(optimal - len(current))
    if deltas and len(deltas) == len(periods):
        lane_delta = sum(deltas)
    facts = {
        "selected_target": schedule.get("target_utilization"),
        "validation_checks": total,
        "failed_checks": len(failed),
        "inadequate_checks": len(inadequate),
        "failure_rate_cap": failure_cap,
        "lane_delta": lane_delta,
        "periods": len(periods),
    }
    base = {
        "scenario_id": scenario.get("id"),
        "scenario_name": name,
        "dataset_id": scenario.get("dataset_id"),
        "facts": facts,
        "failed_periods": failed_times,
        "inadequate_periods": inadequate_times,
        "provenance": "SELECTED",
        "selected_load_method": validation_result.get("selected_load_method"),
        "load_uncertainty": validation_result.get("load_uncertainty"),
        "provenance_warning": (
            "Analytical estimates and simulated results are decision support, "
            "not observed future outcomes."
        ),
    }
    conserved = des_result.get("overall_conservation") is True
    if not conserved:
        return {
            **base,
            "status": "insufficient_evidence",
            "headline": "Insufficient evidence to make a management recommendation.",
            "recommendation": (
                "Selected-plan DES evidence failed customer conservation; "
                "validation cannot be trusted. Rerun Simulation before deciding."
            ),
            "rationale": [
                f"Selected Scenario: {name} (ID {scenario.get('id')}).",
                "DES customer conservation failed: evidence is inconsistent.",
            ],
            "missing_evidence": ["trustworthy DES evidence with customer conservation"],
        }
    if status not in ("pass", "fail", "insufficient"):
        return {
            **base,
            "status": "insufficient_evidence",
            "headline": "Insufficient evidence to make a management recommendation.",
            "recommendation": "Complete the missing workflow evidence before making an adoption decision.",
            "rationale": [
                f"Selected Scenario: {name} (ID {scenario.get('id')}).",
                f"Validation verdict is missing or unrecognized: {status!r}.",
            ],
            "missing_evidence": ["a completed Scenario Validation run"],
        }
    if status == "fail":
        passed = total - len(failed) - len(inadequate) if isinstance(total, int) else None
        return {
            **base,
            "status": "revise",
            "headline": f'Do not adopt Scenario "{name}" yet.',
            "recommendation": (
                f"This saved run did not pass {len(failed)} of "
                f"{total} validation checks "
                f"({', '.join(failed_times) if failed_times else 'unspecified periods'}). "
                "Review the plan and estimated loads, then revise and re-test."
            ),
            "rationale": [
                f"Selected Scenario: {name} (ID {scenario.get('id')}).",
                f"Validation: {passed} of {total} checks passed."
                if passed is not None else "Validation checks failed.",
                f"Failed periods: {', '.join(failed_times) if failed_times else 'unspecified'}.",
            ],
            "missing_evidence": [],
        }
    if status == "insufficient":
        return {
            **base,
            "status": "insufficient_evidence",
            "headline": "Insufficient evidence to make a management recommendation.",
            "recommendation": (
                "The completed checks could not show whether this plan passes in every period. "
                "Do not adopt it on this run alone; review the plan and its estimated loads first."
            ),
            "rationale": [
                f"Selected Scenario: {name} (ID {scenario.get('id')}).",
                f"Inadequate periods: {', '.join(inadequate_times) if inadequate_times else 'unspecified'}.",
            ],
            # OQ-1 (owner 2026-11-11): a completed but inconclusive validation is not
            # missing evidence; the Decision names its inadequate periods instead.
            "missing_evidence": [],
        }
    return {
        **base,
        "status": "conditional",
        "headline": f'Consider Scenario "{name}" conditionally.',
        "recommendation": (
            f"All {total} validation checks passed for this run. Modeled savings are "
            "unavailable for Separate plans (no comparable Current cost basis). "
            "Review the estimated loads and costs before using the plan."
        ),
        "rationale": [
            f"Selected Scenario: {name} (ID {scenario.get('id')}).",
            f"Validation: {total} of {total} checks passed.",
            "Modeled savings unavailable: no Current server-cost basis for comparison.",
            f"Net lane change across periods: {lane_delta:+d}."
            if lane_delta is not None else "Net lane change unavailable.",
        ],
        "missing_evidence": [],
    }


@router.post(
    "/{analysis_id}/workflow/decision/selected",
    dependencies=[Depends(user_rate_limit("compute"))],
)
def create_selected_decision(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Decide the selected Separate plan from its persisted evidence chain.

    Verifies the exact scenario/DES/MC/validation identity chain, applies
    the frozen Decision taxonomy to the validation verdict, and persists a
    scenario-scoped decision job. Nothing is re-optimized or rerun.
    """
    analysis = own_analysis(db, user, analysis_id)
    # Evidence recorded under another Setup is reported as such before the
    # (then also stale) plan is resolved, so the user learns to rerun.
    selection = _latest_job(db, user, "workflow_selection", analysis.id)
    selected_id = (selection.params_json or {}).get("scenario_id") if selection else None
    if isinstance(selected_id, int):
        for kind in ("workflow_des", "workflow_mc", "workflow_validation"):
            prior = _latest_job(db, user, kind, analysis.id, selected_id)
            if prior is not None:
                _require_setup_current(analysis, prior)
    try:
        plan = _require_selected_separate_plan(db, user, analysis)
    except SelectedPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    scenario = plan["scenario"]
    des_job = _latest_job(db, user, "workflow_des", analysis.id, scenario.id)
    if des_job is None or (des_job.params_json or {}).get("engine") != "selected-plan-routing-des":
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan DES before deciding for this scenario.",
        )
    mc_job = _latest_job(db, user, "workflow_mc", analysis.id, scenario.id)
    if mc_job is None or (mc_job.params_json or {}).get("engine") != "selected-plan-measured-mc":
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan Monte Carlo before deciding for this scenario.",
        )
    if (mc_job.params_json or {}).get("des_job_id") != des_job.id:
        raise HTTPException(
            status_code=409,
            detail="Monte Carlo evidence is stale for the latest selected-plan DES. Rerun Monte Carlo.",
        )
    validation_job = _latest_job(db, user, "workflow_validation", analysis.id, scenario.id)
    if validation_job is None:
        raise HTTPException(
            status_code=404,
            detail="Run selected-plan Validation before deciding for this scenario.",
        )
    validation_params = validation_job.params_json or {}
    if (validation_params.get("des_job_id") != des_job.id
            or validation_params.get("mc_job_id") != mc_job.id):
        raise HTTPException(
            status_code=409,
            detail="Validation evidence is stale for the latest Simulation evidence. Rerun Validation.",
        )
    _require_setup_current(analysis, des_job, mc_job, validation_job)
    require_dependencies_current(db, user, analysis, des_job, mc_job, validation_job)
    validation_result = validation_job.result_json or {}
    if validation_result.get("scenario_id") != scenario.id:
        raise HTTPException(
            status_code=409,
            detail="Validation evidence belongs to a different scenario.",
        )
    failure_cap = (mc_job.params_json or {}).get("failure_rate_cap")
    decision = _derive_selected_decision(
        scenario={"id": scenario.id, "name": scenario.name,
                  "dataset_id": scenario.dataset_id},
        schedule=plan["schedule"],
        des_result=des_job.result_json or {},
        validation_result=validation_result,
        failure_cap=float(failure_cap) if isinstance(failure_cap, (int, float)) else 0.0,
    )
    if settings.local_credits and decision["missing_evidence"]:
        return {"decision": decision, "persisted": False}
    selection = _latest_job(db, user, "workflow_selection", analysis.id)
    _require_selection_dataset_generation(selection, plan["dataset"])
    decision["evidence_ids"] = {
        "selection": selection.id if selection else None,
        "des": des_job.id,
        "mc": mc_job.id,
        "validation": validation_job.id,
    }
    job = _save_job(
        db, user, "workflow_decision", analysis, scenario,
        {"validation_job_id": validation_job.id, "des_job_id": des_job.id,
         "mc_job_id": mc_job.id, "selected_load_method": SELECTED_LOAD_METHOD},
        decision, settings, plan["dataset"],
    )
    return {"decision": decision, "persisted": True, "evidence": _job_out(job)}


@router.post("/{analysis_id}/workflow/decision")
def create_decision(
    analysis_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    analysis = own_analysis(db, user, analysis_id)
    evidence = _current_evidence(db, user, analysis)
    scenario, dataset, selection = _selected_scenario_and_dataset(db, user, analysis)
    if (analysis.queue_setup_json or {}).get("queue_structure") == "separate_queues":
        # Separate plans are decided only from the selected-plan evidence chain;
        # the shared rules here must never produce or persist a verdict for them.
        result = _derive_decision(analysis, None, {**evidence, "des": None, "validation": None})
        missing = "the selected-plan Decision (POST /workflow/decision/selected)"
        result["missing_evidence"] = [missing]
        result["rationale"] = [f"Missing: {missing}."]
        return {"decision": result, "persisted": False}
    # OD-UX-13 "Full-day run first": an eligible full-day run of the selected plan decides the basis.
    full_day = _eligible_full_day_run(db, user, analysis, scenario, dataset)
    if _shared_arrival_allowance(analysis):
        if full_day is None:
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_run_required"})
        if evidence["mc"] is None or not _arrival_cutoff_check_matches(evidence["mc"]["params"], full_day):
            raise HTTPException(status_code=422, detail={"code": "arrival_cutoff_check_required"})
    if scenario is not None and full_day is not None:
        result = _derive_full_day_decision(analysis, scenario, evidence, full_day)
    else:
        result = {**_derive_decision(analysis, scenario, evidence), "basis": PERIOD_BASIS}
    requires_complete_evidence = settings.local_credits or bool(_shared_arrival_allowance(analysis))
    if scenario is None or dataset is None or (requires_complete_evidence and result["missing_evidence"]):
        return {"decision": result, "persisted": False}
    _require_selection_dataset_generation(selection, dataset)
    job = _save_job(
        db, user, "workflow_decision", analysis, scenario,
        {"evidence_ids": result["evidence_ids"], "basis": result["basis"]}, result, settings, dataset,
    )
    return {"decision": result, "persisted": True, "evidence": _job_out(job)}
