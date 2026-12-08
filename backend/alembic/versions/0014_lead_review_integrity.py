"""Bind Lead approvals to retained assessment content, sessions, and receipts."""

import sqlalchemy as sa
from alembic import op
from alembic.script import ScriptDirectory

revision = "0014_lead_review_integrity"
down_revision = "0013_lead_approval_batches"
branch_labels = None
depends_on = None


def install_lead_guard() -> None:
    # The prepare trigger runs first and replaces NEW.impact_snapshot from the locked revision.
    op.execute("""
        CREATE OR REPLACE FUNCTION review_verify_lead_impact_decision()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE session_start timestamptz;
        DECLARE session_end timestamptz;
        DECLARE checked_at timestamptz;
        DECLARE checked_snapshot jsonb;
        DECLARE prior record;
        BEGIN
            IF NEW.actor_role <> 'lead' THEN
                IF NEW.lead_decision_session_id IS NOT NULL
                    OR NEW.lead_decision_classification IS NOT NULL
                    OR NEW.lead_decision_reason IS NOT NULL
                    OR NEW.reused_impact_event_id IS NOT NULL THEN
                    RAISE EXCEPTION 'Lead attribution requires the Lead role'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;

            SELECT GREATEST(s.created_at, w.created_at), LEAST(s.expires_at, w.expires_at)
            INTO session_start, session_end
            FROM actor_sessions s
            JOIN visitor_contexts w USING (visitor_context_id)
            JOIN workspace_actors a USING (visitor_context_id, actor_id)
            WHERE s.session_id = NEW.lead_decision_session_id
                AND s.visitor_context_id = NEW.visitor_context_id
                AND s.actor_id = NEW.actor_id AND a.role = 'lead'
                AND s.invalidated_at IS NULL AND w.invalidated_at IS NULL
                AND a.disabled_at IS NULL
            FOR SHARE OF s, w, a;
            checked_at := clock_timestamp();
            IF session_start IS NULL OR checked_at < session_start OR checked_at >= session_end
                OR NEW.created_at < session_start OR NEW.created_at >= session_end THEN
                RAISE EXCEPTION 'Lead decision requires an active matching actor session'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.lead_decision_classification IS NULL THEN
                IF NEW.lead_decision_reason IS NOT NULL OR NEW.reused_impact_event_id IS NOT NULL
                    OR NEW.event_type IN ('approve', 'confirm_impact') THEN
                    RAISE EXCEPTION 'Approval requires an attributable Lead impact confirmation'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            -- A locking read rejects a stale Repeatable Read snapshot if the assessment
            -- was updated concurrently without advancing the draft.
            SELECT to_jsonb(a) INTO checked_snapshot
            FROM finding_impact_assessments a
            WHERE a.state_id = NEW.state_id AND a.revision_id = NEW.revision_id
            FOR SHARE OF a NOWAIT;
            IF NEW.impact_snapshot IS NULL OR NEW.impact_snapshot IS DISTINCT FROM checked_snapshot
                OR NEW.lead_decision_classification IS DISTINCT FROM
                    NEW.impact_snapshot ->> 'lead_confirmed_classification'
                OR NEW.lead_decision_reason IS DISTINCT FROM
                    NEW.impact_snapshot ->> 'lead_override_reason'
                OR (NEW.lead_decision_reason IS NOT NULL
                    AND NEW.lead_decision_reason !~ '[^[:space:]]') THEN
                RAISE EXCEPTION 'Lead impact decision does not match the assessed review action'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.reused_impact_event_id IS NOT NULL THEN
                SELECT * INTO prior FROM finding_review_events e
                WHERE e.state_id = NEW.state_id AND e.revision_id = NEW.revision_id
                    AND e.event_type = 'confirm_impact'
                ORDER BY e.draft_version DESC LIMIT 1;
                IF NEW.event_type <> 'approve' OR NEW.bulk_batch_id IS NOT NULL
                    OR prior.event_id IS DISTINCT FROM NEW.reused_impact_event_id
                    OR prior.actor_id IS DISTINCT FROM NEW.actor_id
                    OR prior.impact_snapshot IS DISTINCT FROM NEW.impact_snapshot THEN
                    RAISE EXCEPTION 'Reused Lead confirmation must match the current assessment'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)


def install_bulk_guards() -> None:
    # Compare the public receipt to the event without exposing internal session/key fields.
    op.execute("""
        CREATE FUNCTION review_bulk_item_matches(result jsonb, audit finding_review_events)
        RETURNS boolean LANGUAGE plpgsql STABLE SET search_path FROM CURRENT AS $$
        BEGIN
            IF result ->> 'outcome' IS DISTINCT FROM 'approved'
                OR result ->> 'logical_finding_id' IS DISTINCT FROM audit.logical_finding_id::text
                OR result ->> 'expected_revision_id' IS DISTINCT FROM audit.revision_id::text
                OR jsonb_typeof(result -> 'event') IS DISTINCT FROM 'object' THEN
                RETURN false;
            END IF;
            IF result - ARRAY['outcome', 'logical_finding_id', 'expected_revision_id', 'event']
                    <> '{}'::jsonb
                OR (result -> 'event') - 'created_at' IS DISTINCT FROM
                    to_jsonb(audit) - ARRAY[
                        'state_id', 'visitor_context_id', 'lead_decision_session_id',
                        'idempotency_key', 'request_digest', 'reused_impact_event_id', 'created_at'
                    ] THEN
                RETURN false;
            END IF;
            RETURN COALESCE((result -> 'event' ->> 'created_at')::timestamptz = audit.created_at,
                            false);
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
            RETURN false;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION review_verify_bulk_event_receipt()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE presented jsonb;
        BEGIN
            SELECT b.receipt INTO presented
            FROM finding_approval_batches b
            JOIN investigation_states s ON s.investigation_id = b.investigation_id
            WHERE b.batch_id = NEW.bulk_batch_id AND s.state_id = NEW.state_id
                AND b.actor_id = NEW.actor_id AND b.idempotency_key = NEW.idempotency_key;
            IF NOT FOUND OR presented ->> 'state_id' IS DISTINCT FROM NEW.state_id::text
                OR jsonb_typeof(presented -> 'results') IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION 'Bulk approval event requires a matching bulk approval receipt'
                    USING ERRCODE = '23514';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements(presented -> 'results') AS result
                WHERE review_bulk_item_matches(result, NEW)
            ) THEN
                RAISE EXCEPTION 'Bulk approval receipt must include its recorded approval'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION review_verify_bulk_receipt_events()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE receipt_state uuid;
        DECLARE results jsonb;
        DECLARE last_approval_version integer;
        DECLARE uuid_pattern constant text :=
            '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';
        BEGIN
            SELECT s.state_id INTO receipt_state
            FROM investigation_states s
            JOIN investigations i USING (investigation_id)
            JOIN workspace_actors a USING (visitor_context_id)
            WHERE i.investigation_id = NEW.investigation_id
                AND s.state_id::text = NEW.receipt ->> 'state_id'
                AND a.actor_id = NEW.actor_id AND a.role = 'lead';
            results := NEW.receipt -> 'results';
            IF NOT FOUND OR NEW.receipt ->> 'batch_id' IS DISTINCT FROM NEW.batch_id::text
                OR NEW.receipt ->> 'investigation_id' IS DISTINCT FROM NEW.investigation_id::text
                OR NEW.receipt - ARRAY[
                    'batch_id', 'investigation_id', 'state_id', 'draft_version', 'results'
                ] <> '{}'::jsonb
                OR jsonb_typeof(results) IS DISTINCT FROM 'array'
                OR jsonb_typeof(NEW.receipt -> 'draft_version') IS DISTINCT FROM 'number'
                OR NEW.receipt ->> 'draft_version' !~ '^(0|[1-9][0-9]*)$'
                OR NEW.idempotency_key !~ '[^[:space:]]' OR NEW.request_digest !~ '^[0-9a-f]{64}$'
            THEN
                RAISE EXCEPTION 'Invalid bulk approval receipt scope or payload'
                    USING ERRCODE = '23514';
            END IF;
            IF jsonb_array_length(results) NOT BETWEEN 1 AND 10 OR EXISTS (
                SELECT 1 FROM jsonb_array_elements(results) AS result
                GROUP BY result ->> 'logical_finding_id' HAVING count(*) > 1
            ) OR EXISTS (
                SELECT 1 FROM jsonb_array_elements(results) AS result
                WHERE NOT COALESCE(result ->> 'logical_finding_id' ~ uuid_pattern, false)
                    OR NOT COALESCE(result ->> 'expected_revision_id' ~ uuid_pattern, false)
                    OR CASE result ->> 'outcome'
                        WHEN 'blocked' THEN result - ARRAY[
                                'outcome', 'logical_finding_id', 'expected_revision_id', 'code',
                                'message'
                            ] <> '{}'::jsonb
                            OR jsonb_typeof(result -> 'code') IS DISTINCT FROM 'string'
                            OR jsonb_typeof(result -> 'message') IS DISTINCT FROM 'string'
                        WHEN 'approved' THEN NOT EXISTS (
                            SELECT 1 FROM finding_review_events e
                            WHERE e.state_id = receipt_state AND e.bulk_batch_id = NEW.batch_id
                                AND e.actor_id = NEW.actor_id
                                AND e.idempotency_key = NEW.idempotency_key
                                AND e.event_type = 'approve'
                                AND e.event_id::text = result -> 'event' ->> 'event_id'
                                AND review_bulk_item_matches(result, e)
                        )
                        ELSE true END
            ) THEN
                RAISE EXCEPTION 'Bulk approval receipt has invalid or unrecorded outcomes'
                    USING ERRCODE = '23514';
            END IF;
            SELECT max((result -> 'event' ->> 'draft_version')::integer)
            INTO last_approval_version
            FROM jsonb_array_elements(results) AS result WHERE result ->> 'outcome' = 'approved';
            IF last_approval_version IS NOT NULL
                AND NEW.receipt -> 'draft_version' IS DISTINCT FROM to_jsonb(last_approval_version)
            THEN
                RAISE EXCEPTION 'Bulk approval receipt must report the final approval version'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER bulk_event_requires_receipt
        AFTER INSERT ON finding_review_events DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.bulk_batch_id IS NOT NULL)
        EXECUTE FUNCTION review_verify_bulk_event_receipt()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER bulk_receipt_requires_recorded_outcomes
        AFTER INSERT ON finding_approval_batches DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION review_verify_bulk_receipt_events()
    """)


def upgrade() -> None:
    op.add_column("finding_review_events", sa.Column("reused_impact_event_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_finding_event_reused_impact",
        "finding_review_events",
        "finding_review_events",
        ["state_id", "reused_impact_event_id"],
        ["state_id", "event_id"],
        ondelete="RESTRICT",
    )
    install_lead_guard()
    install_bulk_guards()


def downgrade() -> None:
    op.execute(
        "LOCK TABLE finding_review_events, finding_approval_batches IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM finding_review_events WHERE reused_impact_event_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade with retained Lead confirmation reuse';
            END IF;
        END $$;
    """)
    op.execute("DROP TRIGGER bulk_event_requires_receipt ON finding_review_events")
    op.execute("DROP TRIGGER bulk_receipt_requires_recorded_outcomes ON finding_approval_batches")
    op.execute("DROP FUNCTION review_verify_bulk_event_receipt()")
    op.execute("DROP FUNCTION review_verify_bulk_receipt_events()")
    op.execute("DROP FUNCTION review_bulk_item_matches(jsonb, finding_review_events)")
    scripts = ScriptDirectory.from_config(op.get_context().config)
    scripts.get_revision("0009_lead_impact_decision").module.install_verify_lead_impact(
        standalone=True
    )
    op.drop_constraint(
        "fk_finding_event_reused_impact", "finding_review_events", type_="foreignkey"
    )
    op.drop_column("finding_review_events", "reused_impact_event_id")
