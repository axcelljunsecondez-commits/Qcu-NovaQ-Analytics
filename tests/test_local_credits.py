"""Local credit behavior through authenticated requests and durable storage."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text

from backend.api import workflow
from backend.api.email_delivery import FakeEmailSender
from backend.api.main import create_app
from backend.api.settings import Settings
from backend.db.models import CreditAction, CreditGrant, Job
from tests.helpers import add_session_row, create_user, csrf_header, login
from tests.test_b4a_continuous_preview import _choose_rule, _compat
from tests.test_workflow_api import _workspace

OPTIMIZE = {"segments": [{"time": "08:00-09:00", "lambda": 1, "mu": 10, "c": 1}]}
DES = {"sim_hours": 2, "max_events": 100, "seed": 7}
VALIDATION = {
    "des_sim_hours": 2, "mc_trials": 200, "mc_failure_threshold": 1,
    "mc_failure_rate_cap": 1, "seed": 7,
}
PRICES = {"generate_plans": 4, "run_current": 4, "run_suggested": 4, "run_checks": 8}


@pytest.fixture
def credit_app(db_engine, monkeypatch):
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_LOCAL_CREDITS", "1")
    return create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())


@pytest.fixture
def local(credit_app):
    return TestClient(credit_app, raise_server_exceptions=False)


def _ok(response, status_code=200):
    assert response.status_code == status_code, response.text
    return response.json()


def _credits(client):
    return _ok(client.get("/billing/credits"))


def _post(client, path, body=None, *, key=None):
    headers = {**csrf_header(client), "Idempotency-Key": key or str(uuid4())}
    return client.post(path, headers=headers, json=body)


def _signed_in_workspace(local, db_engine):
    analysis_id, scenario_id = _workspace(db_engine)
    assert login(local, "owner@example.com", "pw") == 200
    base = f"/analyses/{analysis_id}"
    _ok(_post(local, base + "/workflow/selection", {"scenario_id": scenario_id}))
    return base


def test_legacy_routes_and_billing_are_disabled_by_default(client, db_engine):
    assert client.get("/billing/credits").status_code == 404
    assert client.post("/billing/test-grants", json={"kind": "top_up"}).status_code == 404
    create_user(db_engine, "legacy@example.com", "pw")
    assert login(client, "legacy@example.com", "pw") == 200
    assert client.post("/optimize/batch", json=OPTIMIZE).status_code == 200


@pytest.mark.parametrize("environment", ["integration", "production"])
def test_local_credits_cannot_be_enabled_outside_local_or_test(monkeypatch, environment):
    monkeypatch.setenv("NOVAQ_ENV", environment)
    monkeypatch.setenv("NOVAQ_LOCAL_CREDITS", "1")
    with pytest.raises(ValueError, match="available only in development or test"):
        Settings()


def test_trial_is_passive_account_scoped_and_requires_verified_email(local, db_engine, session_factory):
    assert local.get("/billing/credits").status_code == 401
    assert local.post("/optimize/batch", json=OPTIMIZE).status_code == 401
    pending = create_user(db_engine, "pending@example.com", None, verified=False)
    add_session_row(db_engine, pending.id, "test-unverified-billing-session")
    local.cookies.set("novaq_session", "test-unverified-billing-session")
    local.cookies.set("novaq_csrf", "test-billing-csrf")
    assert _credits(local) == {"enabled": True, "available_credits": 0, "prices": PRICES, "grants": []}
    assert _ok(_post(local, "/billing/test-grants", {"kind": "top_up"}), 403)["detail"]["code"] == (
        "verified_email_required"
    )
    assert _ok(_post(local, "/optimize/batch", OPTIMIZE), 403)["detail"]["code"] == "verified_email_required"
    local.cookies.clear()
    create_user(db_engine, "trial@example.com", "pw")
    assert login(local, "trial@example.com", "pw") == 200
    expected = {
        "enabled": True, "available_credits": 20, "prices": PRICES,
        "grants": [{"id": None, "kind": "trial", "remaining": 20, "expires_at": None}],
    }
    assert _credits(local) == expected
    assert _credits(local) == expected
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CreditGrant)) == 0


def test_run_chain_charges_exactly_twenty_and_saved_reports_stay_accessible(local, db_engine, session_factory):
    base = _signed_in_workspace(local, db_engine)
    invalid = _ok(_post(local, base + "/workflow/decision"))
    assert invalid["persisted"] is False and invalid["decision"]["missing_evidence"]
    assert _credits(local)["available_credits"] == 20
    _ok(_post(local, "/optimize/batch", OPTIMIZE))
    _ok(_post(local, base + "/workflow/simulation/des/current", DES))
    _ok(_post(local, base + "/workflow/simulation/des", DES))
    assert _credits(local)["available_credits"] == 8
    _ok(_post(local, base + "/workflow/simulation/validation", VALIDATION))
    assert _credits(local)["available_credits"] == 8
    key = str(uuid4())
    decision = _ok(_post(local, base + "/workflow/decision", key=key))
    assert decision["persisted"] is True and decision["decision"]["status"] == "adopt"
    assert _ok(_post(local, base + "/workflow/decision", key=key)) == decision
    assert _credits(local)["available_credits"] == 0
    assert _ok(_post(local, base + "/workflow/decision"), 402)["detail"]["required_credits"] == 8
    assert _ok(local.get(base + "/workflow"))["decision"]["id"] == decision["evidence"]["id"]
    assert local.get(base + "/reports/full.pdf").status_code == 200
    assert local.get(base + "/reports/full.xlsx").status_code == 200
    inputs = {"lambda": 1, "mu": 2}
    assert local.post("/analysis/mm1", json=inputs).status_code == 200
    with TestClient(local.app) as guest:
        assert guest.post("/public/calculator/mm1", json=inputs).status_code == 200
    with session_factory() as db:
        assert db.scalars(select(CreditAction.charged).order_by(CreditAction.created_at)).all() == [4, 4, 4, 8]
        assert db.scalar(select(func.count()).select_from(Job).where(Job.kind == "workflow_decision")) == 1


def test_continuous_plans_classify_current_and_suggested_and_preview_and_replay_are_free(
    local, db_engine, session_factory,
):
    base = _signed_in_workspace(local, db_engine)
    analysis_id = int(base.rsplit("/", 1)[-1])
    _choose_rule(local, analysis_id)
    assert _compat(local, analysis_id)["plans"]["current"]["compatible"]
    for plan in ("current", "suggested"):
        settings = {"plan": plan, "seed": 42, "replications": 1}
        key = str(uuid4())
        run = _ok(_post(local, base + "/continuous/runs", settings, key=key))["evidence"]
        assert _ok(_post(local, base + "/continuous/runs", settings, key=key))["evidence"]["id"] == run["id"]
        assert local.get(f"{base}/continuous/runs/{run['id']}").status_code == 200
        assert local.get(f"{base}/continuous/runs/{run['id']}/replications/0/playback").status_code == 200
    assert _credits(local)["available_credits"] == 12
    with session_factory() as db:
        assert db.scalars(select(CreditAction.action).order_by(CreditAction.created_at)).all() == [
            "run_current", "run_suggested",
        ]


def test_expiration_first_and_idempotent_test_grants(local, db_engine, session_factory):
    create_user(db_engine, "grants@example.com", "pw")
    assert login(local, "grants@example.com", "pw") == 200
    key = str(uuid4())
    top_up = _ok(_post(local, "/billing/test-grants", {"kind": "top_up"}, key=key))
    assert top_up["available_credits"] == 70
    assert _ok(_post(local, "/billing/test-grants", {"kind": "top_up"}, key=key)) == top_up
    assert _ok(_post(local, "/billing/test-grants", {"kind": "monthly"}, key=key), 409)["detail"]["code"] == (
        "credit_idempotency_conflict"
    )
    monthly = _ok(_post(local, "/billing/test-grants", {"kind": "monthly"}))
    assert monthly["available_credits"] == 320
    assert _ok(_post(local, "/billing/test-grants", {"kind": "monthly"}), 409)["detail"]["code"] == (
        "monthly_grant_already_active"
    )
    with session_factory() as db:
        dated = db.scalars(select(CreditGrant).where(CreditGrant.expires_at.is_not(None))).all()
        assert all(grant.expires_at - grant.created_at == timedelta(days=30) for grant in dated)
        expiring = next(grant for grant in dated if grant.kind == "top_up")
        expiring.remaining = 2
        db.commit()
    _ok(_post(local, "/optimize/batch", OPTIMIZE))
    remaining = {grant["kind"]: grant["remaining"] for grant in _credits(local)["grants"]}
    assert remaining == {"top_up": 0, "monthly": 248, "trial": 20}
    with session_factory() as db:
        action = db.scalar(select(CreditAction).where(CreditAction.charged == 4))
        assert action is not None and [part["credits"] for part in action.allocation] == [2, 2]
        grant = db.scalar(select(CreditGrant).where(CreditGrant.kind == "monthly"))
        grant.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    assert _credits(local)["available_credits"] == 20
    assert _ok(_post(local, "/billing/test-grants", {"kind": "monthly"}))["available_credits"] == 270


def test_csrf_cors_and_reused_keys_across_actions(local, db_engine):
    create_user(db_engine, "security@example.com", "pw")
    assert login(local, "security@example.com", "pw") == 200
    key = str(uuid4())
    assert local.post("/optimize/batch", headers={"Idempotency-Key": key}, json=OPTIMIZE).status_code == 403
    assert local.post("/optimize/batch", headers=csrf_header(local), json=OPTIMIZE).status_code == 422
    allowed = local.options("/optimize/batch", headers={
        "Origin": "http://localhost", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type, x-csrf-token, idempotency-key",
    })
    assert allowed.status_code == 200 and "idempotency-key" in allowed.headers["access-control-allow-headers"].lower()
    _ok(_post(local, "/optimize/batch", OPTIMIZE, key=key))
    for path, body in [
        ("/optimize/batch", {**OPTIMIZE, "max_servers": 2}),
        ("/simulation/des", OPTIMIZE),
        ("/billing/test-grants", {"kind": "top_up"}),
    ]:
        assert _ok(_post(local, path, body, key=key), 409)["detail"]["code"] == "credit_idempotency_conflict"
    assert _credits(local)["available_credits"] == 16
    local.cookies.clear()
    create_user(db_engine, "another@example.com", "pw")
    assert login(local, "another@example.com", "pw") == 200
    _ok(_post(local, "/optimize/batch", OPTIMIZE, key=key))
    assert _credits(local)["available_credits"] == 16


def test_exception_after_existing_commit_rolls_back_evidence_and_debit(
    local, db_engine, session_factory, monkeypatch,
):
    base = _signed_in_workspace(local, db_engine)
    original = workflow._job_out

    def raise_on_current(job):
        if job.kind == "workflow_des_current":
            raise RuntimeError("test failure after the handler requested a commit")
        return original(job)

    key = str(uuid4())
    path = base + "/workflow/simulation/des/current"
    with monkeypatch.context() as temporary:
        temporary.setattr(workflow, "_job_out", raise_on_current)
        assert _post(local, path, DES, key=key).status_code == 500
    assert _credits(local)["available_credits"] == 20
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Job).where(Job.kind == "workflow_des_current")) == 0
        assert db.get(CreditAction, (1, key)) is None
    _ok(_post(local, path, DES, key=key))
    assert _credits(local)["available_credits"] == 16


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_requests_cannot_duplicate_or_overspend(local, db_engine, session_factory, same_key):
    create_user(db_engine, "concurrent@example.com", "pw")
    assert login(local, "concurrent@example.com", "pw") == 200
    _ok(_post(local, "/optimize/batch", OPTIMIZE))
    with session_factory() as db:
        grant = db.scalar(select(CreditGrant).where(CreditGrant.kind == "trial"))
        grant.remaining = 4
        db.commit()
    barrier = Barrier(2)
    key = str(uuid4())

    def post(request_key):
        barrier.wait(timeout=10)
        return _post(local, "/optimize/batch", OPTIMIZE, key=request_key)

    keys = [key, key if same_key else str(uuid4())]
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(post, keys))
    statuses = sorted(response.status_code for response in responses)
    expected = ([200, 200], [200, 409]) if same_key else ([200, 402], [200, 409])
    assert statuses in expected
    assert _credits(local)["available_credits"] == 0
    with session_factory() as db:
        assert db.scalar(select(func.sum(CreditAction.charged))) == 8
        assert db.scalar(select(func.count()).select_from(CreditAction)) == 2


def test_credit_migration_adds_only_credit_tables_and_preserves_existing_users(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'credit-migration.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0008")
    engine = create_engine(url)
    try:
        original = set(inspect(engine).get_table_names())
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO users (email,email_normalized,role,active) "
                "VALUES ('owner@example.com','owner@example.com','analyst',true)"
            ))
        command.upgrade(cfg, "0009")
        assert set(inspect(engine).get_table_names()) - original == {"credit_grants", "credit_actions"}
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT email FROM users")) == "owner@example.com"
            assert connection.scalar(text("SELECT count(*) FROM credit_grants")) == 0
        command.downgrade(cfg, "0008")
        assert set(inspect(engine).get_table_names()) == original
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT email FROM users")) == "owner@example.com"
    finally:
        engine.dispose()
