"""Provide the bounded PostgreSQL cleanup entry point for Supabase Cron."""

import sqlalchemy as sa
from alembic import op

revision = "0012_trash_purge"
down_revision = "0011_trash"
branch_labels = None
depends_on = None

FUNCTION = "novaq_purge_expired_trash"

PURGE_BODY = """
DECLARE
    item trash_receipts%ROWTYPE;
    parent_id integer;
    stop_at timestamp with time zone;
BEGIN
    purged := 0;
    deferred := 0;
    IF batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 25 THEN
        RAISE EXCEPTION 'Trash cleanup batch size must be 1 to 25' USING ERRCODE = '22023';
    END IF;

    -- Serialize cleanup callers while allowing ordinary Trash actions.
    IF NOT pg_try_advisory_xact_lock(hashtextextended('novaq.trash.cleanup', 0)) THEN
        RETURN NEXT;
        RETURN;
    END IF;

    stop_at := clock_timestamp() + interval '15 seconds';
    FOR item IN
        SELECT r.* FROM trash_receipts r
        WHERE r.expires_at <= clock_timestamp()
          AND (r.retry_at IS NULL OR r.retry_at <= clock_timestamp())
        ORDER BY r.expires_at, r.receipt
        LIMIT batch_size
    LOOP
        EXIT WHEN clock_timestamp() >= stop_at;
        BEGIN
            -- Match the restore row-lock order: parent, target, then receipt.
            IF item.kind = 'analysis' THEN
                PERFORM 1 FROM analysis_projects a
                WHERE a.id = item.target_id AND a.user_id = item.owner_id
                  AND a.generation = item.target_generation AND a.trash_receipt = item.receipt
                FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Trash target unavailable';
                END IF;
            ELSIF item.kind = 'dataset' THEN
                SELECT d.analysis_id INTO parent_id FROM datasets d
                WHERE d.id = item.target_id AND d.user_id = item.owner_id
                  AND d.generation = item.target_generation AND d.trash_receipt = item.receipt;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Trash target unavailable';
                END IF;
                IF parent_id IS NOT NULL THEN
                    PERFORM 1 FROM analysis_projects a
                    WHERE a.id = parent_id AND a.user_id = item.owner_id FOR UPDATE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Trash parent unavailable';
                    END IF;
                END IF;
                PERFORM 1 FROM datasets d
                WHERE d.id = item.target_id AND d.user_id = item.owner_id
                  AND d.generation = item.target_generation AND d.trash_receipt = item.receipt
                  AND d.analysis_id IS NOT DISTINCT FROM parent_id
                FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Trash target changed';
                END IF;
            ELSE
                RAISE EXCEPTION 'Trash target type unavailable';
            END IF;

            PERFORM 1 FROM trash_receipts r
            WHERE r.receipt = item.receipt AND r.owner_id = item.owner_id AND r.kind = item.kind
              AND r.target_id = item.target_id AND r.target_generation = item.target_generation
              AND r.expires_at <= clock_timestamp()
              AND (r.retry_at IS NULL OR r.retry_at <= clock_timestamp())
            FOR UPDATE;
            IF NOT FOUND THEN
                CONTINUE;
            END IF;

            IF item.kind = 'dataset' THEN
                IF EXISTS (SELECT 1 FROM scenarios s WHERE s.dataset_id = item.target_id)
                   OR EXISTS (
                       SELECT 1 FROM jobs j
                       WHERE j.params_json ->> 'dataset_id' = item.target_id::text
                          OR j.params_json ->> 'dataset_generation' = item.target_generation
                   )
                THEN
                    RAISE EXCEPTION 'Trash dataset has references';
                END IF;
                DELETE FROM datasets d WHERE d.id = item.target_id AND d.user_id = item.owner_id;
            ELSE
                IF EXISTS (
                    SELECT 1 FROM datasets d WHERE d.analysis_id = item.target_id AND d.user_id <> item.owner_id
                ) OR EXISTS (
                    SELECT 1 FROM scenarios s WHERE s.analysis_id = item.target_id AND s.user_id <> item.owner_id
                ) OR EXISTS (
                    SELECT 1 FROM scenarios s JOIN datasets d ON d.id = s.dataset_id
                    WHERE d.analysis_id = item.target_id AND s.analysis_id IS DISTINCT FROM item.target_id
                ) OR EXISTS (
                    SELECT 1 FROM trash_receipts r JOIN datasets d ON d.trash_receipt = r.receipt
                    WHERE d.analysis_id = item.target_id AND r.expires_at > clock_timestamp()
                ) OR EXISTS (
                    SELECT 1 FROM jobs j
                    WHERE (
                        j.user_id <> item.owner_id
                        OR (j.params_json ->> 'analysis_id') IS DISTINCT FROM item.target_id::text
                    ) AND (
                        j.params_json ->> 'analysis_id' = item.target_id::text
                        OR EXISTS (
                            SELECT 1 FROM datasets d WHERE d.analysis_id = item.target_id AND (
                                j.params_json ->> 'dataset_id' = d.id::text
                                OR j.params_json ->> 'dataset_generation' = d.generation
                            )
                        ) OR EXISTS (
                            SELECT 1 FROM scenarios s WHERE s.analysis_id = item.target_id
                              AND j.params_json ->> 'scenario_id' = s.id::text
                        ) OR EXISTS (
                            SELECT 1 FROM jobs owned WHERE owned.user_id = item.owner_id
                              AND owned.params_json ->> 'analysis_id' = item.target_id::text
                              AND owned.id::text IN (
                                  j.params_json ->> 'des_job_id', j.params_json ->> 'mc_job_id',
                                  j.params_json ->> 'validation_job_id', j.result_json #>> '{evidence_ids,selection}',
                                  j.result_json #>> '{evidence_ids,des}', j.result_json #>> '{evidence_ids,mc}',
                                  j.result_json #>> '{evidence_ids,validation}'
                              )
                        )
                    )
                ) THEN
                    RAISE EXCEPTION 'Trash analysis has references or retained uploads';
                END IF;

                DELETE FROM trash_receipts r USING datasets d
                WHERE d.analysis_id = item.target_id AND d.trash_receipt = r.receipt
                  AND r.kind = 'dataset' AND r.owner_id = item.owner_id;
                DELETE FROM jobs j WHERE j.user_id = item.owner_id
                  AND j.params_json ->> 'analysis_id' = item.target_id::text;
                DELETE FROM scenarios s WHERE s.analysis_id = item.target_id AND s.user_id = item.owner_id;
                DELETE FROM datasets d WHERE d.analysis_id = item.target_id AND d.user_id = item.owner_id;
                DELETE FROM analysis_projects a WHERE a.id = item.target_id AND a.user_id = item.owner_id;
            END IF;

            DELETE FROM trash_receipts r WHERE r.receipt = item.receipt;
            purged := purged + 1;
        EXCEPTION WHEN raise_exception OR integrity_constraint_violation OR lock_not_available OR deadlock_detected THEN
            UPDATE trash_receipts r SET retry_at = clock_timestamp() + interval '15 minutes'
            WHERE r.receipt = (
                SELECT retry.receipt FROM trash_receipts retry
                WHERE retry.receipt = item.receipt AND retry.expires_at <= clock_timestamp()
                FOR UPDATE SKIP LOCKED
            );
            IF FOUND THEN
                deferred := deferred + 1;
            END IF;
        END;
    END LOOP;
    RETURN NEXT;
END;
"""


