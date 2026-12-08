"""Require the current revision's audited Engineer recommendation for bulk review."""

from alembic import op

revision = "0016_bulk_engineer_provenance"
down_revision = "0015_lead_approval_eligibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Validation is the boundary that fixes the effective recommendation for this revision.
    # Exactly one complete validation snapshot must agree with the current assessment.
    op.execute("""
        CREATE FUNCTION review_has_routine_engineer_validation(
            finding_state uuid, finding_id uuid, target_revision uuid
        ) RETURNS boolean LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
            SELECT count(*) = 1 AND COALESCE(bool_and(
                e.actor_role = 'engineer'
                AND e.prior_review_status = 'awaiting_engineer_review'
                AND e.new_review_status = 'awaiting_lead_review'
                AND e.impact_snapshot ->> 'state_id' = a.state_id::text
                AND e.impact_snapshot ->> 'revision_id' = a.revision_id::text
                AND e.impact_snapshot ->> 'assessment_id' = a.assessment_id::text
                AND e.impact_snapshot -> 'engineer_recommended_classification'
                    IN ('null'::jsonb, '"routine"'::jsonb)
                AND e.impact_snapshot -> 'engineer_recommended_classification'
                    = to_jsonb(a) -> 'engineer_recommended_classification'
                AND e.impact_snapshot -> 'engineer_reason' = to_jsonb(a) -> 'engineer_reason'
            ), false)
            FROM finding_review_events e
            JOIN finding_impact_assessments a
                ON a.state_id = e.state_id AND a.revision_id = e.revision_id
            WHERE e.state_id = finding_state AND e.logical_finding_id = finding_id
                AND e.revision_id = target_revision AND e.event_type = 'validate';
        $$
    """)
    op.execute("""
        CREATE FUNCTION review_check_bulk_engineer_validation()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NOT review_has_routine_engineer_validation(
                NEW.state_id, NEW.logical_finding_id, NEW.revision_id
            ) THEN
                RAISE EXCEPTION
                    'Bulk requires individual review of the audited Engineer recommendation'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # Runs after the existing draft/revision lock and before bulk applies its confirmation.
    op.execute("""
        CREATE TRIGGER prepare_guarded_bulk_engineer_validation
        BEFORE INSERT ON finding_review_events FOR EACH ROW
        WHEN (NEW.event_type = 'approve' AND NEW.bulk_batch_id IS NOT NULL
              AND NEW.lead_decision_classification = 'routine' AND NEW.impact_snapshot IS NOT NULL)
        EXECUTE FUNCTION review_check_bulk_engineer_validation()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER prepare_guarded_bulk_engineer_validation ON finding_review_events")
    op.execute("DROP FUNCTION review_check_bulk_engineer_validation()")
    op.execute("DROP FUNCTION review_has_routine_engineer_validation(uuid, uuid, uuid)")
