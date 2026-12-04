"""Exercise automatic welcome grants through the actual auth and owner APIs."""

from __future__ import annotations

import base64
import hmac
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.api import welcome_credit
from backend.api.email_delivery import FakeEmailSender
from backend.api.main import create_app
from backend.api.settings import Settings
from backend.db.billing_models import WelcomeCreditDecision
from backend.db.models import User
from backend.db.workspace_session import WorkspaceSession
from tests.helpers import create_user, csrf_header, login
from tests.test_production_hardening import production_environment
from tests.test_proxy_assertion import OTHER_SECRET, assertion
from tests.test_saas_auth import TERMS_VERSION, _enable_google, _nonce, _token

PASSWORD = "welcome-test-password"
OWNER = "owner@example.com"
IP = "203.0.113.10"


@pytest.fixture
def auto_app(db_engine, monkeypatch):
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "1")
    monkeypatch.setenv("NOVAQ_AUTO_WELCOME_CREDIT_ENABLED", "1")
    monkeypatch.setenv("NOVAQ_WELCOME_IP_HMAC_SECRET", base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))
    monkeypatch.setenv("RATE_LIMIT_AUTH", "100")
    return create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())


def _client(app, ip=IP):
    return TestClient(app, client=(ip, 50000))


def _signup(client, email):
    response = client.post(
        "/auth/register", json={"email": email, "password": PASSWORD, "accepted_terms_version": TERMS_VERSION},
    )
    assert response.status_code == 200, response.text
    return _token(client.app.state.email_sender.messages[-1])


def _verify(client, token, **kwargs):
    return client.post("/auth/verify-email", json={"token": token}, **kwargs)


def _balance(client):
    return client.get("/billing/me").json()


def _google_login(client, verifier, email, subject, *, accepted=False):
    nonce = _nonce(client)
    verifier.claims = {"sub": subject, "email": email, "email_verified": True, "nonce": nonce}
    payload = {"credential": "synthetic-google-credential"}
    if accepted:
        payload["accepted_terms_version"] = TERMS_VERSION
    return client.post("/auth/google", json=payload)


def test_automatic_welcome_requires_owner_mode_and_signed_ingress_for_production(monkeypatch):
    monkeypatch.setenv("NOVAQ_AUTO_WELCOME_CREDIT_ENABLED", "1")
    with pytest.raises(ValueError, match="requires NOVAQ_OWNER_TOKEN_GRANTS_ENABLED"):
        Settings()
    monkeypatch.setenv("NOVAQ_OWNER_TOKEN_GRANTS_ENABLED", "1")
    monkeypatch.setenv("NOVAQ_ENV", "production")
    with pytest.raises(ValueError, match="requires signed Pages ingress"):
        Settings()
    monkeypatch.setenv("NOVAQ_ENV", "test")
    with pytest.raises(ValueError, match="NOVAQ_WELCOME_IP_HMAC_SECRET"):
        Settings()


def test_signed_ingress_uses_verified_ip_instead_of_socket_or_forwarding_headers(auto_app, db_engine, monkeypatch):
    production_environment(monkeypatch)
    monkeypatch.setenv("NOVAQ_PROXY_MODE", "pages_signed")
    monkeypatch.setenv("NOVAQ_PROXY_ASSERTION_SECRET", OTHER_SECRET)
    settings = Settings()
    app = create_app(engine=db_engine, settings=settings, email_sender=FakeEmailSender())
    client = TestClient(app, base_url="https://novaq.example", client=("192.0.2.10", 50000))
    path = "/auth/register"
    response = client.post(
        path, headers=assertion("POST", path, "192.0.2.13", secret=OTHER_SECRET),
        json={"email": "signed-welcome@example.com", "password": PASSWORD, "accepted_terms_version": TERMS_VERSION},
    )
    assert response.status_code == 200, response.text
    path = "/auth/verify-email"
    response = _verify(client, _token(app.state.email_sender.messages[-1]), headers={
        **assertion("POST", path, IP, secret=OTHER_SECRET),
        "X-Forwarded-For": "192.0.2.11",
        "CF-Connecting-IP": "192.0.2.12",
    })
    assert response.status_code == 200, response.text
    with WorkspaceSession(db_engine) as db:
        recorded = db.scalars(select(WelcomeCreditDecision)).one()
        expected = hmac.digest(settings.welcome_ip_hmac_key, ipaddress.ip_address(IP).packed, "sha256").hex()
        assert recorded.status == "auto_granted" and recorded.ip_key == expected