def _location(bind: sa.Connection) -> tuple[str, str]:
    schema = bind.scalar(sa.text("SELECT current_schema()"))
    if not isinstance(schema, str) or not sa.inspect(bind).has_table("trash_receipts", schema=schema):
        raise RuntimeError("Trash receipt table could not be verified in the current schema.")
    quoted_schema = bind.dialect.identifier_preparer.quote_schema(schema)
    return f"{quoted_schema}.{FUNCTION}", quoted_schema


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    qualified, schema = _location(bind)
    op.execute(sa.text(f"""
        CREATE FUNCTION {qualified}(batch_size integer DEFAULT 25)
        RETURNS TABLE(purged integer, deferred integer)
        LANGUAGE plpgsql SECURITY INVOKER
        SET search_path = pg_catalog, {schema}, pg_temp
        SET lock_timeout = '2s'
        AS $novaq_trash_purge$
        {PURGE_BODY}
        $novaq_trash_purge$
    """))
    op.execute(f"REVOKE ALL ON FUNCTION {qualified}(integer) FROM PUBLIC")
    for role in ("anon", "authenticated", "service_role"):
        if bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :role)"), {"role": role}):
            quoted = bind.dialect.identifier_preparer.quote(role)
            op.execute(f"REVOKE ALL ON FUNCTION {qualified}(integer) FROM {quoted}")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        qualified, _ = _location(bind)
        op.execute(f"DROP FUNCTION {qualified}(integer)")
