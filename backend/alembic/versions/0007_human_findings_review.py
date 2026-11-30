"""human_findings_review

Revision ID: 0007_human_findings_review
Revises: 0006_actor_auth
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_human_findings_review"
down_revision = "0006_actor_auth"
branch_labels = None
depends_on = None

AI_ORIGIN_PARENTS = {
    "findings": ("generation_id",),
    "finding_cases": ("finding_id",),
    "ai_proposals": ("generation_id", "finding_id"),
    "evidence_citations": ("proposal_id",),
    "assessment_result_refs": ("proposal_id",),
}
PROVENANCE_TABLES = (
    *AI_ORIGIN_PARENTS,
    "evidence_requests",
    "retrieval_results",
    "retrieval_result_records",
    "evidence_records",
    "case_evidence_links",
)


def upgrade() -> None:
    # Drain writers before rebuilding the generation index and reading the legacy graph.
    op.execute("LOCK TABLE investigations, ai_generation_requests IN ACCESS EXCLUSIVE MODE")
    op.execute(f"LOCK TABLE {', '.join(PROVENANCE_TABLES)} IN SHARE ROW EXCLUSIVE MODE")
    op.create_unique_constraint(
        "uq_investigation_workspace", "investigations", ["investigation_id", "visitor_context_id"]
    )
    op.add_column(
        "ai_generation_requests",
        sa.Column("generation_kind", sa.Text(), server_default="initial", nullable=False),
    )
    op.add_column(
        "ai_generation_requests",
        sa.Column("follow_up_of_logical_finding_id", sa.Uuid(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_ai_generation_requests_generation_kind"),
        "ai_generation_requests",
        "(generation_kind = 'initial' AND follow_up_of_logical_finding_id IS NULL) OR "
        "(generation_kind = 'followup' AND follow_up_of_logical_finding_id IS NOT NULL)",
    )
    set_completed_index("status = 'completed' AND generation_kind = 'initial'")
    op.create_table(
        "logical_findings",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("logical_finding_id", sa.Uuid(), nullable=False),
        sa.Column("investigation_id", sa.Uuid(), nullable=False),
        sa.Column("visitor_context_id", sa.Uuid(), nullable=False),
        sa.Column("thread_kind", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("logical_finding_ref", sa.Text(), nullable=False),
        sa.Column("origin_finding_id", sa.Uuid(), nullable=True),
        sa.Column("is_permanently_rejected", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("current_revision_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["investigation_id", "visitor_context_id"],
            ["investigations.investigation_id", "investigations.visitor_context_id"],
            name=op.f("fk_logical_findings_investigation_id_investigations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "investigation_id"],
            ["investigation_states.state_id", "investigation_states.investigation_id"],
            name=op.f("fk_logical_findings_state_id_investigation_states"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "origin_finding_id", "thread_kind"],
            ["findings.state_id", "findings.finding_id", "findings.thread_kind"],
            name=op.f("fk_logical_findings_state_id_findings"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id"],
            ["case_threads.state_id", "case_threads.thread_kind", "case_threads.case_id"],
            name=op.f("fk_logical_findings_state_id_case_threads"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("state_id", "logical_finding_id", name=op.f("pk_logical_findings")),
        sa.UniqueConstraint(
            "state_id",
            "logical_finding_id",
            "visitor_context_id",
            name="uq_logical_finding_workspace",
        ),
        sa.UniqueConstraint("state_id", "origin_finding_id", name="uq_logical_finding_origin"),
        sa.UniqueConstraint(
            "state_id",
            "thread_kind",
            "case_id",
            "logical_finding_id",
            name="uq_logical_finding_case",
        ),
        sa.UniqueConstraint(
            "state_id", "thread_kind", "logical_finding_ref", name="uq_logical_finding_ref"
        ),
    )
    op.create_table(
        "finding_revisions",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("logical_finding_id", sa.Uuid(), nullable=False),
        sa.Column("visitor_context_id", sa.Uuid(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("parent_revision_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("origin_generation_id", sa.Uuid(), nullable=True),
        sa.Column("origin_proposal_id", sa.Uuid(), nullable=True),
        sa.Column("origin_evidence_request_id", sa.Uuid(), nullable=True),
        sa.Column("claim", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("proposed_status", sa.Text(), nullable=False),
        sa.Column("rationale", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("limitations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("next_questions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("change_reason", sa.Text(), nullable=True),
        sa.Column("created_by_actor_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "review_status", sa.Text(), server_default="awaiting_engineer_review", nullable=False
        ),
        sa.Column("is_superseded", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_by_revision_id", sa.Uuid(), nullable=True),
        sa.Column("is_sealed", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint(
            "(is_superseded AND superseded_at IS NOT NULL AND superseded_by_revision_id IS NOT "
            "NULL AND superseded_by_revision_id <> revision_id AND superseded_at >= created_at "
            "AND review_status <> 'permanently_rejected') OR (NOT is_superseded AND superseded_at "
            "IS NULL AND superseded_by_revision_id IS NULL)",
            name=op.f("ck_finding_revisions_supersession"),
        ),
        sa.CheckConstraint(
            "(revision_no = 1 AND parent_revision_id IS NULL AND source = 'ai') OR (revision_no > "
            "1 AND parent_revision_id IS NOT NULL AND source IN ('human_corrected', "
            "'ai_followup'))",
            name=op.f("ck_finding_revisions_revision_lineage"),
        ),
        sa.CheckConstraint(
            "(source = 'ai' AND created_by_actor_id IS NULL AND origin_proposal_id IS NOT NULL "
            "AND origin_generation_id IS NOT NULL AND origin_evidence_request_id IS NOT NULL) OR "
            "(source = 'ai_followup' AND created_by_actor_id IS NOT NULL AND origin_generation_id "
            "IS NOT NULL AND origin_evidence_request_id IS NOT NULL) OR (source = "
            "'human_corrected' AND created_by_actor_id IS NOT NULL AND origin_generation_id IS "
            "NULL AND origin_proposal_id IS NULL AND origin_evidence_request_id IS NULL)",
            name=op.f("ck_finding_revisions_source_provenance"),
        ),
        sa.CheckConstraint(
            "claim ~ '[^[:space:]]' AND length(claim) <= 240",
            name=op.f("ck_finding_revisions_claim"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(rationale) = 'array' AND jsonb_typeof(limitations) = 'array' AND "
            "jsonb_typeof(next_questions) = 'array'",
            name=op.f("ck_finding_revisions_content_arrays"),
        ),
        sa.CheckConstraint(
            "kind IN ('observation','hypothesis')", name=op.f("ck_finding_revisions_kind")
        ),
        sa.CheckConstraint(
            "proposed_status IN ('confirmed','not_confirmed','inconclusive')",
            name=op.f("ck_finding_revisions_proposal_status"),
        ),
        sa.CheckConstraint(
            "review_status IN ('awaiting_engineer_review', 'needs_further_investigation', "
            "'validation_rejected', 'awaiting_lead_review', 'returned_for_correction', "
            "'approved', 'permanently_rejected')",
            name=op.f("ck_finding_revisions_review_status"),
        ),
        sa.CheckConstraint(
            "source = 'ai' OR (change_reason IS NOT NULL AND change_reason ~ '[^[:space:]]')",
            name=op.f("ck_finding_revisions_change_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "parent_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name=op.f("fk_finding_revisions_state_id_finding_revisions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "superseded_by_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name="fk_finding_revision_successor",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "visitor_context_id"],
            [
                "logical_findings.state_id",
                "logical_findings.logical_finding_id",
                "logical_findings.visitor_context_id",
            ],
            name=op.f("fk_finding_revisions_state_id_logical_findings"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "origin_generation_id", "origin_evidence_request_id"],
            [
                "ai_generation_requests.state_id",
                "ai_generation_requests.generation_id",
                "ai_generation_requests.evidence_request_id",
            ],
            name=op.f("fk_finding_revisions_state_id_ai_generation_requests"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "origin_proposal_id", "origin_evidence_request_id"],
            [
                "ai_proposals.state_id",
                "ai_proposals.proposal_id",
                "ai_proposals.evidence_request_id",
            ],
            name=op.f("fk_finding_revisions_state_id_ai_proposals"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["visitor_context_id", "created_by_actor_id"],
            ["workspace_actors.visitor_context_id", "workspace_actors.actor_id"],
            name=op.f("fk_finding_revisions_visitor_context_id_workspace_actors"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("state_id", "revision_id", name=op.f("pk_finding_revisions")),
        sa.UniqueConstraint(
            "state_id", "logical_finding_id", "revision_id", name="uq_finding_revision_finding"
        ),
        sa.UniqueConstraint(
            "state_id", "logical_finding_id", "revision_no", name="uq_finding_revision_number"
        ),
    )
    op.create_index(
        "uq_finding_active_revision",
        "finding_revisions",
        ["state_id", "logical_finding_id"],
        unique=True,
        postgresql_where=sa.text("NOT is_superseded"),
    )
    op.create_table(
        "finding_impact_assessments",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("assessment_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("ruleset_version", sa.Text(), nullable=False),
        sa.Column("system_classification", sa.Text(), nullable=False),
        sa.Column("high_impact_origin", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("trigger_hits", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("threshold_results", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("engineer_recommended_classification", sa.Text(), nullable=True),
        sa.Column("engineer_reason", sa.Text(), nullable=True),
        sa.Column("lead_confirmed_classification", sa.Text(), nullable=True),
        sa.Column("lead_override_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(engineer_recommended_classification IS NULL AND engineer_reason IS NULL) OR "
            "(engineer_recommended_classification IS NOT NULL AND "
            "engineer_recommended_classification IN ('routine', 'high_impact', "
            "'needs_assessment') AND engineer_reason IS NOT NULL AND engineer_reason ~ "
            "'[^[:space:]]')",
            name=op.f("ck_finding_impact_assessments_engineer_recommendation"),
        ),
        sa.CheckConstraint(
            "(lead_confirmed_classification IS NULL AND lead_override_reason IS NULL) OR "
            "(lead_confirmed_classification IS NOT NULL AND lead_confirmed_classification IN "
            "('routine', 'high_impact', 'needs_assessment') AND (lead_confirmed_classification = "
            "system_classification OR (lead_override_reason IS NOT NULL AND lead_override_reason "
            "~ '[^[:space:]]')))",
            name=op.f("ck_finding_impact_assessments_lead_confirmation"),
        ),
        sa.CheckConstraint(
            "ruleset_version ~ '[^[:space:]]'",
            name=op.f("ck_finding_impact_assessments_ruleset_version"),
        ),
        sa.CheckConstraint(
            "system_classification <> 'high_impact' OR high_impact_origin",
            name=op.f("ck_finding_impact_assessments_high_impact"),
        ),
        sa.CheckConstraint(
            "system_classification IN ('routine', 'high_impact', 'needs_assessment')",
            name=op.f("ck_finding_impact_assessments_system_classification"),
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            name=op.f("fk_finding_impact_assessments_state_id_finding_revisions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "state_id", "assessment_id", name=op.f("pk_finding_impact_assessments")
        ),
        sa.UniqueConstraint("state_id", "revision_id", name="uq_finding_impact_revision"),
    )
    op.create_table(
        "finding_review_events",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("logical_finding_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("new_revision_id", sa.Uuid(), nullable=True),
        sa.Column("visitor_context_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("prior_review_status", sa.Text(), nullable=False),
        sa.Column("new_review_status", sa.Text(), nullable=False),
        sa.Column("prior_superseded", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("new_superseded", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "impact_snapshot",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("bulk_batch_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_digest", sa.String(length=64), nullable=True),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(idempotency_key IS NULL AND request_digest IS NULL) OR (idempotency_key IS NOT NULL "
            "AND idempotency_key ~ '[^[:space:]]' AND request_digest IS NOT NULL AND "
            "request_digest ~ '^[0-9a-f]{64}$')",
            name=op.f("ck_finding_review_events_idempotency"),
        ),
        sa.CheckConstraint(
            "prior_review_status IN ('awaiting_engineer_review', 'needs_further_investigation', "
            "'validation_rejected', 'awaiting_lead_review', 'returned_for_correction', "
            "'approved', 'permanently_rejected') AND new_review_status IN "
            "('awaiting_engineer_review', 'needs_further_investigation', 'validation_rejected', "
            "'awaiting_lead_review', 'returned_for_correction', 'approved', "
            "'permanently_rejected')",
            name=op.f("ck_finding_review_events_review_status"),
        ),
        sa.CheckConstraint(
            "draft_version > 0", name=op.f("ck_finding_review_events_draft_version")
        ),
        sa.ForeignKeyConstraint(
            ["actor_id", "actor_role"],
            ["workspace_actors.actor_id", "workspace_actors.role"],
            name="fk_finding_event_actor_role",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "new_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name="fk_finding_event_new_revision",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name=op.f("fk_finding_review_events_state_id_finding_revisions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "visitor_context_id"],
            [
                "logical_findings.state_id",
                "logical_findings.logical_finding_id",
                "logical_findings.visitor_context_id",
            ],
            name=op.f("fk_finding_review_events_state_id_logical_findings"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["visitor_context_id", "actor_id"],
            ["workspace_actors.visitor_context_id", "workspace_actors.actor_id"],
            name=op.f("fk_finding_review_events_visitor_context_id_workspace_actors"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("state_id", "event_id", name=op.f("pk_finding_review_events")),
        sa.UniqueConstraint(
            "state_id",
            "logical_finding_id",
            "actor_id",
            "idempotency_key",
            name="uq_finding_event_idempotency",
        ),
        sa.UniqueConstraint("state_id", "draft_version", name="uq_finding_event_version"),
    )
    op.create_table(
        "finding_revision_citations",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("citation_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=True),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("evidence_record_id", sa.Text(), nullable=False),
        sa.Column("pointer", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("copied_from_citation_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "role IN ('supports','contradicts','context')",
            name=op.f("ck_finding_revision_citations_role"),
        ),
        sa.CheckConstraint(
            "length(pointer) BETWEEN 1 AND 256", name=op.f("ck_finding_revision_citations_pointer")
        ),
        sa.CheckConstraint("ordinal >= 0", name=op.f("ck_finding_revision_citations_ordinal")),
        sa.ForeignKeyConstraint(
            ["state_id", "copied_from_citation_id"],
            ["evidence_citations.state_id", "evidence_citations.citation_id"],
            name=op.f("fk_finding_revision_citations_state_id_evidence_citations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "evidence_record_id", "source_key"],
            [
                "evidence_records.state_id",
                "evidence_records.evidence_record_id",
                "evidence_records.source_key",
            ],
            name=op.f("fk_finding_revision_citations_state_id_evidence_records"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "request_id", "source_key", "evidence_record_id"],
            [
                "retrieval_result_records.state_id",
                "retrieval_result_records.request_id",
                "retrieval_result_records.source_key",
                "retrieval_result_records.evidence_record_id",
            ],
            name=op.f("fk_finding_revision_citations_state_id_retrieval_result_records"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            name=op.f("fk_finding_revision_citations_state_id_finding_revisions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "state_id", "citation_id", name=op.f("pk_finding_revision_citations")
        ),
        sa.UniqueConstraint(
            "state_id", "revision_id", "ordinal", name="uq_revision_citation_ordinal"
        ),
    )
    op.create_table(
        "finding_revision_result_refs",
        sa.Column("state_id", sa.Uuid(), nullable=False),
        sa.Column("result_ref_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("statement_kind", sa.Text(), nullable=False),
        sa.Column("statement_index", sa.Integer(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "statement_kind IN ('rationale','limitations')",
            name=op.f("ck_finding_revision_result_refs_statement_kind"),
        ),
        sa.CheckConstraint(
            "statement_index >= 0", name=op.f("ck_finding_revision_result_refs_statement_index")
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "request_id", "source_key"],
            [
                "retrieval_results.state_id",
                "retrieval_results.request_id",
                "retrieval_results.source_key",
            ],
            name=op.f("fk_finding_revision_result_refs_state_id_retrieval_results"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            name=op.f("fk_finding_revision_result_refs_state_id_finding_revisions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "state_id", "result_ref_id", name=op.f("pk_finding_revision_result_refs")
        ),
        sa.UniqueConstraint(
            "state_id",
            "revision_id",
            "statement_kind",
            "statement_index",
            "request_id",
            "source_key",
            name="uq_revision_result_statement",
        ),
    )
    op.create_foreign_key(
        "fk_generation_followup_finding",
        "ai_generation_requests",
        "logical_findings",
        ["state_id", "thread_kind", "case_id", "follow_up_of_logical_finding_id"],
        ["state_id", "thread_kind", "case_id", "logical_finding_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_logical_finding_current_revision",
        "logical_findings",
        "finding_revisions",
        ["state_id", "logical_finding_id", "current_revision_id"],
        ["state_id", "logical_finding_id", "revision_id"],
        initially="DEFERRED",
        deferrable=True,
    )
    install_review_guards()
    install_followup_guard()
    install_provenance_guards()
    install_initial_revision_copy()


def set_completed_index(predicate: str) -> None:
    op.drop_index("uq_ai_generation_completed_scope", table_name="ai_generation_requests")
    op.create_index(
        "uq_ai_generation_completed_scope",
        "ai_generation_requests",
        ["state_id", "thread_kind", "case_id"],
        unique=True,
        postgresql_where=sa.text(predicate),
    )


def downgrade() -> None:
    # Take the DDL locks before inspecting data so a concurrent write cannot pass the guard.
    op.execute("LOCK TABLE investigations, ai_generation_requests IN ACCESS EXCLUSIVE MODE")
    op.execute(f"LOCK TABLE {', '.join(PROVENANCE_TABLES)} IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        LOCK TABLE logical_findings, finding_revisions, finding_revision_citations,
            finding_revision_result_refs, finding_impact_assessments, finding_review_events
        IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM finding_review_events)
                OR EXISTS (SELECT 1 FROM finding_impact_assessments)
                OR EXISTS (SELECT 1 FROM logical_findings
                           WHERE origin_finding_id IS NULL OR is_permanently_rejected)
                OR EXISTS (SELECT 1 FROM finding_revisions WHERE source <> 'ai')
                OR EXISTS (SELECT 1 FROM ai_generation_requests WHERE generation_kind = 'followup')
            THEN
                RAISE EXCEPTION 'Cannot downgrade finding review with non-regenerable review data'
                    USING HINT =
                        'Keep 0007 and apply a forward fix or restore a pre-upgrade backup.';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TRIGGER guard_initial_generation_completion ON ai_generation_requests")
    op.execute("DROP TRIGGER seed_initial_finding_reviews ON ai_generation_requests")
    op.execute("DROP TRIGGER guard_finding_followup_generation ON ai_generation_requests")
    op.execute("DROP TRIGGER freeze_completed_generation ON ai_generation_requests")
    for table in AI_ORIGIN_PARENTS:
        op.execute(f"DROP TRIGGER guard_ai_origin ON {table}")
    for table in PROVENANCE_TABLES:
        op.execute(f"DROP TRIGGER freeze_review_provenance ON {table}")
        op.execute(f"DROP TRIGGER retain_review_provenance ON {table}")
    op.execute("DROP FUNCTION review_guard_followup_generation()")
    op.execute("DROP FUNCTION review_seed_on_generation_completion()")
    op.execute("DROP FUNCTION review_seed_initial_revisions(uuid, uuid)")
    op.execute("DROP FUNCTION review_project_ai_statements(uuid, uuid, jsonb)")
    op.execute("DROP FUNCTION review_guard_initial_completion()")
    op.drop_constraint(
        "fk_generation_followup_finding", "ai_generation_requests", type_="foreignkey"
    )
    set_completed_index("status = 'completed'")
    op.drop_constraint(
        op.f("ck_ai_generation_requests_generation_kind"), "ai_generation_requests", type_="check"
    )
    op.drop_column("ai_generation_requests", "follow_up_of_logical_finding_id")
    op.drop_column("ai_generation_requests", "generation_kind")
    op.drop_constraint(
        "fk_logical_finding_current_revision", "logical_findings", type_="foreignkey"
    )
    op.drop_table("finding_revision_result_refs")
    op.drop_table("finding_revision_citations")
    op.drop_table("finding_review_events")
    op.drop_table("finding_impact_assessments")
    op.drop_table("finding_revisions")
    op.drop_table("logical_findings")
    op.drop_constraint("uq_investigation_workspace", "investigations", type_="unique")
    for function in (
        "review_apply_event",
        "review_prepare_event",
        "review_check_event_successor",
        "review_guard_revision",
        "review_check_embedded_references",
        "review_require_sealed_revision",
        "review_guard_evidence",
        "review_pointer_exists(jsonb, text)",
        "review_guard_logical_finding",
        "review_reject_mutation",
        "review_guard_impact",
        "review_freeze_completed_generation",
        "review_freeze_provenance",
        "review_guard_ai_origin",
    ):
        signature = function if "(" in function else f"{function}()"
        op.execute(f"DROP FUNCTION {signature}")


def install_review_guards() -> None:
    # Trigger queries use the schema being migrated even with schema-qualified ORM access.
    op.execute("""
        CREATE FUNCTION review_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            RAISE EXCEPTION USING MESSAGE = 'Records in ' || TG_TABLE_NAME || ' are retained',
                ERRCODE = '23514';
        END;
        $$
    """)
    for table in (
        "finding_review_events",
        "logical_findings",
        "finding_revisions",
        "finding_revision_citations",
        "finding_revision_result_refs",
        "finding_impact_assessments",
    ):
        op.execute(
            f"CREATE TRIGGER retain_rows BEFORE DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION review_reject_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER retain_table BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION review_reject_mutation()"
        )
    op.execute("""
        CREATE TRIGGER immutable_review_events BEFORE UPDATE ON finding_review_events
        FOR EACH ROW EXECUTE FUNCTION review_reject_mutation()
    """)
    op.execute("""
        CREATE FUNCTION review_guard_logical_finding()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.is_permanently_rejected THEN
                    RAISE EXCEPTION 'New logical finding cannot be rejected'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF (to_jsonb(OLD) - ARRAY['current_revision_id', 'is_permanently_rejected'])
                IS DISTINCT FROM
                (to_jsonb(NEW) - ARRAY['current_revision_id', 'is_permanently_rejected'])
                OR NOT EXISTS (
                    SELECT 1 FROM finding_review_events e JOIN working_drafts d
                        ON d.state_id = e.state_id AND d.draft_version + 1 = e.draft_version
                    WHERE e.state_id = OLD.state_id
                      AND e.logical_finding_id = OLD.logical_finding_id
                      AND e.revision_id = OLD.current_revision_id
                      AND COALESCE(e.new_revision_id, e.revision_id) = NEW.current_revision_id
                      AND (e.new_review_status = 'permanently_rejected')
                          = NEW.is_permanently_rejected
                ) THEN
                RAISE EXCEPTION 'Logical finding requires a review event' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_logical_finding BEFORE INSERT OR UPDATE ON logical_findings
        FOR EACH ROW EXECUTE FUNCTION review_guard_logical_finding()
    """)
    op.execute("""
        CREATE FUNCTION review_guard_revision()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE logical record;
        DECLARE parent record;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(OLD) - ARRAY['review_status', 'is_superseded', 'superseded_at',
                                          'superseded_by_revision_id', 'is_sealed'])
                   IS DISTINCT FROM
                   (to_jsonb(NEW) - ARRAY['review_status', 'is_superseded', 'superseded_at',
                                          'superseded_by_revision_id', 'is_sealed'])
                   OR (OLD.is_sealed AND NOT NEW.is_sealed) THEN
                    RAISE EXCEPTION 'Revision content is immutable' USING ERRCODE = '23514';
                END IF;
                IF (OLD.review_status, OLD.is_superseded, OLD.superseded_at,
                     OLD.superseded_by_revision_id) IS DISTINCT FROM
                    (NEW.review_status, NEW.is_superseded, NEW.superseded_at,
                     NEW.superseded_by_revision_id) AND NOT EXISTS (
                    SELECT 1 FROM finding_review_events e JOIN working_drafts d
                        ON d.state_id = e.state_id AND d.draft_version + 1 = e.draft_version
                    WHERE e.state_id = OLD.state_id AND e.revision_id = OLD.revision_id
                      AND e.prior_review_status = OLD.review_status
                      AND e.new_review_status = NEW.review_status
                      AND e.prior_superseded = OLD.is_superseded
                      AND e.new_superseded = NEW.is_superseded
                      AND e.new_revision_id IS NOT DISTINCT FROM NEW.superseded_by_revision_id
                      AND (CASE WHEN e.new_superseded THEN e.created_at END)
                          IS NOT DISTINCT FROM NEW.superseded_at
                ) THEN
                    RAISE EXCEPTION 'Revision state requires a review event'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;

            SELECT * INTO logical FROM logical_findings
            WHERE state_id = NEW.state_id AND logical_finding_id = NEW.logical_finding_id;
            IF NOT FOUND OR logical.is_permanently_rejected
               OR logical.current_revision_id <> NEW.revision_id OR NEW.is_superseded
               OR NEW.is_sealed OR NEW.review_status <> 'awaiting_engineer_review' THEN
                RAISE EXCEPTION 'Revision must start as the current Engineer draft'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.source = 'ai' THEN
                IF NOT EXISTS (
                    SELECT 1 FROM findings f
                    JOIN ai_proposals p ON p.state_id = f.state_id
                        AND p.proposal_id = f.current_proposal_id AND p.finding_id = f.finding_id
                    JOIN ai_generation_requests g ON g.state_id = f.state_id
                        AND g.generation_id = f.generation_id
                    WHERE f.state_id = NEW.state_id AND f.finding_id = logical.origin_finding_id
                      AND f.logical_finding_ref = logical.logical_finding_ref
                      AND g.thread_kind = logical.thread_kind AND g.case_id = logical.case_id
                      AND g.status = 'completed' AND g.generation_kind = 'initial'
                      AND p.proposal_id = NEW.origin_proposal_id
                      AND p.generation_id = NEW.origin_generation_id
                      AND p.evidence_request_id = NEW.origin_evidence_request_id
                      AND (f.claim, f.kind, p.proposed_status, p.rationale, p.limitations,
                           p.next_questions, p.generated_at) =
                          (NEW.claim, NEW.kind, NEW.proposed_status, NEW.rationale, NEW.limitations,
                           NEW.next_questions, NEW.created_at)
                    FOR SHARE OF f, p
                ) THEN
                    RAISE EXCEPTION 'Initial revision must match its Task 5A origin'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                SELECT * INTO parent FROM finding_revisions
                WHERE state_id = NEW.state_id AND revision_id = NEW.parent_revision_id;
                IF NOT FOUND OR parent.logical_finding_id <> NEW.logical_finding_id
                   OR parent.revision_no + 1 <> NEW.revision_no OR NOT parent.is_superseded
                   OR parent.superseded_by_revision_id <> NEW.revision_id
                   OR NOT EXISTS (
                       SELECT 1 FROM finding_review_events e
                       WHERE e.state_id = NEW.state_id AND e.revision_id = parent.revision_id
                         AND e.new_revision_id = NEW.revision_id AND e.reason = NEW.change_reason
                         AND e.actor_id = NEW.created_by_actor_id AND e.created_at = NEW.created_at
                         AND e.event_type = CASE WHEN NEW.source = 'ai_followup'
                             THEN 'publish_followup' ELSE 'propose_correction' END
                   ) THEN
                    RAISE EXCEPTION 'Revision must follow its audited predecessor'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.source = 'ai_followup' AND NOT EXISTS (
                    SELECT 1 FROM ai_generation_requests g
                    WHERE g.state_id = NEW.state_id AND g.generation_id = NEW.origin_generation_id
                      AND g.generation_kind = 'followup' AND g.status = 'completed'
                      AND g.follow_up_of_logical_finding_id = NEW.logical_finding_id
                      AND (NEW.origin_proposal_id IS NULL OR EXISTS (
                          SELECT 1 FROM ai_proposals p WHERE p.state_id = NEW.state_id
                            AND p.proposal_id = NEW.origin_proposal_id
                            AND p.generation_id = NEW.origin_generation_id
                          FOR SHARE
                      ))
                ) THEN
                    RAISE EXCEPTION 'Follow-up must reference its completed targeted generation'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_finding_revision BEFORE INSERT OR UPDATE ON finding_revisions
        FOR EACH ROW EXECUTE FUNCTION review_guard_revision()
    """)
    op.execute("""
        CREATE FUNCTION review_require_sealed_revision()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM finding_revisions r
                WHERE r.state_id = NEW.state_id AND r.revision_id = NEW.revision_id AND r.is_sealed
            ) THEN
                RAISE EXCEPTION 'Revision evidence must be sealed before commit'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_sealed_finding_revision AFTER INSERT ON finding_revisions
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION review_require_sealed_revision()
    """)
    install_statement_reference_guard()
    op.execute("""
        CREATE FUNCTION review_pointer_exists(document jsonb, pointer text)
        RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE segment text;
        BEGIN
            IF pointer !~ '^/(payload|timestamps)/' OR pointer ~ '~($|[^01])' THEN
                RETURN false;
            END IF;
            FOREACH segment IN ARRAY string_to_array(substring(pointer FROM 2), '/') LOOP
                segment := replace(replace(segment, '~1', '/'), '~0', '~');
                IF jsonb_typeof(document) = 'object' THEN
                    document := document -> segment;
                ELSIF jsonb_typeof(document) = 'array' AND segment ~ '^(0|[1-9][0-9]*)$' THEN
                    IF segment::numeric >= jsonb_array_length(document) THEN
                        RETURN false;
                    END IF;
                    document := document -> segment::integer;
                ELSE
                    RETURN false;
                END IF;
                IF document IS NULL THEN
                    RETURN false;
                END IF;
            END LOOP;
            RETURN true;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION review_guard_evidence()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE revision record;
        DECLARE logical record;
        DECLARE document jsonb;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                RAISE EXCEPTION 'Revision evidence is immutable' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO revision FROM finding_revisions
            WHERE state_id = NEW.state_id AND revision_id = NEW.revision_id FOR UPDATE;
            IF NOT FOUND OR revision.is_sealed THEN
                RAISE EXCEPTION 'Revision evidence is sealed' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO logical FROM logical_findings
            WHERE state_id = revision.state_id AND logical_finding_id = revision.logical_finding_id;
            IF NEW.request_id IS NOT NULL THEN
                PERFORM 1 FROM evidence_requests q JOIN retrieval_results r USING (state_id)
                WHERE q.state_id = NEW.state_id AND q.request_id = NEW.request_id
                  AND q.thread_kind = logical.thread_kind AND q.case_id = logical.case_id
                  AND q.status IN ('completed', 'partial')
                  AND r.request_id = q.request_id AND r.source_key = NEW.source_key
                FOR SHARE OF q, r;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Revision evidence is outside the finding case request'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            IF TG_TABLE_NAME = 'finding_revision_citations' THEN
                SELECT jsonb_build_object('payload', e.payload, 'timestamps', e.timestamps)
                INTO document FROM evidence_records e JOIN case_evidence_links c
                    USING (state_id, evidence_record_id)
                WHERE e.state_id = NEW.state_id AND e.evidence_record_id = NEW.evidence_record_id
                  AND e.source_key = NEW.source_key AND c.case_id = logical.case_id
                FOR SHARE OF e, c;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Citation record is outside the finding case'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT review_pointer_exists(document, NEW.pointer) THEN
                    RAISE EXCEPTION 'Revision citation pointer does not resolve'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.request_id IS NOT NULL THEN
                    PERFORM 1 FROM retrieval_result_records m
                    WHERE m.state_id = NEW.state_id AND m.request_id = NEW.request_id
                      AND m.source_key = NEW.source_key
                      AND m.evidence_record_id = NEW.evidence_record_id
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Citation record was not returned by its evidence request'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                IF NEW.copied_from_citation_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM evidence_citations c
                    WHERE c.state_id = NEW.state_id AND c.citation_id = NEW.copied_from_citation_id
                      AND (c.request_id, c.source_key, c.evidence_record_id, c.pointer, c.role,
                           c.explanation) =
                          (NEW.request_id, NEW.source_key, NEW.evidence_record_id, NEW.pointer,
                           NEW.role, NEW.explanation)
                      AND (revision.source <> 'ai' OR c.proposal_id = revision.origin_proposal_id)
                    FOR SHARE
                ) THEN
                    RAISE EXCEPTION 'Citation does not match its origin' USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.statement_index >= jsonb_array_length(
                CASE WHEN NEW.statement_kind = 'rationale' THEN revision.rationale
                     ELSE revision.limitations END
            ) THEN
                RAISE EXCEPTION 'Result reference must identify an existing statement'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    for table in ("finding_revision_citations", "finding_revision_result_refs"):
        op.execute(
            f"CREATE TRIGGER guard_revision_evidence BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION review_guard_evidence()"
        )
    op.execute("""
        CREATE FUNCTION review_guard_impact()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            PERFORM 1 FROM finding_revisions
            WHERE state_id = NEW.state_id AND revision_id = NEW.revision_id
              AND NOT is_superseded AND review_status NOT IN ('approved', 'permanently_rejected')
            FOR UPDATE;
            IF NOT FOUND OR (TG_OP = 'UPDATE' AND
                ((OLD.state_id, OLD.assessment_id, OLD.revision_id) IS DISTINCT FROM
                 (NEW.state_id, NEW.assessment_id, NEW.revision_id)
                 OR (OLD.high_impact_origin AND NOT NEW.high_impact_origin))) THEN
                RAISE EXCEPTION 'Cannot rewrite impact history or clear high impact origin'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_finding_impact BEFORE INSERT OR UPDATE ON finding_impact_assessments
        FOR EACH ROW EXECUTE FUNCTION review_guard_impact()
    """)
    install_event_guards()


