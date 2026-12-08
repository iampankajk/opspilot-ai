"""Bind impact confirmation to an explicit authenticated review event.

Revision ID: 0009_lead_impact_decision
Revises: 0008_impact_approval
"""

import sqlalchemy as sa
from alembic import op

revision = "0009_lead_impact_decision"
down_revision = "0008_impact_approval"
branch_labels = None
depends_on = None


def install_verify_lead_impact(*, standalone: bool = False) -> None:
    confirmation_required = " OR NEW.event_type = 'confirm_impact'" if standalone else ""
    confirmation_action = ", 'confirm_impact'" if standalone else ""
    op.execute(f"""
        CREATE OR REPLACE FUNCTION review_verify_lead_impact_decision()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NEW.lead_decision_classification IS NULL THEN
                IF NEW.lead_decision_session_id IS NOT NULL OR NEW.lead_decision_reason IS NOT NULL
                    OR (NEW.event_type = 'approve' AND NEW.impact_snapshot IS NOT NULL)
                    {confirmation_required} THEN
                    RAISE EXCEPTION 'Approval requires an attributable Lead impact confirmation'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.actor_role <> 'lead'
                OR NEW.event_type NOT IN (
                    'approve', 'return_for_correction', 'permanently_reject'{confirmation_action})
                OR NEW.impact_snapshot IS NULL
                OR NEW.lead_decision_classification IS DISTINCT FROM
                    NEW.impact_snapshot ->> 'lead_confirmed_classification'
                OR NEW.lead_decision_reason IS DISTINCT FROM
                    NEW.impact_snapshot ->> 'lead_override_reason'
                OR (NEW.lead_decision_reason IS NOT NULL
                    AND NEW.lead_decision_reason !~ '[^[:space:]]') THEN
                RAISE EXCEPTION 'Lead impact decision does not match the assessed review action'
                    USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM actor_sessions s
            JOIN visitor_contexts w USING (visitor_context_id)
            WHERE s.session_id = NEW.lead_decision_session_id
                AND s.visitor_context_id = NEW.visitor_context_id AND s.actor_id = NEW.actor_id
                AND s.invalidated_at IS NULL AND w.invalidated_at IS NULL
                AND NEW.created_at >= s.created_at
                AND NEW.created_at < LEAST(s.expires_at, w.expires_at)
            FOR SHARE OF s, w;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Lead impact decision requires an active matching actor session'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)


def upgrade() -> None:
    op.add_column("finding_review_events", sa.Column("lead_decision_session_id", sa.Uuid()))
    op.add_column("finding_review_events", sa.Column("lead_decision_classification", sa.Text()))
    op.add_column("finding_review_events", sa.Column("lead_decision_reason", sa.Text()))
    install_verify_lead_impact()
    # The Task 6B prepare trigger locks the revision and replaces the supplied snapshot first.
    op.execute("""
        CREATE TRIGGER verify_lead_impact_decision
        BEFORE INSERT ON finding_review_events FOR EACH ROW
        EXECUTE FUNCTION review_verify_lead_impact_decision()
    """)


def downgrade() -> None:
    # Hold the DDL lock through the check so a concurrent insert cannot invalidate it.
    op.execute("LOCK TABLE finding_review_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM finding_review_events
                WHERE lead_decision_session_id IS NOT NULL
                    OR lead_decision_classification IS NOT NULL
                    OR lead_decision_reason IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade with attributed Lead decisions'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TRIGGER verify_lead_impact_decision ON finding_review_events")
    op.execute("DROP FUNCTION review_verify_lead_impact_decision()")
    op.drop_column("finding_review_events", "lead_decision_reason")
    op.drop_column("finding_review_events", "lead_decision_classification")
    op.drop_column("finding_review_events", "lead_decision_session_id")
