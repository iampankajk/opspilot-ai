"""Retain explicit Engineer follow-up intent in the append-only audit.

Revision ID: 0011_engineer_followup_mode
Revises: 0010_require_approval_impact
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_engineer_followup_mode"
down_revision = "0010_require_approval_impact"
branch_labels = None
depends_on = None


def install_prepare_event(*, followup_mode: bool, standalone_impact: bool = False) -> None:
    extra_state = ", 'needs_further_investigation'" if followup_mode else ""
    impact_action = (
        "('confirm_impact', 'lead', 'awaiting_lead_review', false, ARRAY['awaiting_lead_review']),"
        if standalone_impact
        else ""
    )
    independent_actions = "('approve', 'confirm_impact')" if standalone_impact else "('approve')"
    mode_guard = (
        """
        IF NEW.event_type IN ('request_further_investigation', 'publish_followup')
            AND revision.review_status = 'needs_further_investigation' THEN
            SELECT e.follow_up_mode INTO previous_mode
            FROM finding_review_events e
            WHERE e.state_id = NEW.state_id AND e.revision_id = NEW.revision_id
              AND e.event_type = 'request_further_investigation'
            ORDER BY e.draft_version DESC LIMIT 1;
            IF NEW.event_type = 'request_further_investigation'
               AND (NEW.follow_up_mode IS NULL
                    OR NEW.follow_up_mode IS NOT DISTINCT FROM previous_mode) THEN
                RAISE EXCEPTION 'A new investigation decision must change the follow-up mode'
                    USING ERRCODE = '23514';
            ELSIF NEW.event_type = 'publish_followup' AND previous_mode = 'manual' THEN
                RAISE EXCEPTION 'Manual investigation must be explicitly changed to AI'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
    """
        if followup_mode
        else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION review_prepare_event()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE logical record;
        DECLARE revision record;
        DECLARE current_version integer;
        DECLARE expected_role text;
        DECLARE target_status text;
        DECLARE reason_required boolean;
            previous_mode text;
        BEGIN
            SELECT * INTO logical FROM logical_findings
            WHERE state_id = NEW.state_id AND logical_finding_id = NEW.logical_finding_id;
            IF NOT FOUND OR logical.visitor_context_id <> NEW.visitor_context_id THEN
                RAISE EXCEPTION 'Review finding is outside the workspace' USING ERRCODE = '23514';
            END IF;
            SELECT draft_version INTO current_version FROM working_drafts
            WHERE investigation_id = logical.investigation_id AND state_id = NEW.state_id
            FOR UPDATE;
            IF NOT FOUND OR NEW.draft_version <> current_version + 1 THEN
                RAISE EXCEPTION 'Stale finding draft version' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO logical FROM logical_findings
            WHERE state_id = NEW.state_id AND logical_finding_id = NEW.logical_finding_id;
            SELECT * INTO revision FROM finding_revisions
            WHERE state_id = NEW.state_id AND revision_id = NEW.revision_id FOR UPDATE;
            IF NOT FOUND OR logical.current_revision_id <> NEW.revision_id
                OR logical.is_permanently_rejected OR revision.is_superseded
                OR NOT revision.is_sealed
                OR NEW.created_at < revision.created_at THEN
                RAISE EXCEPTION 'Only the active revision can be reviewed' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM workspace_actors
            WHERE visitor_context_id = NEW.visitor_context_id AND actor_id = NEW.actor_id
              AND role = NEW.actor_role AND disabled_at IS NULL FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Review requires an active workspace actor' USING ERRCODE = '23514';
            END IF;

            SELECT role, target, needs_reason INTO expected_role, target_status, reason_required
            FROM (VALUES
                ('validate', 'engineer', 'awaiting_lead_review', false,
                    ARRAY['awaiting_engineer_review']),
                ('request_further_investigation', 'engineer', 'needs_further_investigation', true,
                    ARRAY['awaiting_engineer_review'{extra_state}]),
                ('reject_validation', 'engineer', 'validation_rejected', true,
                    ARRAY['awaiting_engineer_review']),
                {impact_action}
                ('approve', 'lead', 'approved', false, ARRAY['awaiting_lead_review']),
                ('return_for_correction', 'lead', 'returned_for_correction', true,
                    ARRAY['awaiting_lead_review']),
                ('permanently_reject', 'lead', 'permanently_rejected', true,
                    ARRAY['awaiting_lead_review']),
                ('propose_correction', 'engineer', revision.review_status, true,
                    ARRAY['awaiting_engineer_review', 'awaiting_lead_review',
                          'needs_further_investigation', 'validation_rejected',
                          'returned_for_correction', 'approved']),
                ('publish_followup', 'engineer', revision.review_status, true,
                    ARRAY['needs_further_investigation', 'returned_for_correction'])
            ) AS actions(action, role, target, needs_reason, allowed_prior)
            WHERE action = NEW.event_type AND revision.review_status = ANY(allowed_prior);
            IF NOT FOUND OR NEW.actor_role <> expected_role
                OR (NEW.bulk_batch_id IS NOT NULL AND NEW.event_type <> 'approve')
                OR ((NEW.event_type IN ('propose_correction', 'publish_followup')) <>
                    (NEW.new_revision_id IS NOT NULL)) THEN
                RAISE EXCEPTION 'Invalid finding review action' USING ERRCODE = '23514';
            END IF;
            {mode_guard}
            IF NEW.new_revision_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM finding_revisions r
                WHERE r.state_id = NEW.state_id AND r.revision_id = NEW.new_revision_id
            ) THEN
                RAISE EXCEPTION 'Correction successor must be a new revision'
                    USING ERRCODE = '23514';
            END IF;

            SELECT to_jsonb(a) INTO NEW.impact_snapshot FROM finding_impact_assessments a
            WHERE a.state_id = NEW.state_id AND a.revision_id = NEW.revision_id;
            IF NEW.event_type IN {independent_actions} THEN
                IF NEW.actor_id = revision.created_by_actor_id OR NOT EXISTS (
                    SELECT 1 FROM finding_review_events e
                    WHERE e.state_id = NEW.state_id AND e.revision_id = NEW.revision_id
                      AND e.event_type = 'validate' AND e.actor_id <> NEW.actor_id
                ) THEN
                    RAISE EXCEPTION 'Lead review requires independent Engineer validation'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            IF NEW.event_type = 'approve' THEN
                reason_required := COALESCE(
                    (NEW.impact_snapshot ->> 'high_impact_origin')::boolean, false
                ) OR COALESCE(
                    NEW.impact_snapshot ->> 'lead_confirmed_classification' = 'high_impact', false
                );
            ELSIF NEW.event_type = 'validate' AND NOT EXISTS (
                SELECT 1 FROM finding_revision_citations c
                WHERE c.state_id = NEW.state_id AND c.revision_id = NEW.revision_id
            ) THEN
                RAISE EXCEPTION 'Validation requires evidence citations' USING ERRCODE = '23514';
            END IF;
            IF reason_required AND (NEW.reason IS NULL OR NEW.reason !~ '[^[:space:]]') THEN
                RAISE EXCEPTION 'Review action requires a reason' USING ERRCODE = '23514';
            END IF;
            NEW.prior_review_status := revision.review_status;
            NEW.new_review_status := target_status;
            NEW.prior_superseded := revision.is_superseded;
            NEW.new_superseded := NEW.new_revision_id IS NOT NULL;
            RETURN NEW;
        END;
        $$
    """)


def upgrade() -> None:
    op.add_column("finding_review_events", sa.Column("follow_up_mode", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_finding_review_events_follow_up_mode"),
        "finding_review_events",
        "follow_up_mode IS NULL OR "
        "(event_type = 'request_further_investigation' AND follow_up_mode IN ('manual', 'ai'))"
        " OR (event_type = 'publish_followup' AND follow_up_mode = 'ai')",
    )
    install_prepare_event(followup_mode=True)


def downgrade() -> None:
    # Serialize the loss check with review writers.
    op.execute("LOCK TABLE finding_review_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM finding_review_events WHERE follow_up_mode IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while recorded Engineer follow-up modes exist';
            END IF;
        END $$
    """)
    install_prepare_event(followup_mode=False)
    op.drop_constraint(
        op.f("ck_finding_review_events_follow_up_mode"), "finding_review_events", type_="check"
    )
    op.drop_column("finding_review_events", "follow_up_mode")
