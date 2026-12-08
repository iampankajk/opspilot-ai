"""Retain guarded bulk receipts and allow standalone Lead impact decisions."""

import sqlalchemy as sa
from alembic import op
from alembic.script import ScriptDirectory
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013_lead_approval_batches"
down_revision = "0012_correction_recommendation"
branch_labels = None
depends_on = None


def install_event_guards(*, standalone: bool) -> None:
    scripts = ScriptDirectory.from_config(op.get_context().config)
    prepare = scripts.get_revision("0011_engineer_followup_mode").module.install_prepare_event
    verify = scripts.get_revision("0009_lead_impact_decision").module.install_verify_lead_impact
    prepare(followup_mode=True, standalone_impact=standalone)
    verify(standalone=standalone)


def upgrade() -> None:
    op.create_table(
        "finding_approval_batches",
        sa.Column("batch_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "investigation_id",
            sa.Uuid(),
            sa.ForeignKey("investigations.investigation_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "actor_id",
            sa.Uuid(),
            sa.ForeignKey("workspace_actors.actor_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("receipt", JSONB(), nullable=False),
        sa.UniqueConstraint(
            "investigation_id", "actor_id", "idempotency_key", name="uq_finding_approval_batch_key"
        ),
    )
    op.execute("""
        CREATE TRIGGER immutable_approval_batches BEFORE UPDATE OR DELETE
        ON finding_approval_batches FOR EACH ROW EXECUTE FUNCTION review_reject_mutation()
    """)
    op.execute("""
        CREATE TRIGGER retain_approval_batches BEFORE TRUNCATE ON finding_approval_batches
        FOR EACH STATEMENT EXECUTE FUNCTION review_reject_mutation()
    """)
    install_event_guards(standalone=True)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE finding_review_events, finding_approval_batches IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM finding_approval_batches)
                OR EXISTS (SELECT 1 FROM finding_review_events WHERE event_type = 'confirm_impact')
            THEN
                RAISE EXCEPTION 'Cannot downgrade with Lead batch or classification history';
            END IF;
        END $$;
    """)
    install_event_guards(standalone=False)
    op.drop_table("finding_approval_batches")
