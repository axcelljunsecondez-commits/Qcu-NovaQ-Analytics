"""ORM models for the NovaQ backend (spec section 6.3)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db import generation_guards
from backend.db.base import Base
from backend.db.payment_models import PaymentEvent, PaymentOrder, PaymentOrderKey


def new_generation() -> str:
    """Return a fresh generation token: a random UUID written as 32 lowercase hex characters.

    The token is independent of the row's id, creation time and content, so a row that reuses a
    deleted row's id and timestamp still gets a different token (spec 2026-09-26, §3–§4).
    """
    return uuid.uuid4().hex


class User(Base):
    """Application user with a role of admin or analyst."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email_normalized: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(16), default="analyst")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Onboarding state
    onboarding_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    operation_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    preferred_terminology: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), default=dict
    )

    sessions: Mapped[list[SessionRecord]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    datasets: Mapped[list[Dataset]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    scenarios: Mapped[list[Scenario]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    jobs: Mapped[list[Job]] = relationship(back_populates="user", cascade="all, delete-orphan")
    analyses: Mapped[list[AnalysisProject]] = relationship(back_populates="user")
    auth_identities: Mapped[list[AuthIdentity]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    auth_challenges: Mapped[list[AuthChallenge]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class CreditGrant(Base):
    __tablename__ = "credit_grants"
    __table_args__ = (
        CheckConstraint("kind IN ('trial', 'top_up', 'monthly')", name="ck_credit_grant_kind"),
        CheckConstraint("amount > 0 AND remaining BETWEEN 0 AND amount", name="ck_credit_grant_balance"),
        CheckConstraint(
            "(kind = 'trial' AND expires_at IS NULL) OR (kind <> 'trial' AND expires_at IS NOT NULL)",
            name="ck_credit_grant_expiration",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer)
    remaining: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("ix_credit_grant_account_expiration", CreditGrant.user_id, CreditGrant.expires_at)
Index(
    "uq_credit_grant_trial", CreditGrant.user_id, unique=True,
    sqlite_where=(CreditGrant.kind == "trial"),
    postgresql_where=(CreditGrant.kind == "trial"),
)


class CreditAction(Base):
    __tablename__ = "credit_actions"
    __table_args__ = (CheckConstraint("charged >= 0", name="ck_credit_action_charged"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(24))
    charged: Mapped[int] = mapped_column(Integer)
    allocation: Mapped[list[dict[str, int]]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    status_code: Mapped[int] = mapped_column(Integer)
    response_zlib: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuthIdentity(Base):
    """External identity linked permanently by provider subject, never email."""

    __tablename__ = "auth_identities"
    __table_args__ = (
        UniqueConstraint("provider", "provider_subject", name="uq_auth_identity_subject"),
        UniqueConstraint("user_id", "provider", name="uq_auth_identity_user_provider"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    provider_subject: Mapped[str] = mapped_column(String(255))
    email_at_link: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="auth_identities")


class AuthChallenge(Base):
    """Single-use, hashed email/reset/Google-nonce challenge."""

    __tablename__ = "auth_challenges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    purpose: Mapped[str] = mapped_column(String(32))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User | None] = relationship(back_populates="auth_challenges")


class AnalysisProject(Base):
    """User-owned workspace that isolates analytical inputs and saved results."""

    __tablename__ = "analysis_projects"
    __table_args__ = (
        CheckConstraint(
            "shared_closing_policy IS NULL OR shared_closing_policy IN ('DRAIN', 'HARD_CUTOFF')",
            name="ck_analysis_projects_shared_closing_policy",
        ),
        CheckConstraint(
            "shared_arrival_allowance_minutes IN (0, 15, 30, 45, 60)",
            name="ck_analysis_projects_shared_arrival_allowance",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    service_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    location_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    queue_setup_json: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), default=dict
    )
    setup_status: Mapped[str] = mapped_column(String(32), default="incomplete")
    # B4a (migration 0007): the closing rule for the continuous shared-line run, outside the Setup
    # fingerprint. Null until the owner chooses; the engine has no default.
    shared_closing_policy: Mapped[str | None] = mapped_column(String(16), nullable=True)
    shared_arrival_allowance_minutes: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User] = relationship(back_populates="analyses")
    datasets: Mapped[list[Dataset]] = relationship(back_populates="analysis")
    scenarios: Mapped[list[Scenario]] = relationship(back_populates="analysis")


class SessionRecord(Base):
    """Opaque server-side session keyed by the SHA-256 hash of its token."""

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")


class Dataset(Base):
    """Uploaded-and-normalized workload dataset owned by a user."""

    __tablename__ = "datasets"
    __table_args__ = (
        UniqueConstraint("generation", name="uq_datasets_generation"),
        CheckConstraint("purpose IN ('planning', 'review')", name="ck_datasets_purpose"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    analysis_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_projects.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    source_filename: Mapped[str] = mapped_column(String(255))
    source_format: Mapped[str] = mapped_column(String(16))
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    normalized_json: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=list)
    validation_report_json: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), default=dict
    )
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set once at insert. Migration 0005 also installs a database default, and the database refuses
    # any change to the token and any reissue of it (generation_registry, below).
    generation: Mapped[str] = mapped_column(String(32), default=new_generation)
    # B10 (migration 0006): what the upload is for, fixed at upload. Only planning files can become
    # the analysis's current dataset; every dataset that existed before B10 is planning.
    purpose: Mapped[str] = mapped_column(String(16), nullable=False, default="planning", server_default="planning")

    user: Mapped[User] = relationship(back_populates="datasets")
    analysis: Mapped[AnalysisProject | None] = relationship(back_populates="datasets")
    scenarios: Mapped[list[Scenario]] = relationship(
        back_populates="dataset", cascade="all, delete-orphan"
    )


class Scenario(Base):
    """Saved scenario: settings, results, and an optional source dataset."""

    __tablename__ = "scenarios"
    __table_args__ = (UniqueConstraint("generation", name="uq_scenarios_generation"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    analysis_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_projects.id"), nullable=True, index=True
    )
    dataset_id: Mapped[int | None] = mapped_column(ForeignKey("datasets.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(255))
    settings_json: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=dict)
    results_json: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=dict)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set once at insert. Migration 0005 also installs a database default, and the database refuses
    # any change to the token and any reissue of it (generation_registry, below).
    generation: Mapped[str] = mapped_column(String(32), default=new_generation)
    # The dataset generation a save verified. No default of any kind: NULL means not established,
    # which is every scenario saved before this is stamped.
    dataset_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    user: Mapped[User] = relationship(back_populates="scenarios")
    analysis: Mapped[AnalysisProject | None] = relationship(back_populates="scenarios")
    dataset: Mapped[Dataset | None] = relationship(back_populates="scenarios")


class Job(Base):
    """Long-running job record (simulations, batch work)."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    params_json: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=dict)
    result_json: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="jobs")


# Tokens issued by datasets and scenarios, and the guards that make them immutable and never reissued.
# Migration 0005 installs them on migrated databases; this installs them when create_all builds a schema.
generation_registry = generation_guards.register(Base.metadata)