def test_concurrent_ip_cap_rolling_window_and_owner_override(auto_app, db_engine, monkeypatch):
    owner_user = create_user(db_engine, OWNER, PASSWORD, role="admin")
    owner = _client(auto_app)
    assert login(owner, OWNER, PASSWORD) == 200
    start = datetime.now(timezone.utc)
    monkeypatch.setattr(welcome_credit, "_now", lambda: start)
    clients = [_client(auto_app) for _ in range(3)] + [_client(auto_app, "::ffff:" + IP)]
    emails = [f"signup{index}@example.com" for index in range(4)]
    tokens = [_signup(client, email) for client, email in zip(clients, emails, strict=True)]
    with WorkspaceSession(db_engine) as db:
        registered = db.scalars(select(User).where(User.welcome_credit_unsettled.is_(True))).all()
        assert len(registered) == 4
        assert all(row.email_verified_at is None for row in registered)
        assert db.scalars(select(WelcomeCreditDecision)).first() is None
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda pair: _verify(pair[0], pair[1], headers={"X-Forwarded-For": "198.51.100.11"}),
            zip(clients, tokens, strict=True),
        ))
    assert all(result.status_code == 200 for result in results), [result.text for result in results]
    for client, email in zip(clients, emails, strict=True):
        assert login(client, email, PASSWORD) == 200
    snapshots = [_balance(client) for client in clients]
    assert sorted(snapshot["balance"] for snapshot in snapshots) == [0, 20, 20, 20]
    held_index = next(index for index, snapshot in enumerate(snapshots) if snapshot["welcome_credit_pending"])
    assert snapshots[held_index] == {"balance": 0, "history": [], "welcome_credit_pending": True}
    with WorkspaceSession(db_engine) as db:
        holds = db.scalars(select(WelcomeCreditDecision).where(WelcomeCreditDecision.status == "pending")).all()
        assert len(holds) == 1 and holds[0].ip_key is None
        held_id = holds[0].account_id
        issued = db.scalars(select(WelcomeCreditDecision).where(WelcomeCreditDecision.status == "auto_granted")).all()
        assert len(issued) == 3 and len({row.ip_key for row in issued}) == 1
        assert issued[0].ip_key is not None and len(issued[0].ip_key) == 64 and IP not in issued[0].ip_key
    pending = owner.get("/admin/users").json()["users"]
    assert {user["id"] for user in pending if user["welcome_credit_pending"]} == {held_id}
    path = f"/billing/admin/accounts/{held_id}"
    assert owner.get(path).json()["welcome_credit_pending"] is True
    assert owner.post(path + "/welcome-credit").status_code == 403
    google = _client(auto_app)
    google_result = _google_login(
        google, _enable_google(auto_app), "same-ip@gmail.com", "same-ip-google-subject", accepted=True,
    )
    assert google_result.status_code == 200, google_result.text
    assert _balance(google) == {"balance": 0, "history": [], "welcome_credit_pending": True}

    monkeypatch.setattr(welcome_credit, "_now", lambda: start + timedelta(hours=24))
    later = _client(auto_app)
    new_email = "after-window@example.com"
    assert _verify(later, _signup(later, new_email)).status_code == 200
    assert login(later, new_email, PASSWORD) == 200
    assert _balance(later)["balance"] == 20
    assert _balance(clients[held_index])["welcome_credit_pending"] is True
    with WorkspaceSession(db_engine) as db:
        assert len(db.scalars(select(WelcomeCreditDecision).where(
            WelcomeCreditDecision.status == "auto_granted", WelcomeCreditDecision.ip_key.is_(None),
        )).all()) == 3

    approved = owner.post(path + "/welcome-credit", headers=csrf_header(owner))
    assert approved.status_code == 200, approved.text
    assert approved.json()["entry"]["actor_id"] == owner_user.id
    assert owner.get(path).json()["welcome_credit_pending"] is False
    final = _balance(clients[held_index])
    assert final["balance"] == 20 and final["welcome_credit_pending"] is False


