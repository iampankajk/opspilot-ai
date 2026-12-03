"""Require a revision impact assessment on new approvals.

Revision ID: 0010_require_approval_impact
Revises: 0009_lead_impact_decision
"""

from alembic import op

revision = "0010_require_approval_impact"
down_revision = "0009_lead_impact_decision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION review_require_approval_assessment()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Approval requires a revision impact assessment'
                USING ERRCODE = '23514';
        END;
        $$
    """)
    # The prepare trigger replaces the caller's snapshot before this trigger checks it.
    # Existing triggers enforce Lead confirmation and session attribution on that snapshot.
    op.execute("""
        CREATE TRIGGER require_finding_approval_assessment
        BEFORE INSERT ON finding_review_events FOR EACH ROW
        WHEN (NEW.event_type = 'approve' AND NEW.impact_snapshot IS NULL)
        EXECUTE FUNCTION review_require_approval_assessment()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER require_finding_approval_assessment ON finding_review_events")
    op.execute("DROP FUNCTION review_require_approval_assessment()")
