"""PayMongo Hosted Checkout test-mode boundary and local payment fixtures."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import requests

AMOUNT_MINOR = 4900
CURRENCY = "PHP"
CREDITS = 50
EXPIRY_DAYS = 30
PAID_EVENT = "checkout_session.payment.paid"
SIGNATURE_MAX_AGE = timedelta(minutes=5)
PROVIDER_ID = re.compile(r"[A-Za-z0-9_-]{4,128}")
ORDER_REFERENCE = re.compile(r"[0-9a-f]{32}")
PaymentStatus = Literal["pending", "paid", "failed", "expired", "cancelled"]


class ProviderUnavailable(Exception):
    """The provider did not confirm the requested state."""


class InvalidProviderData(Exception):
    """The provider response cannot authorize a transition."""


@dataclass(frozen=True)
class PaidPayment:
    id: str
    amount_minor: int
    currency: str
    paid_at: datetime


@dataclass(frozen=True)
class Checkout:
    id: str
    reference: str
    status: PaymentStatus
    url: str | None = None
    payment: PaidPayment | None = None


def utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _provider_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidProviderData("Expected a provider object")
    return value


def _resource(value: Any, kind: str, prefix: str) -> tuple[str, dict[str, Any]]:
    resource = _provider_dict(value)
    identifier = resource.get("id")
    if (resource.get("type") != kind or not isinstance(identifier, str)
            or not identifier.startswith(prefix) or not PROVIDER_ID.fullmatch(identifier)):
        raise InvalidProviderData("Unexpected provider resource")
    return identifier, _provider_dict(resource.get("attributes"))


def _test_mode(value: Any, *, required: bool) -> None:
    if value is not False and (required or value is not None):
        raise InvalidProviderData("Test-mode data is required")


def _payment_time(raw: Any) -> datetime:
    if type(raw) is not int:
        raise InvalidProviderData("Verified payment time is missing")
    try:
        return datetime.fromtimestamp(raw, timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise InvalidProviderData("Verified payment time is invalid") from exc


def _checkout_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise InvalidProviderData("Checkout URL missing")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.netloc != "checkout.paymongo.com" or not parsed.path.strip("/"):
        raise InvalidProviderData("Unexpected checkout URL")
    return value


class PayMongoTest:
    """Official test-only PayMongo adapter. The caller never receives provider secrets."""

    def __init__(self, key: str, webhook_secret: str, app_url: str):
        if not re.fullmatch(r"sk_test_[A-Za-z0-9_-]+", key) or not webhook_secret:
            raise ValueError("PayMongo test credentials required")
        self._key = key
        self._webhook_secret = webhook_secret
        self._app_url = app_url

    def _request(
        self, method: str, path: str, *, key: str | None = None, payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            reply = requests.request(
                method, "https://api.paymongo.com" + path,
                auth=(self._key, ""), timeout=(3, 7), allow_redirects=False,
                headers={"Idempotency-Key": key} if key else {}, json=payload,
            )
            if not 200 <= reply.status_code < 300:
                raise ProviderUnavailable("PayMongo did not confirm the request")
            return _provider_dict(reply.json())
        except (requests.RequestException, ValueError):
            raise ProviderUnavailable("PayMongo did not confirm the request") from None

    def create(self, reference: str, order_id: str) -> Checkout:
        return_url = f"{self._app_url}/tokens?order={order_id}"
        data = self._request("POST", "/v2/checkout_sessions", key=order_id, payload={
            "data": {"attributes": {
                "line_items": [{"name": "NovaQ 50-token top-up (test)", "amount": AMOUNT_MINOR,
                                "currency": CURRENCY, "quantity": 1}],
                "payment_method_types": ["gcash"],
                "pass_on_fees": False,
                "success_url": return_url,
                "cancel_url": return_url,
                "reference_number": reference,
            }},
        })
        session = _provider_dict(data.get("data"))
        attributes = _provider_dict(session.get("attributes"))
        checkout = self._parse_session(
            {**session, "attributes": {"status": "active", "reference_number": reference, **attributes}},
            require_test_mode=True,
        )
        if checkout.reference != reference:
            raise InvalidProviderData("Checkout reference differs from the order")
        if checkout.status == "pending" and checkout.url is None:
            raise InvalidProviderData("Pending checkout has no URL")
        return checkout

    def retrieve(self, session_id: str) -> Checkout:
        if not PROVIDER_ID.fullmatch(session_id) or not session_id.startswith("cs_"):
            raise InvalidProviderData("Invalid Checkout Session ID")
        data = self._request("GET", f"/v1/checkout_sessions/{session_id}")
        checkout = self._parse_session(data.get("data"), require_test_mode=True)
        if checkout.id != session_id:
            raise InvalidProviderData("Checkout Session ID differs from the order")
        return checkout

    def webhook(
        self, data: bytes, signature: str,
        accepts_reference: Callable[[str], bool] | None = None,
    ) -> tuple[str, Checkout] | None:
        verify_test_signature(data, signature, self._webhook_secret, datetime.now(timezone.utc))
        try:
            body = _provider_dict(json.loads(data))
        except (ValueError, UnicodeError):
            raise InvalidProviderData("Malformed webhook") from None
        event_id: str | None = None
        if body.get("event_type") == "send.webhook":
            event = _provider_dict(body.get("data"))
            if event.get("type") == PAID_EVENT and event.get("resource") != "checkout_session":
                raise InvalidProviderData("Unexpected webhook resource")
        else:
            event_id, event = _resource(body.get("data"), "event", "evt_")
        _test_mode(event.get("livemode"), required=True)
        if event.get("type") != PAID_EVENT:
            return None
        if accepts_reference is not None:
            _, attrs = _resource(event.get("data"), "checkout_session", "cs_")
            reference = attrs.get("reference_number")
            # This merchant account can also host checkout sessions for other apps.
            if not isinstance(reference, str) or not ORDER_REFERENCE.fullmatch(reference):
                return None
            if not accepts_reference(reference):
                return None
        checkout = self._parse_session(event.get("data"), require_test_mode=False, paid_event=True)
        if checkout.payment is None:
            raise InvalidProviderData("Checkout Session has no paid payment")
        if event_id is None:
            # The documented Hosted Checkout delivery has no provider event ID.
            # Its underlying payment is the canonical deduplication identity.
            event_id = "checkout_" + hashlib.sha256(checkout.payment.id.encode()).hexdigest()
        return event_id, checkout

    def _parse_session(self, value: Any, *, require_test_mode: bool, paid_event: bool = False) -> Checkout:
        identifier, attrs = _resource(value, "checkout_session", "cs_")
        _test_mode(attrs.get("livemode"), required=require_test_mode)
        reference = attrs.get("reference_number")
        if not isinstance(reference, str) or ORDER_REFERENCE.fullmatch(reference) is None:
            raise InvalidProviderData("Invalid checkout reference")
        status = attrs.get("status", "active" if paid_event else None)
        if status not in {"active", "expired"}:
            raise InvalidProviderData("Unexpected checkout status")
        url = _checkout_url(attrs["checkout_url"]) if attrs.get("checkout_url") else None
        checkout = Checkout(identifier, reference, "pending" if status == "active" else "expired", url)
        payments = attrs.get("payments", [])
        if not isinstance(payments, list):
            raise InvalidProviderData("Unexpected payments list")
        paid = []
        for value in payments:
            record = _provider_dict(value)
            if paid_event and "type" not in record:
                record = {"type": "payment", **record}
            payment_id, payment_attrs = _resource(record, "payment", "pay_")
            _test_mode(payment_attrs.get("livemode"), required=False)
            if payment_attrs.get("status") == "paid":
                paid.append((payment_id, payment_attrs))
        if not paid:
            return checkout
        if len(paid) != 1:
            raise InvalidProviderData("Unexpected number of paid payments")
        payment_id, attributes = paid[0]
        # PayMongo's documented abbreviated Checkout webhook omits paid_at.
        # In that case retrieve the authenticated payment to get the actual time.
        if attributes.get("paid_at") is None:
            body = self._request("GET", f"/v1/payments/{payment_id}")
            retrieved_id, full = _resource(body.get("data"), "payment", "pay_")
            _test_mode(full.get("livemode"), required=True)
            if retrieved_id != payment_id or any(
                full.get(field) != attributes.get(field) for field in ("amount", "currency", "status")
            ):
                raise InvalidProviderData("Payment differs from the Checkout Session")
            attributes = full
        amount, currency = attributes.get("amount"), attributes.get("currency")
        if type(amount) is not int or not isinstance(currency, str):
            raise InvalidProviderData("Missing verified amount or currency")
        if _provider_dict(attributes.get("source")).get("type") != "gcash":
            raise InvalidProviderData("Payment is not GCash")
        return replace(checkout, status="paid", payment=PaidPayment(
            payment_id, amount, currency, _payment_time(attributes.get("paid_at")),
        ))


class InvalidSignature(Exception):
    """The test endpoint's signature could not be verified."""


def verify_test_signature(data: bytes, header: str, secret: str, now: datetime) -> None:
    parts = [item.strip().split("=", 1) for item in header.split(",")]
    if len(parts) != 3 or any(len(item) != 2 for item in parts):
        raise InvalidSignature
    fields = dict(parts)
    timestamp, signature = fields.get("t", ""), fields.get("te", "")
    if (set(fields) != {"t", "te", "li"} or fields["li"]
            or not re.fullmatch(r"[0-9]{1,12}", timestamp) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or abs(now.timestamp() - int(timestamp)) > SIGNATURE_MAX_AGE.total_seconds()):
        raise InvalidSignature
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + data, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise InvalidSignature


class SimulatedProvider:
    def create(self, reference: str, order_id: str) -> Checkout:
        return Checkout("sim_" + order_id, reference, "pending")

    def outcome(self, checkout_id: str, reference: str, verdict: PaymentStatus, now: datetime) -> Checkout:
        payment = PaidPayment("sim_pay_" + reference, AMOUNT_MINOR, CURRENCY, now) if verdict == "paid" else None
        return Checkout(checkout_id, reference, verdict, payment=payment)
