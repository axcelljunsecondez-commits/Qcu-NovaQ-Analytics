"""Database rows for test-mode payment orders and webhook deduplication."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.base import Base


class PaymentOrder(Base):
    __tablename__ = "payment_orders"
    __table_args__ = (
        UniqueConstraint("mode", "provider_session_id", name="uq_payment_order_session"),
        UniqueConstraint("mode", "provider_payment_id", name="uq_payment_order_payment"),
        CheckConstraint("mode IN ('simulator', 'paymongo_test')", name="ck_payment_order_mode"),
        CheckConstraint(
            "status IN ('pending','paid','failed','expired','cancelled')", name="ck_payment_order_status",
        ),
        CheckConstraint("amount_minor = 4900 AND currency = 'PHP' AND credits = 50", name="ck_payment_order_package"),
        CheckConstraint(
            "(status = 'paid') = (provider_payment_id IS NOT NULL AND paid_at IS NOT NULL AND grant_id IS NOT NULL)",
            name="ck_payment_order_settlement",
        ),
        Index("ix_payment_order_account_created", "user_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(16))
    reference: Mapped[str] = mapped_column(String(36), unique=True)
    status: Mapped[str] = mapped_column(String(12))
    amount_minor: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    credits: Mapped[int] = mapped_column(Integer)
    provider_session_id: Mapped[str | None] = mapped_column(String(128))
    provider_payment_id: Mapped[str | None] = mapped_column(String(128))
    checkout_url: Mapped[str | None] = mapped_column(String(2048))
    grant_id: Mapped[int | None] = mapped_column(ForeignKey("credit_grants.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaymentOrderKey(Base):
    __tablename__ = "payment_order_keys"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("payment_orders.id", ondelete="CASCADE"), index=True)


class PaymentEvent(Base):
    __tablename__ = "payment_events"

    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("payment_orders.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
