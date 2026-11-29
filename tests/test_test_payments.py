"""Test-only GCash checkout with local fixtures. No provider traffic."""

from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select

from backend.api.email_delivery import FakeEmailSender
from backend.api.main import create_app
from backend.api.settings import Settings
from backend.db import payment_orders
from backend.db.models import CreditGrant
from backend.db.payment_models import PaymentEvent, PaymentOrder
from tests.helpers import create_user, csrf_header, login

SECRET = "local-webhook-fixture"
FAKE_TEST_KEY = "sk_test_fixture"
CHECKOUT = "https://checkout.paymongo.com/test-checkout#fixture"
WEBHOOK = "/billing/webhooks/paymongo"
ORDER_ENDPOINT = "/billing/orders"


@pytest.fixture
def payment_app(db_engine, monkeypatch):
    def make(mode):
        monkeypatch.setenv("NOVAQ_ENV", "test")
        monkeypatch.setenv("NOVAQ_LOCAL_CREDITS", "1")
        monkeypatch.setenv("NOVAQ_GCASH_MODE", mode)
        monkeypatch.setenv("NOVAQ_PAYMONGO_TEST_KEY", FAKE_TEST_KEY)
        monkeypatch.setenv("NOVAQ_PAYMONGO_TEST_WEBHOOK_SECRET", SECRET)
        return create_app(engine=db_engine, settings=Settings(), email_sender=FakeEmailSender())

    return make


def _client(app, db_engine, email="owner@example.com"):
    client = TestClient(app, raise_server_exceptions=False)
    create_user(db_engine, email, "pw")
    assert login(client, email, "pw") == 200
    return client


def _response(response, code=200):
    assert response.status_code == code, response.text
    return response.json()


def _order(client, key=None, **kwargs):
    return client.post(ORDER_ENDPOINT, headers={
        **csrf_header(client), "Idempotency-Key": key or str(uuid4()),
    }, **kwargs)


def _simulate(client, order_id, outcome):
    return client.post(f"{ORDER_ENDPOINT}/{order_id}/simulate", headers=csrf_header(client), json={"outcome": outcome})


def _balance(client):
    return _response(client.get("/billing/credits"))["available_credits"]


def _created_session(session_id="cs_fixture", **attributes):
    return {"data": {
        "id": session_id, "type": "checkout_session",
        "attributes": {"checkout_url": CHECKOUT, "livemode": False, **attributes},
    }}


def _webhook(order, *, session="cs_fixture", payment="pay_fixture", event="evt_fixture",
             amount=4900, currency="PHP", paid_at=None, live=False, v2=False):
    if paid_at is None:
        paid_at = int(datetime.now(timezone.utc).timestamp())
    record = {"id": payment, "type": "payment", "attributes": {
        "status": "paid", "amount": amount, "currency": currency, "paid_at": paid_at, "source": {"type": "gcash"},
    }}
    session_resource = {
        "id": session, "type": "checkout_session", "attributes": {
            "reference_number": order["reference"], "status": "active", "payments": [record],
        },
    }
    event_attributes = {"type": "checkout_session.payment.paid", "livemode": live, "data": session_resource}
    if not v2:
        return {"data": {"id": event, "type": "event", "attributes": event_attributes}}
    del record["type"]
    del session_resource["attributes"]["status"]
    return {"event_type": "send.webhook", "data": {"resource": "checkout_session", **event_attributes}}


def _sign(data, *, secret=SECRET, timestamp=None, test=True):
    stamp = str(timestamp if timestamp is not None else int(datetime.now(timezone.utc).timestamp()))
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + data, hashlib.sha256).hexdigest()
    return f"t={stamp},te={digest if test else ''},li={'' if test else digest}"


def _deliver(app, event, *, header=None):
    data = json.dumps(event, indent=2).encode()
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.post(WEBHOOK, headers={"Paymongo-Signature": header or _sign(data)}, content=data)


def _http_mock(monkeypatch, responses):
    calls = []

    def request(method, address, **kwargs):
        calls.append((method, address, kwargs))
        payload = next(responses)
        if isinstance(payload, Exception):
            raise payload
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr("backend.api.payment_provider.requests.request", request)
    return calls


