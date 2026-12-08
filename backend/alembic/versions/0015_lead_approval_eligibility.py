"""Enforce approval eligibility and the creation version of all-blocked receipts."""

from alembic import op

revision = "0015_lead_approval_eligibility"
down_revision = "0014_lead_review_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION review_check_blocked_batch_version()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE current_state uuid;
        DECLARE current_version integer;
        BEGIN
            SELECT d.state_id, d.draft_version INTO current_state, current_version
            FROM working_drafts d
            JOIN investigations i USING (investigation_id)
            JOIN workspace_actors a USING (visitor_context_id)
            WHERE d.investigation_id = NEW.investigation_id AND a.actor_id = NEW.actor_id
                AND a.role = 'lead'
            FOR UPDATE OF d;
            IF NOT FOUND OR NEW.receipt ->> 'state_id' IS DISTINCT FROM current_state::text
                OR NEW.receipt -> 'draft_version' IS DISTINCT FROM to_jsonb(current_version) THEN
                RAISE EXCEPTION 'An all-blocked bulk approval receipt requires the current draft'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # Check the version at insertion while holding the same draft lock as review writers.
    # Batches with approval events keep using 0014's deferred event-derived version check.
    op.execute("""
        CREATE TRIGGER check_blocked_batch_version
        BEFORE INSERT ON finding_approval_batches FOR EACH ROW
        WHEN (NOT jsonb_path_exists(NEW.receipt, '$.results[*] ? (@.outcome == "approved")'))
        EXECUTE FUNCTION review_check_blocked_batch_version()
    """)

    op.execute("""
        CREATE FUNCTION review_prepare_guarded_bulk_impact()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE assessment record;
        DECLARE earlier_confirmation text;
        BEGIN
            SELECT a.* INTO assessment FROM finding_impact_assessments a
            WHERE a.state_id = NEW.state_id AND a.revision_id = NEW.revision_id
            FOR UPDATE OF a NOWAIT;
            IF NOT FOUND THEN
                RETURN NEW;  -- The existing assessment guard rejects missing assessments.
            END IF;

            SELECT e.lead_decision_classification INTO earlier_confirmation
            FROM finding_review_events e
            WHERE e.state_id = NEW.state_id AND e.revision_id = NEW.revision_id
                AND e.event_type = 'confirm_impact'
            ORDER BY e.draft_version DESC LIMIT 1;
            IF assessment.system_classification <> 'routine'
                OR assessment.high_impact_origin
                OR COALESCE(assessment.lead_confirmed_classification, 'routine') <> 'routine'
                OR COALESCE(assessment.engineer_recommended_classification, 'routine') <> 'routine'
                OR COALESCE(earlier_confirmation, 'routine') <> 'routine'
                OR NEW.lead_decision_reason IS NOT NULL
                OR assessment.trigger_hits IS DISTINCT FROM '[]'::jsonb
                OR jsonb_typeof(assessment.threshold_results) IS DISTINCT FROM 'object'
                OR (assessment.threshold_results ? 'unresolved_rules'
                    AND assessment.threshold_results -> 'unresolved_rules' <> '[]'::jsonb)
                OR (assessment.threshold_results ? 'input_quality'
                    AND assessment.threshold_results -> 'input_quality' <> '"sufficient"'::jsonb)
                OR EXISTS (
                    SELECT 1 FROM finding_revisions r
                    JOIN finding_revisions prior ON prior.state_id = r.state_id
                        AND prior.logical_finding_id = r.logical_finding_id
                        AND prior.revision_no < r.revision_no
                    JOIN finding_impact_assessments a ON a.state_id = prior.state_id
                        AND a.revision_id = prior.revision_id
                    WHERE r.state_id = NEW.state_id AND r.revision_id = NEW.revision_id
                        AND a.high_impact_origin
                ) THEN
                RAISE EXCEPTION 'Bulk approval requires individual review for this assessment'
                    USING ERRCODE = '23514';
            END IF;
            -- Check the pre-decision assessment before applying the batch's confirmation.
            -- The existing session and impact verifier checks the new projection before insertion.
            IF assessment.lead_confirmed_classification IS NULL
                OR assessment.lead_override_reason IS NOT NULL THEN
                UPDATE finding_impact_assessments a
                SET lead_confirmed_classification = 'routine', lead_override_reason = NULL
                WHERE a.state_id = NEW.state_id AND a.assessment_id = assessment.assessment_id
                RETURNING to_jsonb(a) INTO NEW.impact_snapshot;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # Runs after prepare_finding_review_event takes the draft/revision locks and before the
    # existing require/verify triggers consume the resulting impact snapshot.
    op.execute("""
        CREATE TRIGGER prepare_guarded_bulk_impact
        BEFORE INSERT ON finding_review_events FOR EACH ROW
        WHEN (NEW.event_type = 'approve' AND NEW.bulk_batch_id IS NOT NULL
              AND NEW.lead_decision_classification = 'routine')
        EXECUTE FUNCTION review_prepare_guarded_bulk_impact()
    """)
    op.execute("""
        CREATE FUNCTION review_verify_approval_eligibility()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NOT COALESCE(NEW.lead_decision_classification IN ('routine', 'high_impact'), false)
            THEN
                RAISE EXCEPTION 'Approval requires resolved Lead impact classification'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.bulk_batch_id IS NOT NULL AND NEW.lead_decision_classification <> 'routine'
            THEN
                RAISE EXCEPTION 'Bulk approval requires a routine Lead impact classification'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # Alphabetical order runs the attributable Lead/session verifier before this final check.
    op.execute("""
        CREATE TRIGGER verify_resolved_finding_approval
        BEFORE INSERT ON finding_review_events FOR EACH ROW WHEN (NEW.event_type = 'approve')
        EXECUTE FUNCTION review_verify_approval_eligibility()
    """)


def downgrade() -> None:
    # Only remove the forward guards. Events, receipts, and all 0014 protections remain.
    op.execute("DROP TRIGGER verify_resolved_finding_approval ON finding_review_events")
    op.execute("DROP TRIGGER prepare_guarded_bulk_impact ON finding_review_events")
    op.execute("DROP TRIGGER check_blocked_batch_version ON finding_approval_batches")
    op.execute("DROP FUNCTION review_verify_approval_eligibility()")
    op.execute("DROP FUNCTION review_prepare_guarded_bulk_impact()")
    op.execute("DROP FUNCTION review_check_blocked_batch_version()")