def install_statement_reference_guard() -> None:
    # Both publication and the legacy copy populate child rows before flipping is_sealed.
    op.execute("""
        CREATE FUNCTION review_check_embedded_references()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE entry record;
        DECLARE ref record;
        DECLARE ref_id uuid;
        DECLARE result_explanation text;
        DECLARE location text;
        BEGIN
            IF EXISTS (
                SELECT 1 FROM jsonb_array_elements(NEW.next_questions) AS question(value)
                WHERE jsonb_typeof(question.value) <> 'string'
            ) THEN
                RAISE EXCEPTION 'Revision next questions must contain only text'
                    USING ERRCODE = '23514',
                        DETAIL = 'state_id=' || NEW.state_id || ', revision_id=' || NEW.revision_id;
            END IF;

            FOR entry IN
                SELECT group_content.kind, s.value AS statement, s.ordinality - 1 AS position
                FROM (VALUES ('rationale', NEW.rationale), ('limitations', NEW.limitations))
                    AS group_content(kind, content)
                CROSS JOIN LATERAL jsonb_array_elements(group_content.content)
                    WITH ORDINALITY AS s(value, ordinality)
            LOOP
                location := 'state_id=' || NEW.state_id || ', revision_id=' || NEW.revision_id
                    || ', statement=' || entry.kind || '[' || entry.position || ']';
                IF jsonb_typeof(entry.statement) <> 'object'
                    OR jsonb_typeof(entry.statement -> 'text') IS DISTINCT FROM 'string'
                    OR jsonb_typeof(entry.statement -> 'kind') IS DISTINCT FROM 'string'
                    OR jsonb_typeof(entry.statement -> 'citation_ids') IS DISTINCT FROM 'array'
                    OR jsonb_typeof(entry.statement -> 'result_ref_ids') IS DISTINCT FROM 'array'
                    OR entry.statement - ARRAY['text', 'kind', 'citation_ids', 'result_ref_ids']
                        <> '{}'::jsonb
                THEN
                    RAISE EXCEPTION 'Invalid revision statement reference structure'
                        USING ERRCODE = '23514', DETAIL = location;
                END IF;
                IF entry.statement ->> 'kind' = 'evidence_statement'
                    AND jsonb_array_length(entry.statement -> 'citation_ids') = 0
                    AND jsonb_array_length(entry.statement -> 'result_ref_ids') = 0
                THEN
                    RAISE EXCEPTION 'Evidence statement requires a revision reference'
                        USING ERRCODE = '23514', DETAIL = location;
                END IF;

                FOR ref IN
                    SELECT field.key, id.value FROM (VALUES ('citation_ids'), ('result_ref_ids'))
                        AS field(key)
                    CROSS JOIN LATERAL jsonb_array_elements(entry.statement -> field.key)
                        AS id(value)
                LOOP
                    IF jsonb_typeof(ref.value) <> 'string'
                        OR (ref.value #>> '{}') !~*
                            '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
                    THEN
                        RAISE EXCEPTION 'Embedded revision reference must be a UUID'
                            USING ERRCODE = '23514', DETAIL = location || ', field=' || ref.key;
                    END IF;
                    ref_id := (ref.value #>> '{}')::uuid;
                    IF ref.key = 'citation_ids' AND NOT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = NEW.state_id AND c.citation_id = ref_id
                          AND c.revision_id = NEW.revision_id
                    ) THEN
                        RAISE EXCEPTION 'Embedded citation does not belong to this revision'
                            USING ERRCODE = '23514',
                                  DETAIL = location || ', citation_id=' || ref_id;
                    ELSIF ref.key = 'result_ref_ids' THEN
                        SELECT r.explanation INTO result_explanation
                        FROM finding_revision_result_refs r
                        WHERE r.state_id = NEW.state_id AND r.result_ref_id = ref_id
                          AND r.revision_id = NEW.revision_id AND r.statement_kind = entry.kind
                          AND r.statement_index = entry.position;
                        IF NOT FOUND THEN
                            RAISE EXCEPTION USING ERRCODE = '23514',
                                MESSAGE =
                                    'Embedded result reference does not belong to this statement',
                                DETAIL = location || ', result_ref_id=' || ref_id;
                        END IF;
                        -- Task 5A copies the validated statement text verbatim into each ref.
                        IF NEW.source = 'ai' AND result_explanation COLLATE "C"
                            IS DISTINCT FROM (entry.statement ->> 'text') COLLATE "C"
                        THEN
                            RAISE EXCEPTION USING ERRCODE = '23514',
                                MESSAGE =
                                    'Result reference explanation differs from statement text',
                                DETAIL = location || ', result_ref_id=' || ref_id;
                        END IF;
                    END IF;
                END LOOP;
            END LOOP;

            -- An UPDATE creates a new MVCC row version even with the same field value.
            -- Provenance writers lock this row before checking whether a reference exists.
            UPDATE investigation_states SET incident_context = incident_context
            WHERE state_id = NEW.state_id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER check_revision_statement_references BEFORE UPDATE OF is_sealed
        ON finding_revisions FOR EACH ROW WHEN (NOT OLD.is_sealed AND NEW.is_sealed)
        EXECUTE FUNCTION review_check_embedded_references()
    """)