def test_google_and_email_existing_account_rules(auto_app, db_engine):
    verifier = _enable_google(auto_app)
    existing = create_user(db_engine, "old-verified@gmail.com", PASSWORD)
    old_login = _client(auto_app, "203.0.113.19")
    response = _google_login(old_login, verifier, existing.email, "old-google-subject")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["id"] == existing.id
    assert _balance(old_login)["balance"] == 0
    legacy = create_user(db_engine, "legacy-unverified@example.com", PASSWORD, verified=False)
    legacy_client = _client(auto_app, "203.0.113.20")
    assert _verify(legacy_client, _signup(legacy_client, legacy.email)).status_code == 200
    assert login(legacy_client, legacy.email, PASSWORD) == 200
    assert _balance(legacy_client) == {"balance": 0, "history": [], "welcome_credit_pending": False}

    new_google = _client(auto_app, "203.0.113.20")
    email = "new-google@gmail.com"
    first = _google_login(new_google, verifier, email, "new-google-subject", accepted=True)
    assert first.status_code == 200, first.text
    assert _balance(new_google)["balance"] == 20
    # A new browser login to the existing identity does not issue a second credit.
    again = _client(auto_app, "203.0.113.21")
    assert _google_login(again, verifier, email, "new-google-subject").status_code == 200
    assert _balance(again) == _balance(new_google)

    marked_email = "marked-email@gmail.com"
    signup = _client(auto_app, "203.0.113.22")
    _signup(signup, marked_email)
    linked = _client(auto_app, "203.0.113.23")
    result = _google_login(linked, verifier, marked_email, "marked-subject")
    assert result.status_code == 200, result.text
    assert _balance(linked)["balance"] == 20
    with WorkspaceSession(db_engine) as db:
        marked = db.scalar(select(User).where(User.email_normalized == marked_email))
        assert marked.id == result.json()["user"]["id"] and marked.email_verified_at is not None
        assert marked.accepted_terms_version == TERMS_VERSION and marked.terms_accepted_at is not None
        new = db.scalar(select(User).where(User.email_normalized == email))
        assert new.accepted_terms_version == TERMS_VERSION and new.terms_accepted_at is not None


def test_missing_ip_and_policy_failure_hold_credit_without_blocking_auth(auto_app, monkeypatch):
    invalid = _client(auto_app, "unknown-address")
    email = "missing-address@example.com"
    assert _verify(invalid, _signup(invalid, email), headers={"X-Forwarded-For": IP}).status_code == 200
    assert login(invalid, email, PASSWORD) == 200
    assert _balance(invalid) == {"balance": 0, "history": [], "welcome_credit_pending": True}

    def fail_issue(*args, **kwargs):
        raise OperationalError(None, None, RuntimeError("simulated issue failure"))

    monkeypatch.setattr(welcome_credit, "_record_welcome_credit", fail_issue)
    client = _client(auto_app)
    email = "savepoint-failure@example.com"
    assert _verify(client, _signup(client, email)).status_code == 200
    assert login(client, email, PASSWORD) == 200
    assert _balance(client) == {"balance": 0, "history": [], "welcome_credit_pending": True}


@pytest.mark.parametrize("method", ["email", "google"])
def test_failed_decision_insert_recovers_to_owner_review_on_login(auto_app, db_engine, method):
    initial = _client(auto_app)
    email = f"welcome-recover-{method}@gmail.com"

    def fail_decision_insert(mapper, connection, target):
        raise OperationalError(None, None, RuntimeError("simulated decision insert outage"))

    event.listen(WelcomeCreditDecision, "before_insert", fail_decision_insert)
    try:
        if method == "email":
            assert _verify(initial, _signup(initial, email)).status_code == 200
        else:
            verifier = _enable_google(auto_app)
            assert _google_login(initial, verifier, email, "recovery-google-subject", accepted=True).status_code == 200
    finally:
        event.remove(WelcomeCreditDecision, "before_insert", fail_decision_insert)

    with WorkspaceSession(db_engine) as db:
        user = db.scalars(select(User).where(User.email_normalized == email)).one()
        assert user.email_verified_at is not None and user.welcome_credit_unsettled
        account_id = user.id
        assert db.get(WelcomeCreditDecision, account_id) is None

    retry = _client(auto_app, "203.0.113.25")
    if method == "email":
        assert login(retry, email, PASSWORD) == 200
    else:
        assert _google_login(retry, verifier, email, "recovery-google-subject").status_code == 200
    assert _balance(retry) == {"balance": 0, "history": [], "welcome_credit_pending": True}
    with WorkspaceSession(db_engine) as db:
        user = db.get(User, account_id)
        decision = db.get(WelcomeCreditDecision, account_id)
        assert user is not None and not user.welcome_credit_unsettled
        assert decision is not None and decision.status == "pending" and decision.ip_key is None
