"""Require Lead classification before approval of an assessed finding.

Revision ID: 0008_impact_approval
Revises: 0007_human_findings_review
"""

from alembic import op

revision = "0008_impact_approval"
down_revision = "0007_human_findings_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION review_require_impact_confirmation()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE inherited_high boolean;
        BEGIN
            SELECT EXISTS (
                SELECT 1 FROM finding_revisions current_revision
                JOIN finding_revisions prior ON prior.state_id = current_revision.state_id
                    AND prior.logical_finding_id = current_revision.logical_finding_id
                    AND prior.revision_no < current_revision.revision_no
                JOIN finding_impact_assessments impact ON impact.state_id = prior.state_id
                    AND impact.revision_id = prior.revision_id
                WHERE current_revision.state_id = NEW.state_id
                    AND current_revision.revision_id = NEW.revision_id
                    AND impact.high_impact_origin
            ) INTO inherited_high;
            IF (NEW.impact_snapshot IS NOT NULL OR inherited_high)
                AND NEW.impact_snapshot ->> 'lead_confirmed_classification' IS NULL THEN
                RAISE EXCEPTION 'Approval requires Lead impact confirmation'
                    USING ERRCODE = '23514';
            END IF;
            IF inherited_high AND (NEW.reason IS NULL OR NEW.reason !~ '[^[:space:]]') THEN
                RAISE EXCEPTION 'Review action requires a reason' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # PostgreSQL runs same-kind triggers alphabetically. The Task 6B prepare trigger
    # first locks the draft/revision and replaces any caller-supplied impact snapshot.
    op.execute("""
        CREATE TRIGGER require_finding_impact_confirmation
        BEFORE INSERT ON finding_review_events
        FOR EACH ROW WHEN (NEW.event_type = 'approve')
        EXECUTE FUNCTION review_require_impact_confirmation()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER require_finding_impact_confirmation ON finding_review_events")
    op.execute("DROP FUNCTION review_require_impact_confirmation()")