def install_event_guards() -> None:
    op.execute("""
        CREATE FUNCTION review_prepare_event()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE logical record;
        DECLARE revision record;
        DECLARE current_version integer;
        DECLARE expected_role text;
        DECLARE target_status text;
        DECLARE reason_required boolean;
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
                    ARRAY['awaiting_engineer_review']),
                ('reject_validation', 'engineer', 'validation_rejected', true,
                    ARRAY['awaiting_engineer_review']),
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
            IF NEW.new_revision_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM finding_revisions r
                WHERE r.state_id = NEW.state_id AND r.revision_id = NEW.new_revision_id
            ) THEN
                RAISE EXCEPTION 'Correction successor must be a new revision'
                    USING ERRCODE = '23514';
            END IF;

            SELECT to_jsonb(a) INTO NEW.impact_snapshot FROM finding_impact_assessments a
            WHERE a.state_id = NEW.state_id AND a.revision_id = NEW.revision_id;
            IF NEW.event_type = 'approve' THEN
                IF NEW.actor_id = revision.created_by_actor_id OR NOT EXISTS (
                    SELECT 1 FROM finding_review_events e
                    WHERE e.state_id = NEW.state_id AND e.revision_id = NEW.revision_id
                      AND e.event_type = 'validate' AND e.actor_id <> NEW.actor_id
                ) THEN
                    RAISE EXCEPTION 'Approval requires independent Engineer validation'
                        USING ERRCODE = '23514';
                END IF;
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
    op.execute("""
        CREATE TRIGGER prepare_finding_review_event BEFORE INSERT ON finding_review_events
        FOR EACH ROW EXECUTE FUNCTION review_prepare_event()
    """)
    op.execute("""
        CREATE FUNCTION review_apply_event()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            UPDATE finding_revisions
            SET review_status = NEW.new_review_status,
                is_superseded = NEW.new_superseded,
                superseded_at = CASE WHEN NEW.new_superseded THEN NEW.created_at END,
                superseded_by_revision_id = NEW.new_revision_id
            WHERE state_id = NEW.state_id AND revision_id = NEW.revision_id;

            UPDATE logical_findings
            SET current_revision_id = COALESCE(NEW.new_revision_id, NEW.revision_id),
                is_permanently_rejected = NEW.new_review_status = 'permanently_rejected'
            WHERE state_id = NEW.state_id AND logical_finding_id = NEW.logical_finding_id;

            UPDATE working_drafts
            SET draft_version = NEW.draft_version, has_unversioned_changes = true,
                persisted_at = GREATEST(persisted_at, NEW.created_at)
            WHERE state_id = NEW.state_id;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER apply_finding_review_event AFTER INSERT ON finding_review_events
        FOR EACH ROW EXECUTE FUNCTION review_apply_event()
    """)
    # Each later audit event has its own deferred check, ending at the active revision.
    op.execute("""
        CREATE FUNCTION review_check_event_successor()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM finding_revisions predecessor
                JOIN finding_revisions successor
                  ON successor.state_id = predecessor.state_id
                 AND successor.logical_finding_id = predecessor.logical_finding_id
                 AND successor.parent_revision_id = predecessor.revision_id
                 AND successor.revision_no = predecessor.revision_no + 1
                JOIN logical_findings l
                  ON l.state_id = successor.state_id
                 AND l.logical_finding_id = successor.logical_finding_id
                WHERE predecessor.state_id = NEW.state_id
                  AND predecessor.logical_finding_id = NEW.logical_finding_id
                  AND predecessor.revision_id = NEW.revision_id AND predecessor.is_superseded
                  AND predecessor.superseded_by_revision_id = NEW.new_revision_id
                  AND successor.revision_id = NEW.new_revision_id
                  AND successor.is_sealed
                  AND (
                      (NOT successor.is_superseded
                          AND l.current_revision_id = successor.revision_id)
                      OR (successor.is_superseded AND EXISTS (
                          SELECT 1 FROM finding_review_events later
                          WHERE later.state_id = successor.state_id
                            AND later.logical_finding_id = successor.logical_finding_id
                            AND later.revision_id = successor.revision_id
                            AND later.new_revision_id = successor.superseded_by_revision_id
                            AND later.draft_version > NEW.draft_version
                      ))
                  )
            ) THEN
                RAISE EXCEPTION 'Correction requires its sealed successor in the active lineage'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER check_finding_event_successor
        AFTER INSERT ON finding_review_events DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.new_revision_id IS NOT NULL)
        EXECUTE FUNCTION review_check_event_successor()
    """)


def install_followup_guard() -> None:
    op.execute("""
        CREATE FUNCTION review_guard_followup_generation()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (OLD.generation_kind, OLD.follow_up_of_logical_finding_id) IS DISTINCT FROM
                   (NEW.generation_kind, NEW.follow_up_of_logical_finding_id) THEN
                    RAISE EXCEPTION 'Generation scope is immutable' USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.generation_kind = 'followup' THEN
                PERFORM 1 FROM logical_findings l JOIN finding_revisions r
                    ON r.state_id = l.state_id AND r.revision_id = l.current_revision_id
                WHERE l.state_id = NEW.state_id AND l.thread_kind = NEW.thread_kind
                  AND l.case_id = NEW.case_id
                  AND l.logical_finding_id = NEW.follow_up_of_logical_finding_id
                  AND NOT l.is_permanently_rejected AND NOT r.is_superseded AND r.is_sealed
                  AND r.review_status IN ('needs_further_investigation', 'returned_for_correction')
                FOR UPDATE OF r;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Follow-up requires an eligible current revision'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_finding_followup_generation
        BEFORE INSERT OR UPDATE OF generation_kind, follow_up_of_logical_finding_id
        ON ai_generation_requests FOR EACH ROW EXECUTE FUNCTION review_guard_followup_generation()
    """)


def install_provenance_guards() -> None:
    op.execute("""
        CREATE FUNCTION review_freeze_completed_generation()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF OLD.status = 'completed' THEN
                RAISE EXCEPTION 'Completed AI generation provenance is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER freeze_completed_generation AFTER UPDATE OR DELETE ON ai_generation_requests
        FOR EACH ROW EXECUTE FUNCTION review_freeze_completed_generation()
    """)
    op.execute("""
        CREATE FUNCTION review_guard_ai_origin()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE origin_generation uuid;
        DECLARE generation_status text;
        DECLARE parent_key text;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                FOREACH parent_key IN ARRAY TG_ARGV LOOP
                    IF (to_jsonb(OLD) -> parent_key) IS DISTINCT FROM
                       (to_jsonb(NEW) -> parent_key) THEN
                        RAISE EXCEPTION 'AI origin parent keys are immutable'
                            USING ERRCODE = '23514', TABLE = TG_TABLE_NAME, COLUMN = parent_key;
                    END IF;
                END LOOP;
                RETURN NEW;
            END IF;

            IF TG_TABLE_NAME IN ('findings', 'ai_proposals') THEN
                origin_generation := NEW.generation_id;
            ELSIF TG_TABLE_NAME = 'finding_cases' THEN
                SELECT generation_id INTO origin_generation FROM findings
                WHERE state_id = NEW.state_id AND finding_id = NEW.finding_id;
            ELSE
                SELECT generation_id INTO origin_generation FROM ai_proposals
                WHERE state_id = NEW.state_id AND proposal_id = NEW.proposal_id;
            END IF;
            SELECT status INTO generation_status FROM ai_generation_requests
            WHERE state_id = NEW.state_id AND generation_id = origin_generation
            FOR SHARE;
            IF generation_status = 'completed' THEN
                RAISE EXCEPTION 'Completed AI generation provenance is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    for table, parent_keys in AI_ORIGIN_PARENTS.items():
        arguments = ", ".join(f"'{key}'" for key in ("state_id", *parent_keys))
        op.execute(f"""
            CREATE TRIGGER guard_ai_origin BEFORE INSERT OR UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION review_guard_ai_origin({arguments})
        """)
    op.execute("""
        CREATE FUNCTION review_freeze_provenance()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE retained boolean;
        BEGIN
            -- An older repeatable-read snapshot cannot lock a state changed by sealing.
            IF TG_TABLE_NAME IN ('finding_cases', 'assessment_result_refs') THEN
                -- Advance the row version so sealing from an older snapshot fails.
                UPDATE investigation_states SET incident_context = incident_context
                WHERE state_id = CASE WHEN TG_OP = 'INSERT' THEN NEW.state_id ELSE OLD.state_id END;
            ELSE
                PERFORM 1 FROM investigation_states WHERE state_id = OLD.state_id FOR SHARE;
            END IF;
            IF TG_OP = 'INSERT' THEN
                RETURN NULL;
            END IF;
            CASE TG_TABLE_NAME
                WHEN 'findings', 'finding_cases' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM logical_findings l
                        WHERE l.state_id = OLD.state_id AND l.origin_finding_id = OLD.finding_id
                    ) INTO retained;
                WHEN 'ai_proposals' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revisions r
                        WHERE r.state_id = OLD.state_id AND r.origin_proposal_id = OLD.proposal_id
                    ) INTO retained;
                WHEN 'evidence_citations' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = OLD.state_id
                          AND c.copied_from_citation_id = OLD.citation_id
                    ) INTO retained;
                WHEN 'assessment_result_refs' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_result_refs r
                        JOIN finding_revisions v USING (state_id, revision_id)
                        WHERE r.state_id = OLD.state_id AND r.result_ref_id = OLD.result_ref_id
                          AND v.source = 'ai' AND v.origin_proposal_id = OLD.proposal_id
                    ) INTO retained;
                WHEN 'evidence_records' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = OLD.state_id
                          AND c.evidence_record_id = OLD.evidence_record_id
                    ) INTO retained;
                WHEN 'case_evidence_links' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        JOIN finding_revisions r USING (state_id, revision_id)
                        JOIN logical_findings l USING (state_id, logical_finding_id)
                        WHERE c.state_id = OLD.state_id
                          AND c.evidence_record_id = OLD.evidence_record_id
                          AND l.case_id = OLD.case_id
                    ) INTO retained;
                WHEN 'retrieval_result_records' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = OLD.state_id AND c.request_id = OLD.request_id
                          AND c.source_key = OLD.source_key
                          AND c.evidence_record_id = OLD.evidence_record_id
                    ) INTO retained;
                WHEN 'retrieval_results' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = OLD.state_id AND c.request_id = OLD.request_id
                          AND c.source_key = OLD.source_key
                        UNION ALL
                        SELECT 1 FROM finding_revision_result_refs r
                        WHERE r.state_id = OLD.state_id AND r.request_id = OLD.request_id
                          AND r.source_key = OLD.source_key
                    ) INTO retained;
                WHEN 'evidence_requests' THEN
                    SELECT EXISTS (
                        SELECT 1 FROM finding_revision_citations c
                        WHERE c.state_id = OLD.state_id AND c.request_id = OLD.request_id
                        UNION ALL
                        SELECT 1 FROM finding_revision_result_refs r
                        WHERE r.state_id = OLD.state_id AND r.request_id = OLD.request_id
                        UNION ALL
                        SELECT 1 FROM finding_revisions v
                        WHERE v.state_id = OLD.state_id
                          AND v.origin_evidence_request_id = OLD.request_id
                    ) INTO retained;
            END CASE;
            IF retained THEN
                RAISE EXCEPTION 'Retained review provenance is immutable'
                    USING ERRCODE = '23514', TABLE = TG_TABLE_NAME;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    # The legacy foreign keys keep reporting their specific violations before these AFTER guards.
    for table in PROVENANCE_TABLES:
        events = (
            "INSERT OR UPDATE OR DELETE"
            if table in {"finding_cases", "assessment_result_refs"}
            else "UPDATE OR DELETE"
        )
        op.execute(f"""
            CREATE TRIGGER freeze_review_provenance AFTER {events} ON {table}
            FOR EACH ROW EXECUTE FUNCTION review_freeze_provenance()
        """)
        op.execute(f"""
            CREATE TRIGGER retain_review_provenance BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION review_reject_mutation()
        """)


def install_initial_revision_copy() -> None:
    op.execute("""
        CREATE FUNCTION review_guard_initial_completion()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NEW.generation_kind = 'initial' AND NEW.status = 'completed' THEN
                IF TG_OP = 'INSERT' OR OLD.status <> 'pending' THEN
                    RAISE EXCEPTION 'Initial generation must complete from pending'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_initial_generation_completion BEFORE INSERT OR UPDATE OF status
        ON ai_generation_requests FOR EACH ROW EXECUTE FUNCTION review_guard_initial_completion()
    """)

    # Convert revision-local references back to provider ordinals and source keys for comparison.
    op.execute("""
        CREATE FUNCTION review_project_ai_statements(
            p_state uuid, p_revision uuid, statements jsonb
        )
        RETURNS jsonb LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
            SELECT COALESCE(jsonb_agg(
                (s.value - ARRAY['citation_ids', 'result_ref_ids']) || jsonb_build_object(
                    'citation_indexes', COALESCE((
                        SELECT jsonb_agg(c.ordinal ORDER BY id.position)
                        FROM jsonb_array_elements_text(s.value -> 'citation_ids')
                            WITH ORDINALITY AS id(value, position)
                        JOIN finding_revision_citations c ON c.state_id = p_state
                            AND c.revision_id = p_revision AND c.citation_id = id.value::uuid
                    ), '[]'::jsonb),
                    'result_source_keys', COALESCE((
                        SELECT jsonb_agg(r.source_key ORDER BY id.position)
                        FROM jsonb_array_elements_text(s.value -> 'result_ref_ids')
                            WITH ORDINALITY AS id(value, position)
                        JOIN finding_revision_result_refs r ON r.state_id = p_state
                            AND r.revision_id = p_revision AND r.result_ref_id = id.value::uuid
                    ), '[]'::jsonb)
                )
                ORDER BY s.position
            ), '[]'::jsonb)
            FROM jsonb_array_elements(statements) WITH ORDINALITY AS s(value, position)
        $$
    """)

    # Reuse origin IDs across the separate tables. This preserves the statement JSON's
    # embedded citation and source-result IDs without parsing or rewriting any AI output.
    op.execute("""
        CREATE FUNCTION review_seed_initial_revisions(p_state uuid, p_generation uuid)
        RETURNS void LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE origin record;
        DECLARE invalid_finding uuid;
        DECLARE published_output jsonb;
        DECLARE published_findings jsonb;
        BEGIN
            SELECT normalized_output INTO published_output FROM ai_generation_requests
            WHERE state_id = p_state AND generation_id = p_generation
              AND status = 'completed' AND generation_kind = 'initial';
            IF NOT FOUND THEN
                RETURN;
            END IF;
            IF published_output ->> 'schema_version' IS DISTINCT FROM 'task5.v1'
                OR jsonb_typeof(published_output -> 'findings') IS DISTINCT FROM 'array'
            THEN
                RAISE EXCEPTION 'Invalid normalized output for initial generation'
                    USING ERRCODE = '23514', DETAIL = 'generation_id=' || p_generation;
            END IF;
            IF (CASE WHEN jsonb_array_length(published_output -> 'findings') = 0
                    THEN published_output ->> 'no_findings_reason'
                         IS DISTINCT FROM 'no_assessable_claims'
                    ELSE published_output -> 'no_findings_reason' IS DISTINCT FROM 'null'::jsonb
                END) THEN
                RAISE EXCEPTION 'Invalid empty-output reason for initial generation'
                    USING ERRCODE = '23514', DETAIL = 'generation_id=' || p_generation;
            END IF;
            IF jsonb_array_length(published_output -> 'findings') <> (
                SELECT count(*) FROM findings
                WHERE state_id = p_state AND generation_id = p_generation
            ) THEN
                RAISE EXCEPTION 'Initial generation publication is missing or has extra findings'
                    USING ERRCODE = '23514', DETAIL = 'generation_id=' || p_generation;
            END IF;

            SELECT f.finding_id INTO invalid_finding
            FROM findings f JOIN ai_generation_requests g USING (state_id, generation_id)
            LEFT JOIN ai_proposals p ON p.state_id = f.state_id
                AND p.proposal_id = f.current_proposal_id AND p.finding_id = f.finding_id
                AND p.generation_id = g.generation_id
                AND p.evidence_request_id = g.evidence_request_id
            WHERE f.state_id = p_state AND f.generation_id = p_generation
              AND g.status = 'completed' AND g.generation_kind = 'initial'
              AND (p.proposal_id IS NULL OR jsonb_typeof(p.rationale) <> 'array'
                   OR jsonb_typeof(p.limitations) <> 'array'
                   OR jsonb_typeof(p.next_questions) <> 'array')
            ORDER BY f.finding_id LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'Task 5A finding has missing or invalid origin proposal',
                    DETAIL = 'state_id=' || p_state || ', finding_id=' || invalid_finding,
                    ERRCODE = '23514';
            END IF;

            FOR origin IN
                SELECT f.*, p.proposal_id, p.evidence_request_id, p.proposed_status,
                       p.rationale, p.limitations, p.next_questions, p.generated_at,
                       g.case_id, s.investigation_id, i.visitor_context_id
                FROM ai_generation_requests g
                JOIN findings f USING (state_id, generation_id)
                JOIN ai_proposals p ON p.state_id = f.state_id
                    AND p.proposal_id = f.current_proposal_id AND p.finding_id = f.finding_id
                JOIN investigation_states s ON s.state_id = f.state_id
                JOIN investigations i ON i.investigation_id = s.investigation_id
                WHERE g.state_id = p_state AND g.generation_id = p_generation
                  AND g.status = 'completed' AND g.generation_kind = 'initial'
                  AND NOT EXISTS (
                      SELECT 1 FROM logical_findings l
                      WHERE l.state_id = f.state_id AND l.origin_finding_id = f.finding_id
                  )
            LOOP
                INSERT INTO logical_findings (
                    state_id, logical_finding_id, investigation_id, visitor_context_id,
                    thread_kind, case_id, logical_finding_ref, origin_finding_id,
                    current_revision_id
                ) VALUES (
                    origin.state_id, origin.finding_id, origin.investigation_id,
                    origin.visitor_context_id, origin.thread_kind, origin.case_id,
                    origin.logical_finding_ref, origin.finding_id, origin.proposal_id
                );

                INSERT INTO finding_revisions (
                    state_id, revision_id, logical_finding_id, visitor_context_id,
                    revision_no, source, origin_generation_id, origin_proposal_id,
                    origin_evidence_request_id, claim, kind, proposed_status, rationale,
                    limitations, next_questions, created_at
                ) VALUES (
                    origin.state_id, origin.proposal_id, origin.finding_id,
                    origin.visitor_context_id,
                    1, 'ai', origin.generation_id, origin.proposal_id, origin.evidence_request_id,
                    origin.claim, origin.kind, origin.proposed_status, origin.rationale,
                    origin.limitations, origin.next_questions, origin.generated_at
                );

                INSERT INTO finding_revision_citations (
                    state_id, citation_id, revision_id, request_id, source_key, evidence_record_id,
                    pointer, role, explanation, ordinal, copied_from_citation_id
                )
                SELECT state_id, citation_id, origin.proposal_id, request_id, source_key,
                       evidence_record_id, pointer, role, explanation, ordinal, citation_id
                FROM evidence_citations
                WHERE state_id = origin.state_id AND proposal_id = origin.proposal_id;

                INSERT INTO finding_revision_result_refs (
                    state_id, result_ref_id, revision_id, request_id, source_key,
                    statement_kind, statement_index, explanation
                )
                SELECT state_id, result_ref_id, origin.proposal_id, request_id, source_key,
                       statement_kind, statement_index, explanation
                FROM assessment_result_refs
                WHERE state_id = origin.state_id AND proposal_id = origin.proposal_id;

                UPDATE finding_revisions SET is_sealed = true
                WHERE state_id = origin.state_id AND revision_id = origin.proposal_id;
            END LOOP;

            SELECT f.finding_id INTO invalid_finding
            FROM findings f JOIN ai_generation_requests g USING (state_id, generation_id)
            WHERE f.state_id = p_state AND f.generation_id = p_generation
              AND g.status = 'completed' AND g.generation_kind = 'initial'
              AND NOT EXISTS (
                  SELECT 1 FROM logical_findings l JOIN finding_revisions r
                    USING (state_id, logical_finding_id)
                  WHERE l.state_id = f.state_id AND l.origin_finding_id = f.finding_id
                    AND r.revision_no = 1 AND r.source = 'ai' AND r.is_sealed
                    AND r.origin_proposal_id = f.current_proposal_id
                    AND r.origin_generation_id = f.generation_id
              )
            ORDER BY f.finding_id LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'Task 5A finding is missing its initial review revision',
                    DETAIL = 'state_id=' || p_state || ', finding_id=' || invalid_finding,
                    ERRCODE = '23514';
            END IF;

            -- Compare each output position to a sealed finding in the exact generation case.
            SELECT COALESCE(jsonb_agg(
                jsonb_build_object(
                    'claim', r.claim, 'kind', r.kind, 'proposed_status', r.proposed_status,
                    'next_questions', r.next_questions,
                    'rationale',
                        review_project_ai_statements(r.state_id, r.revision_id, r.rationale),
                    'limitations',
                        review_project_ai_statements(r.state_id, r.revision_id, r.limitations),
                    'citations', COALESCE((
                        SELECT jsonb_agg(jsonb_build_object(
                            'evidence_record_id', c.evidence_record_id, 'pointer', c.pointer,
                            'role', c.role, 'explanation', c.explanation
                        ) ORDER BY c.ordinal)
                        FROM finding_revision_citations c
                        WHERE c.state_id = r.state_id AND c.revision_id = r.revision_id
                    ), '[]'::jsonb)
                ) ORDER BY item.position
            ), '[]'::jsonb) INTO published_findings
            FROM jsonb_array_elements(published_output -> 'findings')
                WITH ORDINALITY AS item(value, position)
            JOIN findings f ON f.state_id = p_state AND f.generation_id = p_generation
                AND f.logical_finding_ref = p_generation || ':' || (item.position - 1)
                AND f.is_active
            JOIN finding_revisions r ON r.state_id = f.state_id
                AND r.origin_generation_id = f.generation_id
                AND r.revision_id = f.current_proposal_id AND r.source = 'ai' AND r.is_sealed
            JOIN ai_generation_requests g ON g.state_id = f.state_id
                AND g.generation_id = f.generation_id
            JOIN finding_cases c ON c.state_id = f.state_id AND c.finding_id = f.finding_id
                AND c.case_id = g.case_id AND c.thread_kind = g.thread_kind
            WHERE 1 = (
                SELECT count(*) FROM finding_cases links
                WHERE links.state_id = f.state_id AND links.finding_id = f.finding_id
            )
            AND NOT EXISTS (
                SELECT 1
                FROM (VALUES ('rationale', r.rationale), ('limitations', r.limitations))
                    AS statements(kind, content)
                CROSS JOIN LATERAL jsonb_array_elements(statements.content)
                    WITH ORDINALITY AS statement(value, position)
                -- Compare sorted arrays so unlisted rows and duplicate embedded IDs both fail.
                WHERE ARRAY(
                    SELECT id.value::uuid
                    FROM jsonb_array_elements_text(statement.value -> 'result_ref_ids') AS id(value)
                    ORDER BY id.value::uuid
                ) <> ARRAY(
                    SELECT ref.result_ref_id FROM finding_revision_result_refs ref
                    WHERE ref.state_id = r.state_id AND ref.revision_id = r.revision_id
                      AND ref.statement_kind = statements.kind
                      AND ref.statement_index = statement.position - 1
                    ORDER BY ref.result_ref_id
                )
            );
            IF published_findings IS DISTINCT FROM published_output -> 'findings' THEN
                RAISE EXCEPTION USING ERRCODE = '23514',
                    MESSAGE = 'Initial generation publication does not match its normalized output',
                    DETAIL = 'generation_id=' || p_generation;
            END IF;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION review_seed_on_generation_completion()
        RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            PERFORM review_seed_initial_revisions(NEW.state_id, NEW.generation_id);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER seed_initial_finding_reviews AFTER UPDATE OF status ON ai_generation_requests
        FOR EACH ROW WHEN (
            OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'completed'
            AND NEW.generation_kind = 'initial'
        ) EXECUTE FUNCTION review_seed_on_generation_completion()
    """)
    op.execute("""
        SELECT review_seed_initial_revisions(state_id, generation_id)
        FROM ai_generation_requests WHERE status = 'completed' AND generation_kind = 'initial'
    """)
