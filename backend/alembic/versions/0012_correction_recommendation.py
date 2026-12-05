"""Retain a corrected revision's Engineer recommendation in its creation event."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0012_correction_recommendation"
down_revision = "0011_engineer_followup_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "finding_review_events",
        sa.Column("successor_impact_recommendation", JSONB(none_as_null=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_finding_review_events_successor_impact_recommendation"),
        "finding_review_events",
        "successor_impact_recommendation IS NULL OR COALESCE(("
        "event_type = 'propose_correction' AND actor_role = 'engineer' "
        "AND new_revision_id IS NOT NULL "
        "AND jsonb_typeof(successor_impact_recommendation) = 'object' "
        "AND successor_impact_recommendation - ARRAY['classification', 'reason'] = '{}'::jsonb "
        "AND jsonb_typeof(successor_impact_recommendation -> 'classification') = 'string' "
        "AND jsonb_typeof(successor_impact_recommendation -> 'reason') = 'string' "
        "AND successor_impact_recommendation ->> 'classification' "
        "IN ('routine', 'high_impact', 'needs_assessment') "
        "AND successor_impact_recommendation ->> 'reason' ~ '[^[:space:]]' "
        "AND length(successor_impact_recommendation ->> 'reason') <= 2000), false)",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE finding_review_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM finding_review_events
                WHERE successor_impact_recommendation IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while audited correction recommendations exist';
            END IF;
        END $$
    """)
    op.drop_constraint(
        op.f("ck_finding_review_events_successor_impact_recommendation"),
        "finding_review_events",
        type_="check",
    )
    op.drop_column("finding_review_events", "successor_impact_recommendation")
