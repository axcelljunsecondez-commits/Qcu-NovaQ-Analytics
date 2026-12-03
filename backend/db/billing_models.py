"""Tables for the local billing ledger and confirmed owner requests."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.base import Base

WELCOME_CREDIT_CAMPAIGN = "WelcomeCredit"
WELCOME_CREDIT_TOKENS = 20


class BillingEntry(Base):
    """An append-only event. Only the original top-up reserves its payment reference."""

    __tablename__ = "billing_entries"
    __table_args__ = (
        UniqueConstraint("provider", "provider_environment", "payment_reference", name="uq_billing_payment"),
        UniqueConstraint("account_id", "campaign", name="uq_billing_campaign_account"),
        UniqueConstraint("related_entry_id", name="uq_billing_entry_resolution"),
        CheckConstraint(
            "kind IN ('top_up', 'gift', 'reversal', 'reassigned_out', 'reassigned_in', 'usage')",
            name="ck_billing_entry_kind",
        ),
        CheckConstraint(
            "((kind = 'top_up' AND provider IS NOT NULL AND provider_environment IS NOT NULL "
            "AND payment_reference IS NOT NULL AND amount_centavos IS NOT NULL AND amount_centavos > 0 AND paid_at IS NOT NULL "
            "AND pack_id IS NOT NULL) OR (kind <> 'top_up' AND provider IS NULL AND provider_environment IS NULL "
            "AND payment_reference IS NULL AND amount_centavos IS NULL AND paid_at IS NULL))",
            name="ck_billing_payment_fields",
        ),
        CheckConstraint("(kind = 'gift') = (campaign IS NOT NULL)", name="ck_billing_campaign"),
        CheckConstraint("(kind = 'usage') = (action IS NOT NULL)", name="ck_billing_usage_action"),
        CheckConstraint(
            f"(campaign IS NOT NULL AND campaign = '{WELCOME_CREDIT_CAMPAIGN}' AND kind = 'gift' "
            f"AND tokens = {WELCOME_CREDIT_TOKENS} AND expires_at IS NULL) OR "
            f"((campaign IS NULL OR campaign <> '{WELCOME_CREDIT_CAMPAIGN}') AND expires_at IS NOT NULL)",
            name="ck_billing_welcome_credit",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))
    account_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    tokens: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pack_id: Mapped[str | None] = mapped_column(String(24))
    campaign: Mapped[str | None] = mapped_column(String(100))
    related_entry_id: Mapped[int | None] = mapped_column(ForeignKey("billing_entries.id"))
    provider: Mapped[str | None] = mapped_column(String(24))
    provider_environment: Mapped[str | None] = mapped_column(String(24))
    payment_reference: Mapped[str | None] = mapped_column(String(96))
    amount_centavos: Mapped[int | None] = mapped_column(Integer)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(500))
    action: Mapped[str | None] = mapped_column(String(24))


class BillingGrant(Base):
    """Spendable remainder of an issued entry. The event itself is never rewritten."""

    __tablename__ = "billing_grants"
    __table_args__ = (
        CheckConstraint("issued > 0 AND remaining BETWEEN 0 AND issued", name="ck_billing_grant_balance"),
    )

    entry_id: Mapped[int] = mapped_column(ForeignKey("billing_entries.id"), primary_key=True)
    issued: Mapped[int] = mapped_column(Integer)
    remaining: Mapped[int] = mapped_column(Integer)


class BillingRequest(Base):
    """Exact response replay for an already committed owner request."""

    __tablename__ = "billing_requests"

    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class BillingSpend(Base):
    """Idempotent settlement and exact grant allocations for a paid workflow action."""

    __tablename__ = "billing_spends"

    account_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("billing_entries.id"), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    allocation: Mapped[list[dict[str, int]]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class WelcomeCreditDecision(Base):
    """Signup eligibility, hold, and the IP-bound automatic issuance record."""

    __tablename__ = "welcome_credit_decisions"
    __table_args__ = (
        CheckConstraint(
            "(status = 'awaiting_verification' AND ip_key IS NULL AND decided_at IS NULL) OR "
            "(status IN ('pending', 'manual_granted') AND ip_key IS NULL AND decided_at IS NOT NULL) OR "
            "(status = 'auto_granted' AND decided_at IS NOT NULL)",
            name="ck_welcome_credit_decision",
        ),
        Index("ix_welcome_credit_ip_window", "ip_key", "decided_at"),
    )

    account_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(24))
    ip_key: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
