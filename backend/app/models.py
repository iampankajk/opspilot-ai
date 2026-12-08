from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(table_name)s_%(column_0_name)s",
        }
    )


class VisitorContext(Base):
    __tablename__ = "visitor_contexts"
    __table_args__ = (
        CheckConstraint("octet_length(session_token_hash) = 32", name="token_hash_length"),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        CheckConstraint(
            "invalidated_at IS NULL OR invalidated_at >= created_at",
            name="invalidation_after_creation",
        ),
    )

    visitor_context_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    session_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkspaceActor(Base):
    __tablename__ = "workspace_actors"
    __table_args__ = (
        CheckConstraint("actor_ref ~ '^[a-z0-9][a-z0-9._-]{1,63}$'", name="actor_ref"),
        CheckConstraint(
            "btrim(display_name) <> '' AND length(display_name) <= 120",
            name="display_name",
        ),
        CheckConstraint("role IN ('engineer', 'lead')", name="role"),
        CheckConstraint(
            "access_code_hash IS NULL OR octet_length(access_code_hash) = 32",
            name="access_code_hash_length",
        ),
        CheckConstraint(
            "disabled_at IS NULL OR disabled_at >= created_at",
            name="disabled_after_creation",
        ),
        UniqueConstraint(
            "visitor_context_id", "actor_ref", name="uq_workspace_actors_workspace_ref"
        ),
        UniqueConstraint(
            "visitor_context_id", "actor_id", name="uq_workspace_actors_workspace_actor"
        ),
        UniqueConstraint("actor_id", "role", name="uq_workspace_actors_actor_role"),
        Index(
            "uq_workspace_actors_access_code_hash",
            "access_code_hash",
            unique=True,
            postgresql_where=text("access_code_hash IS NOT NULL"),
        ),
    )

    actor_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    visitor_context_id: Mapped[UUID] = mapped_column(
        ForeignKey("visitor_contexts.visitor_context_id", ondelete="RESTRICT"), index=True
    )
    actor_ref: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    access_code_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ActorSession(Base):
    __tablename__ = "actor_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["visitor_context_id", "actor_id"],
            ["workspace_actors.visitor_context_id", "workspace_actors.actor_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("octet_length(session_token_hash) = 32", name="token_hash_length"),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        CheckConstraint(
            "invalidated_at IS NULL OR invalidated_at >= created_at",
            name="invalidation_after_creation",
        ),
        Index("ix_actor_sessions_workspace_actor", "visitor_context_id", "actor_id"),
    )

    session_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    visitor_context_id: Mapped[UUID] = mapped_column()
    actor_id: Mapped[UUID] = mapped_column()
    session_token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DatasetVersion(Base):
    __tablename__ = "dataset_versions"
    __table_args__ = (
        CheckConstraint("btrim(version_label) <> ''", name="version_label_nonblank"),
        CheckConstraint("fixture_digest ~ '^[0-9a-f]{64}$'", name="digest_sha256_hex"),
    )

    dataset_version_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    version_label: Mapped[str] = mapped_column(Text, unique=True)
    fixture_digest: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[dict] = mapped_column(JSONB)
    provenance: Mapped[dict] = mapped_column(JSONB)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        UniqueConstraint("source_namespace", "source_incident_reference"),
        CheckConstraint("btrim(source_namespace) <> ''", name="source_namespace_nonblank"),
        CheckConstraint("btrim(source_incident_reference) <> ''", name="source_reference_nonblank"),
    )

    incident_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_namespace: Mapped[str] = mapped_column(Text)
    source_incident_reference: Mapped[str] = mapped_column(Text)


class Investigation(Base):
    __tablename__ = "investigations"
    __table_args__ = (
        UniqueConstraint("visitor_context_id", "incident_id"),
        UniqueConstraint(
            "investigation_id", "visitor_context_id", name="uq_investigation_workspace"
        ),
    )

    investigation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    visitor_context_id: Mapped[UUID] = mapped_column(
        ForeignKey("visitor_contexts.visitor_context_id", ondelete="RESTRICT"), index=True
    )
    incident_id: Mapped[UUID] = mapped_column(
        ForeignKey("incidents.incident_id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InvestigationState(Base):
    __tablename__ = "investigation_states"
    __table_args__ = (UniqueConstraint("state_id", "investigation_id"),)

    state_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    investigation_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigations.investigation_id", ondelete="RESTRICT"), index=True
    )
    dataset_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("dataset_versions.dataset_version_id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    incident_context: Mapped[dict] = mapped_column(JSONB)
    limitations: Mapped[list] = mapped_column(JSONB)


class WorkingDraft(Base):
    __tablename__ = "working_drafts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "investigation_id"],
            ["investigation_states.state_id", "investigation_states.investigation_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("draft_version >= 0", name="nonnegative_version"),
    )

    investigation_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigations.investigation_id", ondelete="RESTRICT"), primary_key=True
    )
    state_id: Mapped[UUID] = mapped_column(unique=True)
    draft_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    has_unversioned_changes: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true"
    )
    persisted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ThreadState(Base):
    __tablename__ = "thread_states"
    __table_args__ = (
        CheckConstraint(
            "thread_kind IN ('payment_failures', 'possible_duplicates')", name="thread_kind"
        ),
    )

    state_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigation_states.state_id", ondelete="RESTRICT"), primary_key=True
    )
    thread_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    summary: Mapped[str | None] = mapped_column(Text)
    limitations: Mapped[list] = mapped_column(JSONB)
    unresolved_questions: Mapped[list] = mapped_column(JSONB)
    presentation: Mapped[dict] = mapped_column(JSONB)


