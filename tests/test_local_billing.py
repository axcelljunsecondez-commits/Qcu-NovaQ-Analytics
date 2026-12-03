"""Exercise the opt-in owner ledger with real API sessions and disposable databases."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

from backend.api import billing
from backend.api.email_delivery import FakeEmailSender
from backend.api.main import create_app
from backend.api.settings import Settings
from backend.api.trash import purge_expired_trash
from backend.db.billing_models import WELCOME_CREDIT_CAMPAIGN, BillingEntry, BillingGrant, BillingSpend
from backend.db.models import AnalysisProject, Dataset, Job, Scenario, TrashReceipt, User
from backend.db.workspace_session import WorkspaceSession
from tests.helpers import clear_cookies, create_user, csrf_header, login
from tests.test_break_optimize_api import _workspace as _separate_workspace
from tests.test_od_ux_13_full_day_decision import _signed_in as _shared_workspace
from tests.test_production_hardening import production_environment

OWNER = "owner@example.com"
CUSTOMER = "first@example.com"
OTHER = "second@example.com"
PASSWORD = "test-only-password"


@pytest.fixture
def enabled_api(db_engine, monkeypatch):
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_LOCAL_BILLING_ENABLED", "1")
    return create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())


@pytest.fixture
def billing_accounts(enabled_api, db_engine):
    create_user(db_engine, OWNER, PASSWORD, role="admin")
    customer = create_user(db_engine, CUSTOMER, PASSWORD)
    other = create_user(db_engine, OTHER, PASSWORD)
    client = TestClient(enabled_api)
    assert login(client, OWNER, PASSWORD) == 200
    return client, customer.id, other.id


def _top_up(account_id, reference="mock-payment-001", **overrides):
    return {
        "kind": "top_up", "account_id": account_id, "pack_id": "starter",
        "payment_reference": reference, "amount_centavos": 4900,
        "paid_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        **overrides,
    }


def _preview(client, action):
    response = client.post("/billing/admin/preview", json=action, headers=csrf_header(client))
    assert response.headers["cache-control"] == "private, no-store"
    assert response.status_code == 200, response.text
    return response.json()


def _commit_payload(action, preview, **overrides):
    return {"action": action, "request_id": str(uuid4()), "confirmation_token": preview["confirmation_token"], **overrides}


def _commit(client, payload):
    response = client.post("/billing/admin/commit", json=payload, headers=csrf_header(client))
    assert response.headers["cache-control"] == "private, no-store"
    return response


def _confirm(client, action):
    response = _commit(client, _commit_payload(action, _preview(client, action)))
    assert response.status_code == 200, response.text
    return response.json()


def _code(response, status):
    assert response.status_code == status, response.text
    return response.json()["detail"]["code"]


def test_billing_is_off_by_default_and_forbidden_in_production(client, monkeypatch):
    assert client.get("/billing/catalog").status_code == 404
    assert client.get("/billing/me").status_code == 404
    monkeypatch.setenv("NOVAQ_ENV", "production")
    monkeypatch.setenv("NOVAQ_LOCAL_BILLING_ENABLED", "1")
    with pytest.raises(ValueError, match="allowed only in development or test"):
        Settings()


def test_billing_modes_are_mutually_exclusive(monkeypatch):
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_LOCAL_BILLING_ENABLED", "1")
    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "1")
    with pytest.raises(ValueError, match="mutually exclusive"):
        Settings()


def test_owner_grants_mode_is_production_capable_and_keeps_analyses_free(db_engine, monkeypatch):
    production_environment(monkeypatch)
    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "1")
    settings = Settings()
    assert "Idempotency-Key" not in settings.cors_headers
    app = create_app(engine=db_engine, settings=settings, email_sender=FakeEmailSender())

    def client_for(email=None):
        # This route test uses an injected test database and skips the production lifespan.
        client = TestClient(app, base_url="https://novaq.example")
        if email is not None:
            assert login(client, email, PASSWORD) == 200
        return client

    endpoint = "/billing/admin/manual-grants"
    owner_account = create_user(db_engine, OWNER, PASSWORD, role="admin")
    customer = create_user(db_engine, CUSTOMER, PASSWORD)
    other = create_user(db_engine, OTHER, PASSWORD)
    blocked = create_user(db_engine, "blocked@example.com", None, active=False)
    unverified = create_user(db_engine, "unverified@example.com", None, verified=False)
    owner = client_for(OWNER)
    analyst = client_for(CUSTOMER)
    other_analyst = client_for(OTHER)
    guest = client_for()

    assert guest.get("/billing/catalog").status_code == 404
    assert guest.get("/billing/me").status_code == 401
    for path in ("/billing/admin/preview", "/billing/admin/commit"):
        assert owner.post(path, json={}, headers=csrf_header(owner)).status_code == 404
    free = other_analyst.post("/optimize/batch", json={
        "segments": [{"time": "08:00-09:00", "lambda": 1, "mu": 10, "c": 1}],
    })
    assert free.status_code == 200, free.text

    now = datetime.now(timezone.utc)
    with WorkspaceSession(db_engine) as db:
        billing._record(db, BillingEntry(
            kind="gift", account_id=customer.id, actor_id=owner_account.id, tokens=88,
            campaign="manualgrant:simulated-campaign", created_at=now, expires_at=now + timedelta(days=30),
        ))
        db.commit()
    payload = {"account_id": customer.id, "tokens": 73, "expiry_days": 17, "request_id": str(uuid4())}
    assert guest.post(endpoint, json=payload).status_code == 401
    assert owner.post(endpoint, json=payload).status_code == 403
    assert analyst.post(endpoint, json=payload, headers=csrf_header(analyst)).status_code == 403
    assert analyst.get(f"/billing/admin/accounts/{other.id}").status_code == 403
    for user in (blocked, unverified):
        ineligible = owner.post(endpoint, json={**payload, "account_id": user.id}, headers=csrf_header(owner))
        assert _code(ineligible, 409) == "recipient_ineligible"
    invalid = owner.post(endpoint, json={**payload, "tokens": 0}, headers=csrf_header(owner))
    assert invalid.status_code == 422

    second_tab = client_for(OWNER)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, endpoint, json=payload, headers=csrf_header(client))
                   for client in (owner, second_tab)]
        first, second = (future.result() for future in futures)
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json() == second.json()
    assert first.headers["cache-control"] == "private, no-store"
    grant = first.json()["entry"]
    assert grant["kind"] == "manual_grant"
    assert grant["actor_id"] == owner_account.id
    assert datetime.fromisoformat(grant["expires_at"]) - datetime.fromisoformat(grant["created_at"]) == timedelta(days=17)
    changed = owner.post(endpoint, json={**payload, "tokens": 74}, headers=csrf_header(owner))
    assert _code(changed, 409) == "request_id_reused"
    admin = owner.get(f"/billing/admin/accounts/{customer.id}").json()
    assert admin == {
        "balance": 73, "account": {"id": customer.id, "email": CUSTOMER}, "history": [grant],
        "welcome_credit_issued": False, "welcome_credit_eligible": True,
    }

    own = analyst.get("/billing/me")
    assert own.headers["cache-control"] == "private, no-store"
    assert own.json() == {"balance": 73, "history": [{
        "id": grant["id"], "kind": "credit", "tokens": 73, "status": "active",
        "created_at": grant["created_at"], "expires_at": grant["expires_at"],
    }]}
    assert other_analyst.get("/billing/me").json() == {"balance": 0, "history": []}
    with WorkspaceSession(db_engine) as db:
        db.get(BillingEntry, grant["id"]).expires_at = now - timedelta(seconds=1)
        db.commit()
    expired = analyst.get("/billing/me").json()
    assert expired["balance"] == 0
    assert expired["history"][0]["status"] == "expired"


def test_owner_grants_welcome_credit_is_once_verified_and_does_not_expire(db_engine, monkeypatch):
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "1")
    app = create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())

    def client_for(email):
        client = TestClient(app)
        assert login(client, email, PASSWORD) == 200
        return client

    def endpoint(account_id):
        return f"/billing/admin/accounts/{account_id}/welcome-credit"

    owner_account = create_user(db_engine, OWNER, PASSWORD, role="admin")
    analyst_account = create_user(db_engine, CUSTOMER, PASSWORD)
    other = create_user(db_engine, OTHER, PASSWORD)
    blocked = create_user(db_engine, "blocked@example.com", None, active=False)
    unverified = create_user(db_engine, "unverified@example.com", None, verified=False)
    owner, analyst, other_client = (client_for(email) for email in (OWNER, CUSTOMER, OTHER))
    path = endpoint(analyst_account.id)
    assert analyst.get("/billing/me").json() == {"balance": 0, "history": []}
    assert TestClient(app).post(path).status_code == 401
    assert owner.post(path).status_code == 403
    assert analyst.post(path, headers=csrf_header(analyst)).status_code == 403
    for account in (owner_account, blocked, unverified):
        response = owner.post(endpoint(account.id), headers=csrf_header(owner))
        assert _code(response, 409) == "recipient_ineligible"
        snapshot = owner.get(f"/billing/admin/accounts/{account.id}").json()
        assert snapshot["welcome_credit_eligible"] is False

    second_tab = client_for(OWNER)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(owner.post, path, headers=csrf_header(owner))
        second_future = pool.submit(second_tab.post, path, headers=csrf_header(second_tab))
        first, second = first_future.result(), second_future.result()
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json() == second.json()
    assert first.headers["cache-control"] == "private, no-store"
    result = first.json()
    entry = result["entry"]
    assert result["balance"] == 20
    assert entry == {
        "id": entry["id"], "kind": "welcome_credit", "tokens": 20, "status": "active",
        "created_at": entry["created_at"], "expires_at": None, "actor_id": owner_account.id,
    }
    snapshot = owner.get(f"/billing/admin/accounts/{analyst_account.id}").json()
    assert snapshot["welcome_credit_eligible"] is True
    assert snapshot["welcome_credit_issued"] is True
    assert snapshot["history"] == [entry]
    assert other_client.get("/billing/me").json() == {"balance": 0, "history": []}

    now = datetime.now(timezone.utc)
    extra = owner.post("/billing/admin/manual-grants", headers=csrf_header(owner), json={
        "account_id": analyst_account.id, "tokens": 11, "expiry_days": 5, "request_id": str(uuid4()),
    })
    assert extra.status_code == 200, extra.text
    assert owner.post(path, headers=csrf_header(owner)).json() == {"entry": entry, "balance": 31}
    with WorkspaceSession(db_engine) as db:
        assert db.get(BillingGrant, entry["id"]).remaining == 20
        db.get(BillingEntry, extra.json()["entry"]["id"]).expires_at = now - timedelta(seconds=1)
        db.commit()
    history = analyst.get("/billing/me").json()
    assert history["balance"] == 20
    assert history["history"][0]["status"] == "expired"
    assert history["history"][1] == {key: value for key, value in entry.items() if key != "actor_id"}

    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "0")
    monkeypatch.setenv("NOVAQ_LOCAL_BILLING_ENABLED", "1")
    demo = create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())
    demo_analyst = TestClient(demo)
    assert login(demo_analyst, CUSTOMER, PASSWORD) == 200
    assert demo_analyst.post(endpoint(other.id), headers=csrf_header(demo_analyst)).status_code == 404
    demo_snapshot = demo_analyst.get("/billing/me").json()
    assert demo_snapshot["balance"] == 0
    assert {record["kind"] for record in demo_snapshot["history"]} == {"credit"}


def test_shared_analysis_charges_twenty_and_retains_debit_identity_through_purge(
    enabled_api, billing_accounts, db_engine,
):
    owner, _, _ = billing_accounts
    analyst = TestClient(enabled_api)
    ids = _shared_workspace(db_engine, analyst)
    account_id = analyst.get("/auth/me").json()["user"]["id"]
    base = f"/analyses/{ids['analysis_id']}"
    gift = {"kind": "gift", "account_id": account_id, "campaign": "pilot", "tokens": 20, "expiry_days": 30}
    _confirm(owner, gift)

    def submit(path, payload=None, *, key=None):
        return analyst.post(path, json=payload or {}, headers={
            **csrf_header(analyst), "Idempotency-Key": key or str(uuid4()),
        })

    early = submit(base + "/workflow/decision")
    assert early.status_code == 200, early.text
    assert early.json()["decision"]["missing_evidence"]
    assert analyst.get("/billing/me").json()["balance"] == 20

    current_key = str(uuid4())
    current_payload = {"plan": "current", "seed": 5, "replications": 5}
    steps = [
        ("/optimize/batch", {"segments": [{"time": "08:00-09:00", "lambda": 1, "mu": 10, "c": 1}]}, None),
        (base + "/continuous/runs", current_payload, current_key),
        (base + "/continuous/runs", {"plan": "suggested", "seed": 5, "replications": 5}, None),
        (base + "/workflow/simulation/mc", {
            "num_trials": 2000, "failure_threshold": 1, "failure_rate_cap": 0.05, "seed": 3,
        }, None),
    ]
    for path, payload, step_key in steps:
        result = submit(path, payload, key=step_key)
        assert result.status_code in {200, 201}, result.text
    assert analyst.get("/billing/me").json()["balance"] == 8

    key = str(uuid4())
    decision = submit(base + "/workflow/decision", key=key)
    assert decision.status_code == 200, decision.text
    assert decision.json()["persisted"] is True
    replay = submit(base + "/workflow/decision", key=key)
    assert _code(replay, 409) == "credit_already_settled"
    assert "decision" not in replay.json()
    assert _code(submit(base + "/workflow/decision"), 402) == "insufficient_credits"
    snapshot = analyst.get("/billing/me").json()
    assert snapshot["balance"] == 0
    assert [(row["action"], row["tokens"]) for row in reversed(snapshot["history"]) if row["kind"] == "usage"] == [
        ("generate_plans", -4), ("run_current", -4), ("run_suggested", -4), ("run_checks", -8),
    ]
    assert analyst.get(base + "/reports/full.pdf").status_code == 200
    assert TestClient(enabled_api).post("/public/calculator/mm1", json={"lambda": 1, "mu": 2}).status_code == 200
    chosen = submit(base + "/workflow/selection", {"scenario_id": ids["scenario_id"]})
    assert chosen.status_code == 200, chosen.text
    assert _code(submit(base + "/workflow/decision", key=key), 409) == "credit_idempotency_conflict"
    archived = submit(base + "/archive")
    assert archived.status_code == 200, archived.text
    analysis = archived.json()["analysis"]
    assert _code(submit(base + "/continuous/runs", current_payload, key=current_key), 409) == "credit_idempotency_conflict"
    trashed = analyst.request("DELETE", base, headers=csrf_header(analyst), json={
        "generation": analysis["generation"], "trash_version": analysis["trash_version"],
    })
    assert trashed.status_code == 204, trashed.text
    assert submit(base + "/workflow/decision", key=key).status_code == 404
    with WorkspaceSession(db_engine) as db:
        receipt = db.get(TrashReceipt, trashed.headers["X-NovaQ-Trash-Receipt"])
        receipt.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        assert purge_expired_trash(db) == (1, 0)
        assert db.get(AnalysisProject, analysis["id"], execution_options={"novaq_include_trash": True}) is None
        settlement = db.get(BillingSpend, (account_id, key))
        assert settlement is not None
        assert settlement.allocation[0]["tokens"] == 8
        assert set(BillingSpend.__table__.columns.keys()) == {
            "account_id", "request_id", "entry_id", "fingerprint", "allocation",
        }
    assert submit(base + "/workflow/decision", key=key).status_code == 404
    assert analyst.get("/billing/me").json() == snapshot


@pytest.mark.parametrize("optimizer", ("batch", "separate", "supervisor"))
def test_stateless_optimizer_recomputes_exact_retry_without_charging_again(
    optimizer, enabled_api, billing_accounts, db_engine,
):
    owner, _, _ = billing_accounts
    analyst = TestClient(enabled_api)
    analysis_id, setup = _separate_workspace(db_engine)
    assert login(analyst, "brk@example.com", "pw") == 200
    account_id = analyst.get("/auth/me").json()["user"]["id"]
    _confirm(owner, {"kind": "gift", "account_id": account_id, "campaign": "optimizer", "tokens": 4, "expiry_days": 30})
    with WorkspaceSession(db_engine) as db:
        dataset_id = db.scalar(select(Dataset.id).where(Dataset.analysis_id == analysis_id))
    if optimizer == "batch":
        path = "/optimize/batch"
        payload = {"segments": [{"time": "08:00-09:00", "lambda": 1, "mu": 10, "c": 1}]}
    else:
        path = f"/analyses/{analysis_id}/workflow/optimize/separate"
        payload = {"dataset_id": dataset_id, "des": {"replications": 2, "base_seed": 42}}
        if optimizer == "supervisor":
            path += "/supervisor/preview"
    key = str(uuid4())
    headers = {**csrf_header(analyst), "Idempotency-Key": key}
    first = analyst.post(path, headers=headers, json=payload)
    assert first.status_code == 200, first.text
    second = analyst.post(path, headers=headers, json=payload)
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    changed_body = analyst.post(path, headers=headers, json={**payload, "target_utilization": .75})
    assert _code(changed_body, 409) == "credit_idempotency_conflict"
    with WorkspaceSession(db_engine) as db:
        assert db.get(AnalysisProject, analysis_id).queue_setup_json == setup
        assert db.scalars(select(Job).where(Job.user_id == account_id)).all() == []
        assert db.scalars(select(Scenario).where(Scenario.user_id == account_id)).all() == []
        assert db.scalars(select(BillingSpend).where(BillingSpend.account_id == account_id)).one().request_id == key
        if optimizer != "batch":
            dataset = db.get(Dataset, dataset_id)
            dataset.normalized_json = dataset.normalized_json[:-1]
            db.commit()
    if optimizer != "batch":
        assert _code(analyst.post(path, headers=headers, json=payload), 409) == "credit_idempotency_conflict"
    snapshot = analyst.get("/billing/me").json()
    assert snapshot["balance"] == 0
    assert [entry["tokens"] for entry in snapshot["history"] if entry["kind"] == "usage"] == [-4]


def test_owner_csrf_recipient_guard_and_account_history(enabled_api, billing_accounts, db_engine):
    owner, customer, other = billing_accounts
    assert TestClient(enabled_api).get("/billing/catalog").json() == {
        "packs": [
            {"id": "starter", "name": "Starter", "price_centavos": 4900, "tokens": 50, "expiry_days": 30},
            {"id": "standard", "name": "Standard", "price_centavos": 9900, "tokens": 120, "expiry_days": 30},
            {"id": "plus", "name": "Plus", "price_centavos": 19900, "tokens": 260, "expiry_days": 30},
        ],
        "action_prices": {"generate_plans": 4, "run_current": 4, "run_suggested": 4, "run_checks": 8},
    }
    action = _top_up(customer)
    assert TestClient(enabled_api).post("/billing/admin/preview", json=action).status_code == 401
    missing_csrf = owner.post("/billing/admin/preview", json=action)
    assert missing_csrf.status_code == 403
    assert missing_csrf.headers["cache-control"] == "private, no-store"
    prepared = _preview(owner, action)
    assert owner.post("/billing/admin/commit", json=_commit_payload(action, prepared)).status_code == 403
    wrong = owner.post("/billing/admin/preview", json={**action, "amount_centavos": 4901}, headers=csrf_header(owner))
    assert _code(wrong, 422) == "pack_price_mismatch"
    result = _commit(owner, _commit_payload(action, prepared)).json()
    assert result["balance"] == 50
    blocked = create_user(db_engine, "blocked@example.com", None, active=False)
    unverified = create_user(db_engine, "unverified@example.com", None, verified=False)
    for user in (blocked, unverified):
        response = owner.post(
            "/billing/admin/preview", headers=csrf_header(owner), json=_top_up(user.id, "other-ref"),
        )
        assert _code(response, 409) == "recipient_ineligible"

    scoped = TestClient(enabled_api)
    assert login(scoped, CUSTOMER, PASSWORD) == 200
    own_history = scoped.get("/billing/me")
    assert own_history.headers["cache-control"] == "private, no-store"
    history = own_history.json()
    assert history["balance"] == 50
    assert [row["kind"] for row in history["history"]] == ["top_up"]
    assert not {"payment_reference", "amount_centavos", "reason", "actor_id"} & history["history"][0].keys()
    assert scoped.get(f"/billing/admin/accounts/{other}").status_code == 403
    assert scoped.post("/billing/admin/preview", json=action, headers=csrf_header(scoped)).status_code == 403
    assert _commit(scoped, _commit_payload(action, prepared)).status_code == 403
    clear_cookies(scoped)
    assert login(scoped, OTHER, PASSWORD) == 200
    assert scoped.get("/billing/me").json() == {"balance": 0, "history": []}


def test_payment_retry_unique_reference_and_repeat_confirmation(billing_accounts):
    client, customer, other = billing_accounts
    first = _top_up(customer, "ref-original")
    stale = _top_up(customer, "ref-distinct")
    prepared_before_first = _preview(client, stale)
    payload = _commit_payload(first, _preview(client, first))
    outcome = _commit(client, payload)
    assert outcome.status_code == 200, outcome.text
    assert _commit(client, payload).json() == outcome.json()
    altered = {**payload, "action": {**first, "payment_reference": "other-payment"}}
    assert _code(_commit(client, altered), 409) == "request_id_reused"
    duplicate = client.post(
        "/billing/admin/preview", headers=csrf_header(client), json=_top_up(other, " REF-original "),
    )
    assert _code(duplicate, 409) == "payment_reference_used"
    assert duplicate.json()["detail"]["account"]["id"] == customer
    assert _code(_commit(client, _commit_payload(
        stale, prepared_before_first, acknowledge_repeat=True,
    )), 409) == "confirmation_stale"
    warning = _preview(client, stale)
    assert warning["warning"]["code"] == "similar_top_up"
    assert warning["warning"]["entries"][0]["payment_reference"] == "REF-ORIGINAL"
    assert _code(_commit(client, _commit_payload(stale, warning)), 409) == "similar_top_up_requires_acknowledgment"
    acknowledged = _commit(client, _commit_payload(stale, warning, acknowledge_repeat=True))
    assert acknowledged.status_code == 200, acknowledged.text
    assert acknowledged.json()["balance"] == 100


def test_gift_claim_is_once_per_account_and_campaign(billing_accounts, monkeypatch):
    client, customer, other = billing_accounts
    gift = {"kind": "gift", "campaign": "Launch   Week", "tokens": 40, "expiry_days": 2, "account_id": customer}
    issued = _confirm(client, gift)
    assert issued["balance"] == 40 and issued["entry"]["amount_centavos"] is None
    owner_view = client.get(f"/billing/admin/accounts/{customer}").json()
    assert owner_view["gift_defaults"] == {"tokens": 40, "expiry_days": 30}
    assert owner_view["history"][0]["campaign"] == "launch week"
    recipient = TestClient(client.app)
    assert login(recipient, CUSTOMER, PASSWORD) == 200
    recipient_view = recipient.get("/billing/me").json()
    assert recipient_view["balance"] == 40 and "gift_defaults" not in recipient_view
    credit = recipient_view["history"][0]
    assert credit["kind"] == "credit" and credit["tokens"] == 40
    assert "campaign" not in credit and credit["expires_at"] == issued["entry"]["expires_at"]
    duplicate = client.post(
        "/billing/admin/preview", headers=csrf_header(client), json={**gift, "campaign": "launch week"},
    )
    assert _code(duplicate, 409) == "gift_already_claimed"
    assert _confirm(client, {**gift, "account_id": other})["balance"] == 40

    later = datetime.now(timezone.utc) + timedelta(days=3)

    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return later.astimezone(tz)

    monkeypatch.setattr(billing, "datetime", Future)
    account = client.get(f"/billing/admin/accounts/{customer}").json()
    assert account["balance"] == 0
    assert account["history"][0]["status"] == "expired"


def test_reversal_preserves_spent_credit_and_original_payment(billing_accounts, session_factory):
    client, customer, other = billing_accounts
    top_up = _top_up(customer)
    original = _confirm(client, top_up)["entry"]
    with session_factory() as db:
        db.get(BillingGrant, original["id"]).remaining = 38
        db.commit()
    move = {"kind": "reassign", "entry_id": original["id"], "account_id": other, "reason": "Wrong account"}
    rejected = client.post("/billing/admin/preview", headers=csrf_header(client), json=move)
    assert _code(rejected, 409) == "grant_not_reassignable"
    assert rejected.json()["detail"]["grant"]["spent"] == 12
    reversal = {"kind": "reverse", "entry_id": original["id"], "reason": "Requested correction"}
    prepared = _preview(client, reversal)
    assert prepared["grant"] == {"issued": 50, "unused": 38, "spent": 12}
    response = _commit(client, _commit_payload(reversal, prepared))
    assert response.status_code == 200, response.text
    assert response.json()["entry"]["tokens"] == -38
    assert response.json()["balance"] == 0
    history = client.get(f"/billing/admin/accounts/{customer}").json()["history"]
    assert [(row["kind"], row["status"]) for row in history] == [
        ("reversal", "recorded"), ("top_up", "reversed"),
    ]
    assert history[1]["amount_centavos"] == 4900
    assert _code(client.post(
        "/billing/admin/preview", headers=csrf_header(client), json=reversal,
    ), 409) == "grant_already_corrected"
    assert _code(client.post(
        "/billing/admin/preview", headers=csrf_header(client), json={**top_up, "account_id": other},
    ), 409) == "payment_reference_used"


def test_reassignment_cannot_partially_commit_and_preserves_expiry(billing_accounts, session_factory):
    client, customer, other = billing_accounts
    original = _confirm(client, _top_up(customer))["entry"]
    move = {"kind": "reassign", "entry_id": original["id"], "account_id": other, "reason": "Wrong account"}
    prepared = _preview(client, move)
    with session_factory() as db:
        db.get(User, other).active = False
        db.commit()
    assert _code(_commit(client, _commit_payload(move, prepared)), 409) == "recipient_ineligible"
    assert client.get(f"/billing/admin/accounts/{customer}").json()["balance"] == 50
    assert client.get(f"/billing/admin/accounts/{other}").json()["history"] == []
    with session_factory() as db:
        db.get(User, other).active = True
        db.commit()
    moved = _confirm(client, move)
    assert moved["balance"] == 50
    assert moved["entry"]["kind"] == "reassigned_in"
    assert moved["entry"]["expires_at"] == original["expires_at"]
    donor = client.get(f"/billing/admin/accounts/{customer}").json()
    assert donor["balance"] == 0 and donor["history"][1]["status"] == "reassigned"
    assert donor["history"][0]["related_entry_id"] == original["id"]
    recipient = client.get(f"/billing/admin/accounts/{other}")
    assert recipient.headers["cache-control"] == "private, no-store"
    warning = _preview(client, _top_up(other, "other-reference"))["warning"]
    assert warning["entries"][0]["id"] == moved["entry"]["id"]
    new_reversal = _confirm(client, {"kind": "reverse", "entry_id": moved["entry"]["id"], "reason": "Correct"})
    assert new_reversal["balance"] == 0
    assert new_reversal["entry"]["tokens"] == -50


def test_concurrent_retries_only_issue_one_grant(enabled_api, billing_accounts, session_factory):
    first, customer, other = billing_accounts
    second = TestClient(enabled_api)
    second.cookies.update(first.cookies)
    original = _top_up(customer, "concurrent-one")
    request = _commit_payload(original, _preview(first, original))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda client: _commit(client, request), (first, second)))
    assert [response.status_code for response in results] == [200, 200]
    assert results[0].json() == results[1].json()
    ref = "concurrent-crossover"
    options = [_top_up(customer, ref), _top_up(other, ref)]
    first_payload = _commit_payload(options[0], _preview(first, options[0]), acknowledge_repeat=True)
    second_payload = _commit_payload(options[1], _preview(second, options[1]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(_commit, first, first_payload)
        right = pool.submit(_commit, second, second_payload)
        results = [left.result(), right.result()]
    assert sorted(response.status_code for response in results) == [200, 409]
    assert _code(next(response for response in results if response.status_code == 409), 409) == "payment_reference_used"
    with session_factory() as db:
        assert len(db.scalars(select(BillingEntry)).all()) == 2
        assert len(db.scalars(select(BillingGrant)).all()) == 2


def _insert_pre_welcome_user(db, email, role):
    return db.execute(text(
        "INSERT INTO users (email, email_normalized, role, active) "
        "VALUES (:email, :email, :role, true) RETURNING id"
    ), {"email": email, "role": role}).scalar_one()


def test_migration_preserves_workspace_and_trash_from_released_head(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'migration-test.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0012_trash_purge")
    engine = create_engine(url)
    try:
        with WorkspaceSession(engine, expire_on_commit=False) as db:
            owner_id = _insert_pre_welcome_user(db, OWNER, "admin")
            analysis = AnalysisProject(user_id=owner_id, name="Existing analysis")
            db.add(analysis)
            db.flush()
            dataset = Dataset(
                user_id=owner_id, analysis_id=analysis.id, name="Existing data",
                source_filename="original.csv", source_format="csv",
            )
            db.add(dataset)
            db.flush()
            receipt = TrashReceipt(
                kind="dataset", owner_id=owner_id, target_id=dataset.id,
                target_generation=dataset.generation, expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            db.add(receipt)
            db.flush()
            dataset.trash_receipt = receipt.receipt
            analysis_id, dataset_id, receipt_id = analysis.id, dataset.id, receipt.receipt
            db.commit()

        command.upgrade(config, "head")
        with WorkspaceSession(engine) as db:
            assert db.get(User, owner_id).role == "admin"
            assert db.get(AnalysisProject, analysis_id).name == "Existing analysis"
            assert db.get(Dataset, dataset_id) is None
            assert db.get(Dataset, dataset_id, execution_options={"novaq_include_trash": True}).analysis_id == analysis_id
            assert db.get(TrashReceipt, receipt_id).owner_id == owner_id
            assert db.scalars(select(BillingEntry)).all() == []

        command.downgrade(config, "0012_trash_purge")
        command.upgrade(config, "head")
        with WorkspaceSession(engine) as db:
            now = datetime.now(timezone.utc)
            db.add(BillingEntry(
                kind="gift", tokens=40, account_id=owner_id, actor_id=owner_id,
                campaign="migration retention", created_at=now, expires_at=now + timedelta(days=30),
            ))
            db.commit()
        with pytest.raises(RuntimeError, match="containing ledger records"):
            command.downgrade(config, "0012_trash_purge")
        with WorkspaceSession(engine) as db:
            assert db.scalar(select(BillingEntry)).tokens == 40
    finally:
        engine.dispose()


def test_migration_removes_existing_replay_payload_and_preserves_debit(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'replay-privacy.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0013_local_billing")
    engine = create_engine(url)
    key = str(uuid4())
    try:
        with WorkspaceSession(engine) as db:
            owner_id = _insert_pre_welcome_user(db, OWNER, "admin")
            now = datetime.now(timezone.utc)
            debit = BillingEntry(
                kind="usage", action="run_checks", tokens=-8, account_id=owner_id, actor_id=owner_id,
                created_at=now, expires_at=now,
            )
            db.add(debit)
            db.flush()
            debit_id = debit.id
            db.execute(text(
                "INSERT INTO billing_spends "
                "(account_id, request_id, entry_id, fingerprint, allocation, status_code, response_zlib) "
                "VALUES (:owner, :key, :debit, :digest, '[]', 200, :body)"
            ), {"owner": owner_id, "key": key, "debit": debit_id, "digest": "0" * 64, "body": b"old payload"})
            db.commit()
        command.upgrade(config, "head")
        assert {column["name"] for column in inspect(engine).get_columns("billing_spends")} == {
            "account_id", "request_id", "entry_id", "fingerprint", "allocation",
        }
        with WorkspaceSession(engine) as db:
            assert db.get(BillingSpend, (owner_id, key)).entry_id == debit_id
            assert db.get(BillingEntry, debit_id).tokens == -8
        with pytest.raises(RuntimeError, match="with settled billing requests"):
            command.downgrade(config, "0013_local_billing")
    finally:
        engine.dispose()


def test_welcome_migration_preserves_expiring_grants_and_enforces_permanent_credit(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'welcome-credit.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0014_billing_spend_privacy")
    engine = create_engine(url)
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(days=14)
    try:
        with WorkspaceSession(engine) as db:
            owner_id = _insert_pre_welcome_user(db, OWNER, "admin")
            analyst_id = _insert_pre_welcome_user(db, CUSTOMER, "analyst")
            values = {"account_id": analyst_id, "actor_id": owner_id, "created_at": now}
            extra = billing._record(db, BillingEntry(
                kind="gift", tokens=11, campaign="ManualGrant:existing", expires_at=expiry, **values,
            ))
            extra_id = extra.id
            db.commit()

        command.upgrade(config, "head")
        with WorkspaceSession(engine) as db:
            existing = db.get(BillingEntry, extra_id)
            assert existing.expires_at.replace(tzinfo=timezone.utc) == expiry
            assert db.get(BillingGrant, extra_id).remaining == 11
            for invalid in (
                {"kind": "gift", "tokens": 20, "campaign": "manual", "expires_at": None},
                {"kind": "reversal", "tokens": 20, "campaign": None, "expires_at": None},
                {"kind": "gift", "tokens": 21, "campaign": WELCOME_CREDIT_CAMPAIGN, "expires_at": None},
                {"kind": "gift", "tokens": 20, "campaign": WELCOME_CREDIT_CAMPAIGN, "expires_at": expiry},
            ):
                db.add(BillingEntry(**invalid, **values))
                with pytest.raises(IntegrityError, match="ck_billing_welcome_credit"):
                    db.flush()
                db.rollback()
            welcome = {"kind": "gift", "tokens": 20, "campaign": WELCOME_CREDIT_CAMPAIGN, "expires_at": None}
            recorded = billing._record(db, BillingEntry(**welcome, **values))
            welcome_id = recorded.id
            db.commit()
            db.add(BillingEntry(**welcome, **values))
            with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
                db.flush()
            db.rollback()
        with pytest.raises(RuntimeError, match="after credits have been issued"):
            command.downgrade(config, "0014_billing_spend_privacy")
        with WorkspaceSession(engine) as db:
            assert db.get(BillingEntry, welcome_id).expires_at is None
            assert db.get(BillingGrant, welcome_id).remaining == 20
    finally:
        engine.dispose()
