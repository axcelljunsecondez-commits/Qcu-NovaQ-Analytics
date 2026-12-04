"""Real PostgreSQL migration-chain rehearsals; skipped without the CI test DB."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.db.models import AnalysisProject, Dataset, Job, Scenario, TrashReceipt, User
from backend.operations.cleanup_trash import cleanup_batch


@pytest.mark.parametrize(
    "starting_revision", [None, "0001", "0002", "0014_billing_spend_privacy", "0016_auto_welcome_credit"],
)
def test_real_postgres_upgrade_paths_preserve_ownership(starting_revision, monkeypatch):
    source = os.environ.get("NOVAQ_TEST_DATABASE_URL")
    if not source:
        pytest.skip("NOVAQ_TEST_DATABASE_URL is required for PostgreSQL migration rehearsal")
    source_url = make_url(source)
    if source_url.get_backend_name() != "postgresql" or not (source_url.database or "").endswith("_test"):
        pytest.fail("Migration rehearsal requires a dedicated PostgreSQL database ending in _test")

    database = f"novaq_migration_{uuid.uuid4().hex}_test"
    admin_url = source_url.set(database="postgres")
    target_url = source_url.set(database=database)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database}"'))
    try:
        monkeypatch.setenv("DATABASE_URL", target_url.render_as_string(hide_password=False))
        config = Config("alembic.ini")
        if starting_revision:
            command.upgrade(config, starting_revision)
            target = create_engine(target_url)
            with target.begin() as connection:
                if starting_revision in {"0014_billing_spend_privacy", "0016_auto_welcome_credit"}:
                    connection.execute(text(
                        "INSERT INTO users (id,email,password_hash,role,active,email_normalized,email_verified_at) "
                        "VALUES (101,'owner@example.com','hash','admin',true,'owner@example.com',now()), "
                        "(102,'analyst@example.com','hash','analyst',true,'analyst@example.com',now())"
                    ))
                    connection.execute(text(
                        "INSERT INTO billing_entries "
                        "(id,kind,account_id,actor_id,tokens,campaign,created_at,expires_at) "
                        "VALUES (201,'gift',102,101,11,'ManualGrant:existing',now(),now() + interval '14 days')"
                    ))
                    connection.execute(text("INSERT INTO billing_grants (entry_id,issued,remaining) VALUES (201,11,8)"))
                else:
                    connection.execute(text(
                        "INSERT INTO users (id,email,password_hash,role,active) "
                        "VALUES (101,'owner@example.com','hash','analyst',true)"
                    ))
                if starting_revision == "0001":
                    connection.execute(
                        text(
                            "INSERT INTO datasets "
                            "(id,user_id,name,source_filename,source_format,row_count,normalized_json,validation_report_json) "
                            "VALUES (201,101,'owned','owned.csv','csv',1,CAST('[]' AS jsonb),CAST('{}' AS jsonb))"
                        )
                    )
                    connection.execute(
                        text(
                            "INSERT INTO scenarios "
                            "(id,user_id,dataset_id,name,settings_json,results_json) "
                            "VALUES (301,101,201,'owned',CAST('{}' AS jsonb),CAST('{}' AS jsonb))"
                        )
                    )
            target.dispose()
        command.upgrade(config, "head")
        target = create_engine(target_url)
        with target.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0017_terms_acceptance"
            )
            assert connection.execute(text(
                "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.trash_receipts'::regclass"
            )).scalar_one() is True
            assert connection.execute(text(
                "SELECT count(*) FROM pg_class "
                "WHERE relname IN ('billing_entries', 'billing_grants', 'billing_requests', 'billing_spends')"
                " AND relnamespace = 'public'::regnamespace AND relrowsecurity"
            )).scalar_one() == 4
            assert connection.execute(text(
                "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.welcome_credit_decisions'::regclass"
            )).scalar_one() is True
            assert connection.execute(text("SELECT count(*) FROM welcome_credit_decisions")).scalar_one() == 0
            assert connection.execute(text(
                "SELECT count(*) FROM users WHERE welcome_credit_unsettled"
            )).scalar_one() == 0
            if starting_revision == "0001":
                row = connection.execute(
                    text(
                        "SELECT d.user_id,s.user_id,d.analysis_id,s.analysis_id,a.generation "
                        "FROM datasets d JOIN scenarios s ON s.dataset_id=d.id "
                        "JOIN analysis_projects a ON a.id=d.analysis_id "
                        "WHERE d.id=201"
                    )
                ).one()
                assert row[0] == row[1] == 101
                assert row[2] == row[3]
                assert row[2] is not None
                assert len(row[4]) == 32
            if starting_revision:
                verified = connection.execute(
                    text("SELECT email_normalized,email_verified_at FROM users WHERE id=101")
                ).one()
                assert verified[0] == "owner@example.com"
                assert verified[1] is not None
                assert connection.execute(text(
                    "SELECT accepted_terms_version,terms_accepted_at FROM users WHERE id=101"
                )).one() == (None, None)
            if starting_revision in {"0014_billing_spend_privacy", "0016_auto_welcome_credit"}:
                assert connection.execute(text(
                    "SELECT e.tokens,e.expires_at > now(),g.issued,g.remaining FROM billing_entries e "
                    "JOIN billing_grants g ON g.entry_id=e.id WHERE e.id=201"
                )).one() == (11, True, 11, 8)
        if starting_revision is None:
            _verify_scheduled_purge(target)
        if starting_revision == "0014_billing_spend_privacy":
            with target.begin() as connection:
                connection.execute(text("UPDATE users SET welcome_credit_unsettled = true WHERE id=102"))
            with pytest.raises(RuntimeError, match="Cannot discard unsettled welcome-credit eligibility"):
                command.downgrade(config, "0015_welcome_token_credit")
            with target.connect() as connection:
                assert connection.execute(text(
                    "SELECT welcome_credit_unsettled FROM users WHERE id=102"
                )).scalar_one() is True
                assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                    "0017_terms_acceptance"
                )
        if starting_revision == "0016_auto_welcome_credit":
            with pytest.raises(IntegrityError, match="ck_users_terms_acceptance_pair"):
                with target.begin() as connection:
                    connection.execute(text("UPDATE users SET terms_accepted_at = now() WHERE id=101"))
            with target.begin() as connection:
                connection.execute(text(
                    "UPDATE users SET accepted_terms_version = '2026-12-03', terms_accepted_at = now() WHERE id=101"
                ))
            with pytest.raises(RuntimeError, match="Cannot discard recorded Terms acceptance"):
                command.downgrade(config, "0016_auto_welcome_credit")
            with target.connect() as connection:
                assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                    "0017_terms_acceptance"
                )
                assert connection.scalar(text("SELECT accepted_terms_version FROM users WHERE id=101")) == "2026-12-03"
        target.dispose()
    finally:
        with admin.connect() as connection:
            connection.execute(
                text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=:database"),
                {"database": database},
            )
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
        admin.dispose()


def _verify_scheduled_purge(engine):
    with Session(engine, expire_on_commit=False) as db:
        assert db.scalar(text(
            "SELECT NOT EXISTS (SELECT 1 FROM pg_proc p, LATERAL aclexplode(p.proacl) acl "
            "WHERE p.oid = 'public.novaq_purge_expired_trash(integer)'::regprocedure "
            "AND acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') AND NOT p.prosecdef "
            "FROM pg_proc p WHERE p.oid = 'public.novaq_purge_expired_trash(integer)'::regprocedure"
        )) is True
        assert not db.scalars(text(
            "SELECT oid FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') "
            "AND has_function_privilege(oid, 'public.novaq_purge_expired_trash(integer)', 'EXECUTE')"
        )).all()
        owner = User(email="trash-owner@example.com", email_normalized="trash-owner@example.com")
        other = User(email="trash-other@example.com", email_normalized="trash-other@example.com")
        db.add_all((owner, other))
        db.flush()
        analysis = AnalysisProject(user_id=owner.id, name="Expired analysis")
        db.add(analysis)
        db.flush()
        dataset = Dataset(
            user_id=owner.id, analysis_id=analysis.id, name="Owned dataset",
            source_filename="owned.csv", source_format="csv",
        )
        loose_dataset = Dataset(
            user_id=owner.id, name="Expired standalone dataset",
            source_filename="standalone.csv", source_format="csv",
        )
        future_dataset = Dataset(
            user_id=other.id, name="Recoverable dataset",
            source_filename="recoverable.csv", source_format="csv",
        )
        db.add_all((dataset, loose_dataset, future_dataset))
        db.flush()
        scenario = Scenario(user_id=owner.id, analysis_id=analysis.id, dataset_id=dataset.id, name="Owned scenario")
        owned_job = Job(user_id=owner.id, kind="test", params_json={"analysis_id": analysis.id})
        db.add_all((scenario, owned_job))
        db.flush()
        external_job = Job(
            user_id=other.id, kind="test",
            result_json={"evidence_ids": {"selection": owned_job.id}},
        )
        db.add(external_job)
        instant = datetime.now(timezone.utc)
        expired_analysis = TrashReceipt(
            kind="analysis", owner_id=owner.id, target_id=analysis.id,
            target_generation=analysis.generation, expires_at=instant - timedelta(hours=1),
        )
        expired_dataset = TrashReceipt(
            kind="dataset", owner_id=owner.id, target_id=loose_dataset.id,
            target_generation=loose_dataset.generation, expires_at=instant - timedelta(hours=2),
        )
        future_receipt = TrashReceipt(
            kind="dataset", owner_id=other.id, target_id=future_dataset.id,
            target_generation=future_dataset.generation, expires_at=instant + timedelta(hours=1),
        )
        db.add_all((expired_analysis, expired_dataset, future_receipt))
        db.flush()
        analysis.trash_receipt = expired_analysis.receipt
        loose_dataset.trash_receipt = expired_dataset.receipt
        future_dataset.trash_receipt = future_receipt.receipt
        db.commit()

        assert db.execute(text("SELECT * FROM public.novaq_purge_expired_trash(1)")).one() == (1, 0)
        db.commit()
        assert cleanup_batch(db) == (0, 1)
        db.expire_all()
        assert expired_analysis.retry_at is not None
        assert db.scalars(select(AnalysisProject.id)).all() == [analysis.id]
        assert set(db.scalars(select(Dataset.id))) == {dataset.id, future_dataset.id}
        assert cleanup_batch(db) == (0, 0)
        db.delete(external_job)
        expired_analysis.retry_at = instant - timedelta(seconds=1)
        db.commit()
        with engine.begin() as held:
            held.execute(text("SELECT id FROM analysis_projects WHERE id = :id FOR UPDATE"), {"id": analysis.id})
            assert cleanup_batch(db) == (0, 1)
        db.refresh(expired_analysis)
        assert expired_analysis.retry_at is not None and expired_analysis.retry_at > instant
        expired_analysis.retry_at = instant - timedelta(seconds=1)
        db.commit()
        assert cleanup_batch(db) == (1, 0)
        assert db.scalars(select(AnalysisProject.id)).all() == []
        assert db.scalars(select(Scenario.id)).all() == []
        assert db.scalars(select(Job.id)).all() == []
        assert db.scalars(select(Dataset.id)).all() == [future_dataset.id]
        assert db.scalars(select(TrashReceipt.receipt)).all() == [future_receipt.receipt]