class StateSource(Base):
    __tablename__ = "state_sources"
    __table_args__ = (
        CheckConstraint(
            "availability IN ('included', 'not_included', 'not_constructed', 'unavailable')",
            name="availability",
        ),
        CheckConstraint(
            "completeness IN ('unverified', 'known_partial', "
            "'verified_for_stated_scope', 'not_applicable')",
            name="completeness",
        ),
    )

    state_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigation_states.state_id", ondelete="RESTRICT"), primary_key=True
    )
    source_key: Mapped[str] = mapped_column(Text, primary_key=True)
    source_name: Mapped[str] = mapped_column(Text)
    source_category: Mapped[str] = mapped_column(Text)
    availability: Mapped[str] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text)
    completeness: Mapped[str] = mapped_column(Text)
    limitations: Mapped[list] = mapped_column(JSONB)


class EvidenceRecord(Base):
    __tablename__ = "evidence_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "source_key"],
            ["state_sources.state_id", "state_sources.source_key"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "evidence_record_id", "source_key"),
        CheckConstraint("evidence_record_id ~ '^[A-Za-z0-9._:-]{1,128}$'", name="local_id"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    evidence_record_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_key: Mapped[str] = mapped_column(Text)
    source_name: Mapped[str] = mapped_column(Text)
    record_type: Mapped[str] = mapped_column(Text)
    source_record_reference: Mapped[str | None] = mapped_column(Text)
    fixture_provenance: Mapped[dict] = mapped_column(JSONB)
    source_digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    raw_markdown: Mapped[str] = mapped_column(Text)
    timestamps: Mapped[list] = mapped_column(JSONB)
    field_provenance: Mapped[dict] = mapped_column(JSONB)


class PaymentCase(Base):
    __tablename__ = "payment_cases"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "primary_report_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "case_reference"),
        CheckConstraint("case_id ~ '^[A-Za-z0-9._:-]{1,128}$'", name="local_id"),
        CheckConstraint(
            "(reported_amount IS NULL) = (reported_currency IS NULL)", name="money_pair"
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(Text, primary_key=True)
    case_reference: Mapped[str] = mapped_column(Text)
    primary_report_record_id: Mapped[str] = mapped_column(Text)
    customer_ref: Mapped[str | None] = mapped_column(Text)
    reported_order_ref: Mapped[str | None] = mapped_column(Text)
    related_order_refs: Mapped[list] = mapped_column(JSONB)
    reported_issue: Mapped[str] = mapped_column(Text)
    reported_amount: Mapped[Decimal | None] = mapped_column(Numeric())
    reported_currency: Mapped[str | None] = mapped_column(Text)
    reported_at: Mapped[dict] = mapped_column(JSONB)
    payment_state: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    field_provenance: Mapped[dict] = mapped_column(JSONB)


class CaseThread(Base):
    __tablename__ = "case_threads"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "thread_kind"],
            ["thread_states.state_id", "thread_states.thread_kind"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "case_id"],
            ["payment_cases.state_id", "payment_cases.case_id"],
            ondelete="RESTRICT",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    thread_kind: Mapped[str] = mapped_column(Text, primary_key=True)
    case_id: Mapped[str] = mapped_column(Text, primary_key=True)


class CaseEvidenceLink(Base):
    __tablename__ = "case_evidence_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "case_id"],
            ["payment_cases.state_id", "payment_cases.case_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "evidence_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            name="fk_case_evidence_links_record",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "basis_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            name="fk_case_evidence_links_basis",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "category IN ('direct_ref_match', 'documented_lookup', "
            "'field_match', 'temporal_context', 'unverified')",
            name="category",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(Text, primary_key=True)
    evidence_record_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category: Mapped[str] = mapped_column(Text)
    matched_fields: Mapped[dict] = mapped_column(JSONB)
    explanation: Mapped[str] = mapped_column(Text)
    basis_record_id: Mapped[str | None] = mapped_column(Text)


class EvidenceRelationship(Base):
    __tablename__ = "evidence_relationships"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "from_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            name="fk_evidence_relationships_from_record",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "to_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            name="fk_evidence_relationships_to_record",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "basis_record_id"],
            ["evidence_records.state_id", "evidence_records.evidence_record_id"],
            name="fk_evidence_relationships_basis",
            ondelete="RESTRICT",
        ),
        CheckConstraint("relationship_id ~ '^[A-Za-z0-9._:-]{1,128}$'", name="local_id"),
        CheckConstraint(
            "category IN ('direct_ref_match', 'documented_lookup', "
            "'field_match', 'temporal_context', 'unverified')",
            name="category",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    relationship_id: Mapped[str] = mapped_column(Text, primary_key=True)
    from_record_id: Mapped[str] = mapped_column(Text)
    to_record_id: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text)
    matched_fields: Mapped[dict] = mapped_column(JSONB)
    explanation: Mapped[str] = mapped_column(Text)
    basis_record_id: Mapped[str | None] = mapped_column(Text)
    attribution: Mapped[str] = mapped_column(Text)
    limitations: Mapped[list] = mapped_column(JSONB)


class EvidenceRequest(Base):
    __tablename__ = "evidence_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "thread_kind"],
            ["thread_states.state_id", "thread_states.thread_kind"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id"],
            ["case_threads.state_id", "case_threads.thread_kind", "case_threads.case_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "retry_of_request_id"],
            ["evidence_requests.state_id", "evidence_requests.request_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('pending','completed','partial','failed','interrupted','stale')",
            name="status",
        ),
        CheckConstraint("deadline_at > requested_at", name="deadline"),
        CheckConstraint("expected_draft_version >= 0", name="version"),
        CheckConstraint(
            "(status = 'pending' AND finished_at IS NULL) OR "
            "(status <> 'pending' AND finished_at IS NOT NULL AND finished_at >= requested_at)",
            name="finished",
        ),
        CheckConstraint("retry_of_request_id <> request_id", name="not_self_retry"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    thread_kind: Mapped[str] = mapped_column(Text)
    case_id: Mapped[str | None] = mapped_column(Text)
    initiator: Mapped[str] = mapped_column(Text)
    query_kind: Mapped[str] = mapped_column(Text)
    criteria: Mapped[dict] = mapped_column(JSONB)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text)
    expected_draft_version: Mapped[int] = mapped_column(Integer)
    failure_code: Mapped[str | None] = mapped_column(Text)
    retry_of_request_id: Mapped[UUID | None] = mapped_column()


class RequestSource(Base):
    __tablename__ = "request_sources"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "request_id"],
            ["evidence_requests.state_id", "evidence_requests.request_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "source_key"],
            ["state_sources.state_id", "state_sources.source_key"],
            ondelete="RESTRICT",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_key: Mapped[str] = mapped_column(Text, primary_key=True)


class RetrievalResult(Base):
    __tablename__ = "retrieval_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key"],
            [
                "request_sources.state_id",
                "request_sources.request_id",
                "request_sources.source_key",
            ],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "execution_status IN ('pending','completed','failed','interrupted')", name="execution"
        ),
        CheckConstraint(
            "availability IN ('included','not_included','not_constructed','unavailable')",
            name="availability",
        ),
        CheckConstraint("match_status IN ('matches','no_matches','not_evaluated')", name="match"),
        CheckConstraint(
            "completeness IN ('unverified','known_partial',"
            "'verified_for_stated_scope','not_applicable')",
            name="completeness",
        ),
        CheckConstraint(
            "(execution_status = 'completed' AND match_status = 'matches' "
            "AND returned_count IS NOT NULL AND returned_count > 0) OR "
            "(execution_status = 'completed' AND match_status = 'no_matches' "
            "AND returned_count IS NOT NULL AND returned_count = 0) OR "
            "(match_status = 'not_evaluated' AND returned_count IS NULL)",
            name="count",
        ),
        CheckConstraint(
            "(execution_status = 'pending' AND completed_at IS NULL) OR "
            "(execution_status <> 'pending' AND completed_at IS NOT NULL)",
            name="finished",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_key: Mapped[str] = mapped_column(Text, primary_key=True)
    execution_status: Mapped[str] = mapped_column(Text)
    availability: Mapped[str] = mapped_column(Text)
    match_status: Mapped[str] = mapped_column(Text)
    returned_count: Mapped[int | None] = mapped_column(Integer)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scope: Mapped[str | None] = mapped_column(Text)
    completeness: Mapped[str] = mapped_column(Text)
    limitations: Mapped[list] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(Text)


class RetrievalResultRecord(Base):
    __tablename__ = "retrieval_result_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key"],
            [
                "retrieval_results.state_id",
                "retrieval_results.request_id",
                "retrieval_results.source_key",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "evidence_record_id", "source_key"],
            [
                "evidence_records.state_id",
                "evidence_records.evidence_record_id",
                "evidence_records.source_key",
            ],
            ondelete="RESTRICT",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_key: Mapped[str] = mapped_column(Text, primary_key=True)
    evidence_record_id: Mapped[str] = mapped_column(Text, primary_key=True)
    match_basis: Mapped[dict] = mapped_column(JSONB)


class AIGenerationRequest(Base):
    __tablename__ = "ai_generation_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id"],
            ["case_threads.state_id", "case_threads.thread_kind", "case_threads.case_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "evidence_request_id"],
            ["evidence_requests.state_id", "evidence_requests.request_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "retry_of_generation_id"],
            ["ai_generation_requests.state_id", "ai_generation_requests.generation_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "generation_id", "thread_kind", name="uq_generation_thread"),
        UniqueConstraint(
            "state_id", "generation_id", "evidence_request_id", name="uq_generation_request"
        ),
        CheckConstraint(
            "status IN ('pending','completed','failed','interrupted','stale')", name="status"
        ),
        CheckConstraint("deadline_at > requested_at", name="deadline"),
        CheckConstraint(
            "expected_draft_version >= 0 AND post_start_version = expected_draft_version + 1",
            name="versions",
        ),
        CheckConstraint("retry_of_generation_id <> generation_id", name="not_self_retry"),
        CheckConstraint(
            "(status = 'pending' AND finished_at IS NULL) OR (status <> 'pending' AND "
            "finished_at IS NOT NULL AND finished_at >= requested_at)",
            name="finished",
        ),
        CheckConstraint(
            "(status = 'completed' AND normalized_output IS NOT NULL) OR "
            "(status <> 'completed' AND normalized_output IS NULL)",
            name="output",
        ),
        CheckConstraint("reserved_cost_usd IS NULL OR reserved_cost_usd >= 0", name="reserve"),
        CheckConstraint("actual_cost_usd IS NULL OR actual_cost_usd >= 0", name="cost"),
        CheckConstraint(
            "(generation_kind = 'initial' AND follow_up_of_logical_finding_id IS NULL) OR "
            "(generation_kind = 'followup' AND follow_up_of_logical_finding_id IS NOT NULL)",
            name="generation_kind",
        ),
        ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id", "follow_up_of_logical_finding_id"],
            [
                "logical_findings.state_id",
                "logical_findings.thread_kind",
                "logical_findings.case_id",
                "logical_findings.logical_finding_id",
            ],
            name="fk_generation_followup_finding",
            use_alter=True,
            ondelete="RESTRICT",
        ),
        Index(
            "uq_ai_generation_completed_scope",
            "state_id",
            "thread_kind",
            "case_id",
            unique=True,
            postgresql_where=text("status = 'completed' AND generation_kind = 'initial'"),
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    generation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    thread_kind: Mapped[str] = mapped_column(Text)
    case_id: Mapped[str] = mapped_column(Text)
    evidence_request_id: Mapped[UUID] = mapped_column()
    retry_of_generation_id: Mapped[UUID | None] = mapped_column()
    status: Mapped[str] = mapped_column(Text)
    failure_code: Mapped[str | None] = mapped_column(Text)
    retryable: Mapped[bool] = mapped_column(Boolean, default=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expected_draft_version: Mapped[int] = mapped_column(Integer)
    post_start_version: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(Text)
    configured_model: Mapped[str] = mapped_column(Text)
    returned_model: Mapped[str | None] = mapped_column(Text)
    provider_response_id: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    schema_version: Mapped[str] = mapped_column(Text)
    input_bundle: Mapped[dict] = mapped_column(JSONB)
    input_digest: Mapped[str] = mapped_column(String(64))
    budget: Mapped[dict] = mapped_column(JSONB)
    counted_input_tokens: Mapped[int | None] = mapped_column(Integer)
    reserved_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric())
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric())
    usage: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    normalized_output: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    generation_kind: Mapped[str] = mapped_column(Text, server_default="initial")
    follow_up_of_logical_finding_id: Mapped[UUID | None] = mapped_column()


class Finding(Base):
    __tablename__ = "findings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "thread_kind"],
            ["thread_states.state_id", "thread_states.thread_kind"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "generation_id", "thread_kind"],
            [
                "ai_generation_requests.state_id",
                "ai_generation_requests.generation_id",
                "ai_generation_requests.thread_kind",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "finding_id", "current_proposal_id"],
            ["ai_proposals.state_id", "ai_proposals.finding_id", "ai_proposals.proposal_id"],
            name="fk_findings_current_proposal",
            use_alter=True,
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "finding_id", "thread_kind", name="uq_finding_thread"),
        UniqueConstraint("state_id", "finding_id", "generation_id", name="uq_finding_generation"),
        UniqueConstraint(
            "state_id", "thread_kind", "logical_finding_ref", name="uq_finding_logical"
        ),
        CheckConstraint("kind IN ('observation','hypothesis')", name="kind"),
        CheckConstraint("btrim(claim) <> '' AND length(claim) <= 240", name="claim"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    finding_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    generation_id: Mapped[UUID] = mapped_column()
    thread_kind: Mapped[str] = mapped_column(Text)
    logical_finding_ref: Mapped[str] = mapped_column(Text)
    claim: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    current_proposal_id: Mapped[UUID | None] = mapped_column()


class FindingCase(Base):
    __tablename__ = "finding_cases"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "finding_id", "thread_kind"],
            ["findings.state_id", "findings.finding_id", "findings.thread_kind"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id"],
            ["case_threads.state_id", "case_threads.thread_kind", "case_threads.case_id"],
            ondelete="RESTRICT",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    finding_id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_kind: Mapped[str] = mapped_column(Text)


class AIProposal(Base):
    __tablename__ = "ai_proposals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "finding_id", "generation_id"],
            ["findings.state_id", "findings.finding_id", "findings.generation_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "generation_id", "evidence_request_id"],
            [
                "ai_generation_requests.state_id",
                "ai_generation_requests.generation_id",
                "ai_generation_requests.evidence_request_id",
            ],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "finding_id", "proposal_id", name="uq_proposal_finding"),
        UniqueConstraint(
            "state_id", "proposal_id", "evidence_request_id", name="uq_proposal_request"
        ),
        CheckConstraint(
            "proposed_status IN ('confirmed','not_confirmed','inconclusive')", name="status"
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    proposal_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    finding_id: Mapped[UUID] = mapped_column()
    generation_id: Mapped[UUID] = mapped_column()
    evidence_request_id: Mapped[UUID] = mapped_column()
    proposed_status: Mapped[str] = mapped_column(Text)
    rationale: Mapped[list] = mapped_column(JSONB)
    limitations: Mapped[list] = mapped_column(JSONB)
    next_questions: Mapped[list] = mapped_column(JSONB)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EvidenceCitation(Base):
    __tablename__ = "evidence_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "proposal_id", "request_id"],
            [
                "ai_proposals.state_id",
                "ai_proposals.proposal_id",
                "ai_proposals.evidence_request_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key", "evidence_record_id"],
            [
                "retrieval_result_records.state_id",
                "retrieval_result_records.request_id",
                "retrieval_result_records.source_key",
                "retrieval_result_records.evidence_record_id",
            ],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "proposal_id", "ordinal"),
        CheckConstraint("ordinal >= 0 AND ordinal < 8", name="ordinal"),
        CheckConstraint("role IN ('supports','contradicts','context')", name="role"),
        CheckConstraint("length(pointer) BETWEEN 1 AND 256", name="pointer"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    citation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    proposal_id: Mapped[UUID] = mapped_column()
    request_id: Mapped[UUID] = mapped_column()
    source_key: Mapped[str] = mapped_column(Text)
    evidence_record_id: Mapped[str] = mapped_column(Text)
    pointer: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(Text)
    ordinal: Mapped[int] = mapped_column(Integer)


class AssessmentResultRef(Base):
    __tablename__ = "assessment_result_refs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "proposal_id", "request_id"],
            [
                "ai_proposals.state_id",
                "ai_proposals.proposal_id",
                "ai_proposals.evidence_request_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key"],
            [
                "retrieval_results.state_id",
                "retrieval_results.request_id",
                "retrieval_results.source_key",
            ],
            ondelete="RESTRICT",
        ),
        CheckConstraint("statement_kind IN ('rationale','limitations')", name="statement_kind"),
        CheckConstraint("statement_index >= 0", name="statement_index"),
        UniqueConstraint(
            "state_id", "proposal_id", "statement_kind", "statement_index", "source_key"
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    result_ref_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    proposal_id: Mapped[UUID] = mapped_column()
    request_id: Mapped[UUID] = mapped_column()
    source_key: Mapped[str] = mapped_column(Text)
    statement_kind: Mapped[str] = mapped_column(Text)
    statement_index: Mapped[int] = mapped_column(Integer)
    explanation: Mapped[str] = mapped_column(Text)


REVIEW_STATUSES = (
    "'awaiting_engineer_review', 'needs_further_investigation', 'validation_rejected', "
    "'awaiting_lead_review', 'returned_for_correction', 'approved', 'permanently_rejected'"
)
IMPACT_CLASSIFICATIONS = "'routine', 'high_impact', 'needs_assessment'"


class LogicalFinding(Base):
    __tablename__ = "logical_findings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "investigation_id"],
            ["investigation_states.state_id", "investigation_states.investigation_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["investigation_id", "visitor_context_id"],
            ["investigations.investigation_id", "investigations.visitor_context_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "thread_kind", "case_id"],
            ["case_threads.state_id", "case_threads.thread_kind", "case_threads.case_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "origin_finding_id", "thread_kind"],
            ["findings.state_id", "findings.finding_id", "findings.thread_kind"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "current_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name="fk_logical_finding_current_revision",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "state_id", "thread_kind", "logical_finding_ref", name="uq_logical_finding_ref"
        ),
        UniqueConstraint("state_id", "origin_finding_id", name="uq_logical_finding_origin"),
        UniqueConstraint(
            "state_id",
            "logical_finding_id",
            "visitor_context_id",
            name="uq_logical_finding_workspace",
        ),
        UniqueConstraint(
            "state_id",
            "thread_kind",
            "case_id",
            "logical_finding_id",
            name="uq_logical_finding_case",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    logical_finding_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    investigation_id: Mapped[UUID] = mapped_column()
    visitor_context_id: Mapped[UUID] = mapped_column()
    thread_kind: Mapped[str] = mapped_column(Text)
    case_id: Mapped[str] = mapped_column(Text)
    logical_finding_ref: Mapped[str] = mapped_column(Text)
    origin_finding_id: Mapped[UUID | None] = mapped_column()
    is_permanently_rejected: Mapped[bool] = mapped_column(Boolean, server_default="false")
    current_revision_id: Mapped[UUID] = mapped_column()


class FindingRevision(Base):
    __tablename__ = "finding_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "visitor_context_id"],
            [
                "logical_findings.state_id",
                "logical_findings.logical_finding_id",
                "logical_findings.visitor_context_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "parent_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "superseded_by_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name="fk_finding_revision_successor",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["visitor_context_id", "created_by_actor_id"],
            ["workspace_actors.visitor_context_id", "workspace_actors.actor_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "origin_generation_id", "origin_evidence_request_id"],
            [
                "ai_generation_requests.state_id",
                "ai_generation_requests.generation_id",
                "ai_generation_requests.evidence_request_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "origin_proposal_id", "origin_evidence_request_id"],
            [
                "ai_proposals.state_id",
                "ai_proposals.proposal_id",
                "ai_proposals.evidence_request_id",
            ],
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "state_id", "logical_finding_id", "revision_no", name="uq_finding_revision_number"
        ),
        UniqueConstraint(
            "state_id", "logical_finding_id", "revision_id", name="uq_finding_revision_finding"
        ),
        CheckConstraint(
            "(revision_no = 1 AND parent_revision_id IS NULL AND source = 'ai') OR "
            "(revision_no > 1 AND parent_revision_id IS NOT NULL AND "
            "source IN ('human_corrected', 'ai_followup'))",
            name="revision_lineage",
        ),
        CheckConstraint(
            "(source = 'ai' AND created_by_actor_id IS NULL AND origin_proposal_id IS NOT NULL "
            "AND origin_generation_id IS NOT NULL AND origin_evidence_request_id IS NOT NULL) OR "
            "(source = 'ai_followup' AND created_by_actor_id IS NOT NULL "
            "AND origin_generation_id IS NOT NULL AND origin_evidence_request_id IS NOT NULL) OR "
            "(source = 'human_corrected' AND created_by_actor_id IS NOT NULL "
            "AND origin_generation_id IS NULL AND origin_proposal_id IS NULL "
            "AND origin_evidence_request_id IS NULL)",
            name="source_provenance",
        ),
        CheckConstraint(
            "source = 'ai' OR (change_reason IS NOT NULL AND change_reason ~ '[^[:space:]]')",
            name="change_reason",
        ),
        CheckConstraint("kind IN ('observation','hypothesis')", name="kind"),
        CheckConstraint("claim ~ '[^[:space:]]' AND length(claim) <= 240", name="claim"),
        CheckConstraint(
            "proposed_status IN ('confirmed','not_confirmed','inconclusive')",
            name="proposal_status",
        ),
        CheckConstraint(
            "jsonb_typeof(rationale) = 'array' AND jsonb_typeof(limitations) = 'array' "
            "AND jsonb_typeof(next_questions) = 'array'",
            name="content_arrays",
        ),
        CheckConstraint(f"review_status IN ({REVIEW_STATUSES})", name="review_status"),
        CheckConstraint(
            "(is_superseded AND superseded_at IS NOT NULL AND "
            "superseded_by_revision_id IS NOT NULL AND superseded_by_revision_id <> revision_id "
            "AND superseded_at >= created_at AND review_status <> 'permanently_rejected') OR "
            "(NOT is_superseded AND superseded_at IS NULL AND superseded_by_revision_id IS NULL)",
            name="supersession",
        ),
        Index(
            "uq_finding_active_revision",
            "state_id",
            "logical_finding_id",
            unique=True,
            postgresql_where=text("NOT is_superseded"),
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    logical_finding_id: Mapped[UUID] = mapped_column()
    visitor_context_id: Mapped[UUID] = mapped_column()
    revision_no: Mapped[int] = mapped_column()
    parent_revision_id: Mapped[UUID | None] = mapped_column()
    source: Mapped[str] = mapped_column(Text)
    origin_generation_id: Mapped[UUID | None] = mapped_column()
    origin_proposal_id: Mapped[UUID | None] = mapped_column()
    origin_evidence_request_id: Mapped[UUID | None] = mapped_column()
    claim: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    proposed_status: Mapped[str] = mapped_column(Text)
    rationale: Mapped[list] = mapped_column(JSONB)
    limitations: Mapped[list] = mapped_column(JSONB)
    next_questions: Mapped[list] = mapped_column(JSONB)
    change_reason: Mapped[str | None] = mapped_column(Text)
    created_by_actor_id: Mapped[UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    review_status: Mapped[str] = mapped_column(Text, server_default="awaiting_engineer_review")
    is_superseded: Mapped[bool] = mapped_column(Boolean, server_default="false")
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_by_revision_id: Mapped[UUID | None] = mapped_column()
    is_sealed: Mapped[bool] = mapped_column(Boolean, server_default="false")


class FindingRevisionCitation(Base):
    __tablename__ = "finding_revision_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "evidence_record_id", "source_key"],
            [
                "evidence_records.state_id",
                "evidence_records.evidence_record_id",
                "evidence_records.source_key",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key", "evidence_record_id"],
            [
                "retrieval_result_records.state_id",
                "retrieval_result_records.request_id",
                "retrieval_result_records.source_key",
                "retrieval_result_records.evidence_record_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "copied_from_citation_id"],
            ["evidence_citations.state_id", "evidence_citations.citation_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "revision_id", "ordinal", name="uq_revision_citation_ordinal"),
        CheckConstraint("ordinal >= 0", name="ordinal"),
        CheckConstraint("role IN ('supports','contradicts','context')", name="role"),
        CheckConstraint("length(pointer) BETWEEN 1 AND 256", name="pointer"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    citation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    revision_id: Mapped[UUID] = mapped_column()
    request_id: Mapped[UUID | None] = mapped_column()
    source_key: Mapped[str] = mapped_column(Text)
    evidence_record_id: Mapped[str] = mapped_column(Text)
    pointer: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(Text)
    ordinal: Mapped[int] = mapped_column()
    copied_from_citation_id: Mapped[UUID | None] = mapped_column()


class FindingRevisionResultRef(Base):
    __tablename__ = "finding_revision_result_refs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "request_id", "source_key"],
            [
                "retrieval_results.state_id",
                "retrieval_results.request_id",
                "retrieval_results.source_key",
            ],
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "state_id",
            "revision_id",
            "statement_kind",
            "statement_index",
            "request_id",
            "source_key",
            name="uq_revision_result_statement",
        ),
        CheckConstraint("statement_kind IN ('rationale','limitations')", name="statement_kind"),
        CheckConstraint("statement_index >= 0", name="statement_index"),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    result_ref_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    revision_id: Mapped[UUID] = mapped_column()
    request_id: Mapped[UUID] = mapped_column()
    source_key: Mapped[str] = mapped_column(Text)
    statement_kind: Mapped[str] = mapped_column(Text)
    statement_index: Mapped[int] = mapped_column()
    explanation: Mapped[str] = mapped_column(Text)


class FindingImpactAssessment(Base):
    __tablename__ = "finding_impact_assessments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "revision_id"],
            ["finding_revisions.state_id", "finding_revisions.revision_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("state_id", "revision_id", name="uq_finding_impact_revision"),
        CheckConstraint("ruleset_version ~ '[^[:space:]]'", name="ruleset_version"),
        CheckConstraint(
            f"system_classification IN ({IMPACT_CLASSIFICATIONS})", name="system_classification"
        ),
        CheckConstraint(
            "system_classification <> 'high_impact' OR high_impact_origin",
            name="high_impact",
        ),
        CheckConstraint(
            f"(engineer_recommended_classification IS NULL AND engineer_reason IS NULL) OR "
            f"(engineer_recommended_classification IS NOT NULL AND "
            f"engineer_recommended_classification IN ({IMPACT_CLASSIFICATIONS}) "
            "AND engineer_reason IS NOT NULL AND engineer_reason ~ '[^[:space:]]')",
            name="engineer_recommendation",
        ),
        CheckConstraint(
            f"(lead_confirmed_classification IS NULL AND lead_override_reason IS NULL) OR "
            f"(lead_confirmed_classification IS NOT NULL AND "
            f"lead_confirmed_classification IN ({IMPACT_CLASSIFICATIONS}) AND "
            "(lead_confirmed_classification = system_classification OR "
            "(lead_override_reason IS NOT NULL AND lead_override_reason ~ '[^[:space:]]')))",
            name="lead_confirmation",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    assessment_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    revision_id: Mapped[UUID] = mapped_column()
    ruleset_version: Mapped[str] = mapped_column(Text)
    system_classification: Mapped[str] = mapped_column(Text)
    high_impact_origin: Mapped[bool] = mapped_column(Boolean, server_default="false")
    trigger_hits: Mapped[list] = mapped_column(JSONB)
    threshold_results: Mapped[dict] = mapped_column(JSONB)
    engineer_recommended_classification: Mapped[str | None] = mapped_column(Text)
    engineer_reason: Mapped[str | None] = mapped_column(Text)
    lead_confirmed_classification: Mapped[str | None] = mapped_column(Text)
    lead_override_reason: Mapped[str | None] = mapped_column(Text)


class FindingApprovalBatch(Base):
    __tablename__ = "finding_approval_batches"
    __table_args__ = (
        UniqueConstraint(
            "investigation_id", "actor_id", "idempotency_key", name="uq_finding_approval_batch_key"
        ),
    )

    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    investigation_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigations.investigation_id", ondelete="RESTRICT")
    )
    actor_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspace_actors.actor_id", ondelete="RESTRICT")
    )
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    receipt: Mapped[dict] = mapped_column(JSONB)


class FindingReviewEvent(Base):
    __tablename__ = "finding_review_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "visitor_context_id"],
            [
                "logical_findings.state_id",
                "logical_findings.logical_finding_id",
                "logical_findings.visitor_context_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "logical_finding_id", "new_revision_id"],
            [
                "finding_revisions.state_id",
                "finding_revisions.logical_finding_id",
                "finding_revisions.revision_id",
            ],
            name="fk_finding_event_new_revision",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["visitor_context_id", "actor_id"],
            ["workspace_actors.visitor_context_id", "workspace_actors.actor_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id", "actor_role"],
            ["workspace_actors.actor_id", "workspace_actors.role"],
            name="fk_finding_event_actor_role",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["state_id", "reused_impact_event_id"],
            ["finding_review_events.state_id", "finding_review_events.event_id"],
            name="fk_finding_event_reused_impact",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "state_id",
            "logical_finding_id",
            "actor_id",
            "idempotency_key",
            name="uq_finding_event_idempotency",
        ),
        UniqueConstraint("state_id", "draft_version", name="uq_finding_event_version"),
        CheckConstraint(
            f"prior_review_status IN ({REVIEW_STATUSES}) AND "
            f"new_review_status IN ({REVIEW_STATUSES})",
            name="review_status",
        ),
        CheckConstraint(
            "follow_up_mode IS NULL OR "
            "(event_type = 'request_further_investigation' AND follow_up_mode IN ('manual', 'ai'))"
            " OR (event_type = 'publish_followup' AND follow_up_mode = 'ai')",
            name="follow_up_mode",
        ),
        CheckConstraint(
            "successor_impact_recommendation IS NULL OR COALESCE(("
            "event_type = 'propose_correction' AND actor_role = 'engineer' "
            "AND new_revision_id IS NOT NULL "
            "AND jsonb_typeof(successor_impact_recommendation) = 'object' "
            "AND successor_impact_recommendation - ARRAY['classification', 'reason'] = '{}'::jsonb "
            "AND jsonb_typeof(successor_impact_recommendation -> 'classification') = 'string' "
            "AND jsonb_typeof(successor_impact_recommendation -> 'reason') = 'string' "
            "AND successor_impact_recommendation ->> 'classification' "
            f"IN ({IMPACT_CLASSIFICATIONS}) "
            "AND successor_impact_recommendation ->> 'reason' ~ '[^[:space:]]' "
            "AND length(successor_impact_recommendation ->> 'reason') <= 2000), false)",
            name="successor_impact_recommendation",
        ),
        CheckConstraint("draft_version > 0", name="draft_version"),
        CheckConstraint(
            "(idempotency_key IS NULL AND request_digest IS NULL) OR "
            "(idempotency_key IS NOT NULL AND idempotency_key ~ '[^[:space:]]' "
            "AND request_digest IS NOT NULL AND request_digest ~ '^[0-9a-f]{64}$')",
            name="idempotency",
        ),
    )
    state_id: Mapped[UUID] = mapped_column(primary_key=True)
    event_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    logical_finding_id: Mapped[UUID] = mapped_column()
    revision_id: Mapped[UUID] = mapped_column()
    new_revision_id: Mapped[UUID | None] = mapped_column()
    visitor_context_id: Mapped[UUID] = mapped_column()
    event_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID] = mapped_column()
    actor_role: Mapped[str] = mapped_column(Text)
    prior_review_status: Mapped[str] = mapped_column(Text)
    new_review_status: Mapped[str] = mapped_column(Text)
    prior_superseded: Mapped[bool] = mapped_column(Boolean, server_default="false")
    new_superseded: Mapped[bool] = mapped_column(Boolean, server_default="false")
    reason: Mapped[str | None] = mapped_column(Text)
    follow_up_mode: Mapped[str | None] = mapped_column(Text)
    impact_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    successor_impact_recommendation: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    lead_decision_session_id: Mapped[UUID | None] = mapped_column()
    lead_decision_classification: Mapped[str | None] = mapped_column(Text)
    lead_decision_reason: Mapped[str | None] = mapped_column(Text)
    reused_impact_event_id: Mapped[UUID | None] = mapped_column()
    bulk_batch_id: Mapped[UUID | None] = mapped_column()
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_digest: Mapped[str | None] = mapped_column(String(64))
    draft_version: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