def test_simulated_order_reuses_active_checkout_and_two_payments_add_100(payment_app, db_engine, session_factory):
    client = _client(payment_app("simulator"), db_engine)
    listing = client.get(ORDER_ENDPOINT)
    assert listing.headers["cache-control"] == "private, no-store"
    assert _response(listing) == {
        "orders": [], "next_cursor": None, "mode": "simulator",
        "package": {"amount_minor": 4900, "currency": "PHP", "credits": 50, "expiry_days": 30},
    }
    assert _balance(client) == 20
    first_key, retry_key = str(uuid4()), str(uuid4())
    first = _response(_order(client, first_key))
    assert _response(_order(client, first_key, json={})) == first
    assert _response(_order(client, retry_key)) == first
    assert first["checkout_url"] is None
    assert _response(_simulate(client, first["id"], "pending")) == first
    assert _balance(client) == 20
    paid = _response(_simulate(client, first["id"], "paid"))
    assert paid["status"] == "paid"
    assert datetime.fromisoformat(paid["expires_at"]) - datetime.fromisoformat(paid["paid_at"]) == timedelta(days=30)
    assert _response(_order(client, retry_key)) == paid
    assert _response(_simulate(client, first["id"], "cancelled")) == paid
    assert _response(_simulate(client, first["id"], "paid")) == paid
    assert _balance(client) == 70
    second = _response(_order(client))
    assert second["id"] != first["id"]
    assert _response(_simulate(client, second["id"], "paid"))["status"] == "paid"
    assert _balance(client) == 120
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CreditGrant).where(CreditGrant.kind == "top_up")) == 2
    history = _response(client.get("/billing/history"))["entries"]
    assert [entry["tokens_change"] for entry in history] == [50, 50, 20]
    assert [entry["order_id"] for entry in history[:2]] == [second["id"], first["id"]]


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "expired"])
def test_only_paid_outcome_grants_tokens(payment_app, db_engine, outcome):
    client = _client(payment_app("simulator"), db_engine)
    order = _response(_order(client))
    assert _response(_simulate(client, order["id"], outcome))["status"] == outcome
    assert _response(_simulate(client, order["id"], "paid"))["status"] == outcome
    assert _balance(client) == 20
    row = _response(client.get("/billing/history"))["entries"][0]
    assert row["status"] == outcome and row["tokens_change"] == 0


def test_owner_csrf_unverified_empty_and_history_pagination(payment_app, db_engine, session_factory):
    app = payment_app("simulator")
    assert TestClient(app).get("/billing/history").status_code == 401
    owner = _client(app, db_engine)
    initial_trial, = _response(owner.get("/billing/history"))["entries"]
    assert owner.post(ORDER_ENDPOINT, headers={"Idempotency-Key": str(uuid4())}).status_code == 403
    assert _order(owner, json={"amount_minor": 1}).status_code == 422
    assert owner.post("/billing/test-grants", headers=csrf_header(owner), json={"kind": "top_up"}).status_code == 404
    order = _response(_order(owner))
    assert _simulate(owner, order["id"], "paid").status_code == 200
    assert owner.post("/optimize/batch", headers={
        **csrf_header(owner), "Idempotency-Key": str(uuid4()),
    }, json={"segments": [{"time": "08:00-09:00", "lambda": 1, "mu": 5, "c": 1}]}).status_code == 200
    with session_factory() as db:
        grant = db.scalar(select(CreditGrant).where(CreditGrant.kind == "top_up"))
        grant.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    history = owner.get("/billing/history", params={"limit": 2})
    assert history.headers["cache-control"] == "private, no-store"
    first = _response(history)
    assert first["next_cursor"]
    second = _response(owner.get("/billing/history", params={"cursor": first["next_cursor"], "limit": 2}))
    all_entries = [*first["entries"], *second["entries"]]
    persisted_trial, = [row for row in all_entries if row["kind"] == "trial"]
    assert persisted_trial == initial_trial
    assert {row["kind"]: row["tokens_change"] for row in all_entries} == {
        "trial": 20, "top_up": 50, "spend": -4, "expiry": -46,
    }
    assert second["next_cursor"] is None
    assert owner.get("/billing/history?cursor=broken").status_code == 422

    other = _client(app, db_engine, "other@example.com")
    for suffix in ("", "/reconcile", "/simulate"):
        result = (other.get(f"{ORDER_ENDPOINT}/{order['id']}") if not suffix else
                  other.post(f"{ORDER_ENDPOINT}/{order['id']}{suffix}", headers=csrf_header(other),
                             json={"outcome": "paid"}))
        assert result.status_code == 404
    assert _response(other.get(ORDER_ENDPOINT))["orders"] == []
    assert {row["kind"] for row in _response(other.get("/billing/history"))["entries"]} == {"trial"}


@pytest.mark.parametrize("mode", ["live", "simulator", "paymongo_test"])
def test_payment_mode_rejects_unsafe_settings(monkeypatch, mode):
    monkeypatch.setenv("NOVAQ_ENV", "production")
    monkeypatch.setenv("NOVAQ_LOCAL_CREDITS", "0")
    monkeypatch.setenv("NOVAQ_GCASH_MODE", mode)
    with pytest.raises(ValueError, match="NOVAQ_GCASH_MODE|Test checkout requires"):
        Settings()
    monkeypatch.setenv("NOVAQ_ENV", "test")
    monkeypatch.setenv("NOVAQ_LOCAL_CREDITS", "1")
    monkeypatch.setenv("NOVAQ_GCASH_MODE", "paymongo_test")
    monkeypatch.setenv("NOVAQ_PAYMONGO_TEST_KEY", "sk_live_fixture")
    with pytest.raises(ValueError, match="secret test API key"):
        Settings()


def test_webhook_signatures_mode_matching_and_two_documented_envelopes(payment_app, db_engine, session_factory, monkeypatch):
    app = payment_app("paymongo_test")
    calls = _http_mock(monkeypatch, iter([_created_session()]))
    client = _client(app, db_engine)
    order = _response(_order(client))
    assert order["checkout_url"] == CHECKOUT
    assert _response(client.get(ORDER_ENDPOINT))["orders"][0]["checkout_url"] is None
    assert _simulate(client, order["id"], "paid").status_code == 404
    assert calls[0][0:2] == ("POST", "https://api.paymongo.com/v2/checkout_sessions")
    request = calls[0][2]
    assert request["auth"] == (FAKE_TEST_KEY, "") and request["allow_redirects"] is False
    assert request["headers"] == {"Idempotency-Key": order["id"]}
    assert request["json"]["data"]["attributes"]["payment_method_types"] == ["gcash"]
    assert request["json"]["data"]["attributes"]["pass_on_fees"] is False
    assert request["json"]["data"]["attributes"]["line_items"][0]["amount"] == 4900
    assert request["json"]["data"]["attributes"]["success_url"].endswith("/tokens?order=" + order["id"])
    valid = _webhook(order)
    actual_data = json.dumps(valid, indent=2).encode()
    assert _deliver(app, valid, header="t=12,te=bad,li=").status_code == 403
    assert _deliver(app, valid, header=_sign(json.dumps(valid).encode())).status_code == 403
    assert _deliver(app, valid, header=_sign(actual_data, test=False)).status_code == 403
    old = int((datetime.now(timezone.utc) - timedelta(minutes=6)).timestamp())
    assert _deliver(app, valid, header=_sign(actual_data, timestamp=old)).status_code == 403
    for bad in (_webhook(order, live=True), _webhook(order, amount=4899),
                _webhook(order, currency="USD"), _webhook(order, session="cs_other")):
        assert _deliver(app, bad).status_code == 409
    for unrelated in ("OTHER-APP", uuid4().hex):
        unrelated_event = _webhook({**order, "reference": unrelated}, v2=True)
        unfamiliar_session = unrelated_event["data"]["data"]["attributes"]
        del unfamiliar_session["payments"][0]["attributes"]["paid_at"]
        assert _deliver(app, unrelated_event).json() == {"received": True}
    assert len(calls) == 1, "Unrelated signed events should not look up provider payments"
    assert _balance(client) == 20

    accepted = _deliver(app, valid)
    assert accepted.status_code == 200
    assert accepted.json() == {"received": True}
    assert _deliver(app, valid).status_code == 200
    settled_time = valid["data"]["attributes"]["data"]["attributes"]["payments"][0]["attributes"]["paid_at"]
    assert _deliver(app, _webhook(order, paid_at=settled_time, v2=True)).status_code == 200
    assert _balance(client) == 70
    assert _response(client.get(f"{ORDER_ENDPOINT}/{order['id']}"))["checkout_url"] is None
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(PaymentEvent)) == 2
        assert db.scalar(select(func.count()).select_from(CreditGrant).where(CreditGrant.kind == "top_up")) == 1


def test_timeout_retry_reconcile_and_late_payment_time(payment_app, db_engine, session_factory, monkeypatch):
    app = payment_app("paymongo_test")
    client = _client(app, db_engine)
    now = datetime.now(timezone.utc)
    earlier = int((now - timedelta(days=1)).timestamp())
    key = str(uuid4())
    calls = _http_mock(monkeypatch, iter([requests.Timeout(), _created_session()]))
    failed = _response(_order(client, key), 503)
    order = _response(client.get(f"{ORDER_ENDPOINT}/{failed['detail']['order_id']}"))
    assert order["status"] == "pending" and order["checkout_url"] is None
    assert _balance(client) == 20
    resumed = _response(_order(client, key))
    assert resumed["id"] == order["id"]
    assert [call[2]["headers"] for call in calls] == [{"Idempotency-Key": order["id"]}] * 2

    with session_factory() as db:
        row = db.get(PaymentOrder, order["id"])
        row.created_at = now - timedelta(days=2)
        db.commit()
    event = _webhook(order, paid_at=earlier)
    session_payload = event["data"]["attributes"]["data"]
    session_payload["attributes"]["livemode"] = False
    del session_payload["attributes"]["payments"][0]["attributes"]["paid_at"]
    full_payment = _webhook(order, paid_at=earlier)["data"]["attributes"]["data"]["attributes"]["payments"][0]
    full_payment["attributes"]["livemode"] = False
    calls = _http_mock(monkeypatch, iter([{"data": session_payload}, {"data": full_payment}]))
    settled = _response(client.post(f"{ORDER_ENDPOINT}/{order['id']}/reconcile", headers=csrf_header(client)))
    assert settled["status"] == "paid"
    assert datetime.fromisoformat(settled["paid_at"]).timestamp() == earlier
    assert datetime.fromisoformat(settled["expires_at"]).timestamp() == earlier + 30 * 86400
    assert [call[0] for call in calls] == ["GET", "GET"]
    assert _balance(client) == 70


def test_atomic_rollback_and_concurrent_confirmation(payment_app, db_engine, session_factory, monkeypatch):
    app = payment_app("paymongo_test")
    _http_mock(monkeypatch, iter([_created_session()]))
    client = _client(app, db_engine)
    order = _response(_order(client))
    data = _webhook(order)
    actual = payment_orders._confirm_paid

    def interrupted(*args):
        actual(*args)
        raise RuntimeError("test interruption after adding grant")

    with monkeypatch.context() as temporary:
        temporary.setattr(payment_orders, "_confirm_paid", interrupted)
        assert _deliver(app, data).status_code == 500
    assert _balance(client) == 20
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(PaymentEvent)) == 0
    barrier = Barrier(2)

    def send():
        barrier.wait(timeout=10)
        return _deliver(app, data).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = [executor.submit(send), executor.submit(send)]
        assert sorted(result.result() for result in responses) in ([200, 200], [200, 409])
    assert _deliver(app, data).status_code == 200
    assert _balance(client) == 70
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(PaymentEvent)) == 1
        assert db.scalar(select(func.count()).select_from(CreditGrant).where(CreditGrant.kind == "top_up")) == 1


def test_payment_tables_add_and_downgrade_on_disposable_sqlite(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'payments.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0009")
    engine = create_engine(url)
    try:
        previous_tables = set(inspect(engine).get_table_names())
        command.upgrade(config, "head")
        assert set(inspect(engine).get_table_names()) - previous_tables == {
            "payment_orders", "payment_order_keys", "payment_events",
        }
        command.downgrade(config, "0009")
        assert set(inspect(engine).get_table_names()) == previous_tables
    finally:
        engine.dispose()
