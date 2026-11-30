"""Persistence commands used inside a caller-owned transaction with a verified actor."""

from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, model_validator
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.catalog import canonical_digest
from app.findings_schemas import CitationDraft, ProposalStatus, ShortText, StatementText
from app.findings_validation import resolve_pointer
from app.models import (
    CaseEvidenceLink,
    EvidenceCitation,
    EvidenceRecord,
    EvidenceRequest,
    FindingReviewEvent,
    FindingRevision,
    FindingRevisionCitation,
    FindingRevisionResultRef,
    Investigation,
    LogicalFinding,
    RetrievalResult,
    RetrievalResultRecord,
    WorkingDraft,
    WorkspaceActor,
)
from app.visitor_sessions import AuthSession
from app.workspace_schemas import Schema


class ReviewConflict(ValueError):
    """The draft, current revision, or idempotency payload has changed."""


class ReviewNotFound(LookupError):
    """The investigation or finding is outside the actor's workspace or missing."""


class RevisionCitationInput(CitationDraft):
    source_key: str
    request_id: UUID | None = None
    copied_from_citation_id: UUID | None = None


class ResultReferenceInput(Schema):
    request_id: UUID
    source_key: str


class RevisionStatement(Schema):
    text: StatementText
    kind: Literal["evidence_statement", "unverified_hypothesis"]
    citation_ordinals: list[int] = Field(default_factory=list)
    results: list[ResultReferenceInput] = Field(default_factory=list)


class Correction(Schema):
    claim: ShortText
    kind: Literal["observation", "hypothesis"]
    proposed_status: ProposalStatus
    rationale: list[RevisionStatement] = Field(min_length=1)
    limitations: list[RevisionStatement] = Field(default_factory=list)
    next_questions: list[ShortText] = Field(default_factory=list)
    citations: list[RevisionCitationInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_statement_references(self):
        for statement in self.rationale + self.limitations:
            if any(
                not 0 <= ordinal < len(self.citations) for ordinal in statement.citation_ordinals
            ):
                raise ValueError("Statement references a missing citation")
            if statement.kind == "evidence_statement" and not (
                statement.citation_ordinals or statement.results
            ):
                raise ValueError("Evidence statement requires a reference")
        return self


class ReviewCommand(Schema):
    state_id: UUID
    logical_finding_id: UUID
    expected_revision_id: UUID
    expected_draft_version: int = Field(ge=0, strict=True)
    action: Literal[
        "validate",
        "request_further_investigation",
        "reject_validation",
        "approve",
        "return_for_correction",
        "permanently_reject",
        "propose_correction",
    ]
    idempotency_key: str = Field(min_length=1, max_length=128)
    reason: str | None = None
    correction: Correction | None = None
    bulk_batch_id: UUID | None = None

    @model_validator(mode="after")
    def check_command(self):
        if not self.idempotency_key.strip():
            raise ValueError("Idempotency key must have a nonblank value")
        if (self.action == "propose_correction") != (self.correction is not None):
            raise ValueError("A correction payload is required only for propose_correction")
        return self


def record_review(
    db: Session,
    actor: AuthSession,
    investigation_id: UUID,
    command: ReviewCommand,
    clock: Callable[[], datetime],
) -> FindingReviewEvent:
    """Append a decision or replay its event. PostgreSQL enforces roles and transitions."""
    # This lock is shared with evidence and finding generation writes.
    investigation = db.scalar(
        select(Investigation)
        .where(
            Investigation.investigation_id == investigation_id,
            Investigation.visitor_context_id == actor.visitor_context_id,
        )
        .with_for_update()
    )
    if investigation is None:
        raise ReviewNotFound("Investigation not found")
    identity = db.scalar(
        select(WorkspaceActor)
        .where(
            WorkspaceActor.actor_id == actor.actor_id,
            WorkspaceActor.visitor_context_id == actor.visitor_context_id,
            WorkspaceActor.role == actor.role,
            WorkspaceActor.disabled_at.is_(None),
        )
        .with_for_update(read=True)
    )
    if identity is None:
        raise PermissionError("Review requires an active workspace actor")

    draft = db.get(WorkingDraft, investigation_id, populate_existing=True)
    if draft is None or draft.state_id != command.state_id:
        raise ReviewConflict("Stale draft state")
    key = (command.state_id, command.logical_finding_id)
    logical = db.get(LogicalFinding, key, populate_existing=True)
    if logical is None or logical.investigation_id != investigation_id:
        raise ReviewNotFound("Finding not found")

    digest = canonical_digest(command.model_dump(mode="json"))
    replay = db.scalar(
        select(FindingReviewEvent).where(
            FindingReviewEvent.state_id == command.state_id,
            FindingReviewEvent.logical_finding_id == command.logical_finding_id,
            FindingReviewEvent.actor_id == actor.actor_id,
            FindingReviewEvent.idempotency_key == command.idempotency_key,
        )
    )
    if replay is not None:
        if replay.request_digest != digest:
            raise ReviewConflict("Idempotency key already used with a different payload")
        return replay

    if draft.draft_version != command.expected_draft_version:
        raise ReviewConflict("Stale draft version")
    if logical.current_revision_id != command.expected_revision_id:
        raise ReviewConflict("Stale finding revision")
    revision = db.get(
        FindingRevision, (command.state_id, command.expected_revision_id), populate_existing=True
    )
    if command.action == "validate":
        check_citations(db, revision)
    if command.correction is not None:
        check_correction_evidence(db, logical, command.correction)

    # Keep an event, its projection, and any successor content in the same savepoint.
    # Deferred foreign keys verify the successor at the outer transaction's commit.
    new_revision_id = uuid4() if command.correction is not None else None
    with db.begin_nested():
        event = db.scalars(
            insert(FindingReviewEvent)
            .values(
                state_id=command.state_id,
                logical_finding_id=command.logical_finding_id,
                revision_id=command.expected_revision_id,
                new_revision_id=new_revision_id,
                visitor_context_id=actor.visitor_context_id,
                actor_id=actor.actor_id,
                actor_role=actor.role,
                event_type=command.action,
                reason=command.reason,
                bulk_batch_id=command.bulk_batch_id,
                idempotency_key=command.idempotency_key,
                request_digest=digest,
                draft_version=draft.draft_version + 1,
                created_at=clock(),
            )
            .returning(FindingReviewEvent)
        ).one()
        if command.correction is not None:
            persist_correction(db, revision, event, command.correction)
    for projection in (draft, logical, revision):
        db.expire(projection)
    return event


def check_citations(db: Session, revision: FindingRevision) -> None:
    citations = db.scalars(
        select(FindingRevisionCitation).where(
            FindingRevisionCitation.state_id == revision.state_id,
            FindingRevisionCitation.revision_id == revision.revision_id,
        )
    ).all()
    if not citations:
        raise ValueError("Validation requires evidence citations")
    for citation in citations:
        record = db.get(EvidenceRecord, (revision.state_id, citation.evidence_record_id))
        if record is None or record.source_key != citation.source_key:
            raise ValueError("Citation record is unavailable")
        resolve_pointer(
            {"payload": record.payload, "timestamps": record.timestamps}, citation.pointer
        )


def check_correction_evidence(db: Session, logical: LogicalFinding, correction: Correction) -> None:
    # Hold share locks through publication so verified records cannot change before being retained.
    def retained(model, *key):
        return db.get(model, key, populate_existing=True, with_for_update={"read": True})

    def check_result(request_id, source_key):
        request = retained(EvidenceRequest, logical.state_id, request_id)
        if (
            request is None
            or request.thread_kind != logical.thread_kind
            or request.case_id != logical.case_id
            or request.status not in {"completed", "partial"}
            or retained(RetrievalResult, logical.state_id, request_id, source_key) is None
        ):
            raise ValueError("Evidence result is outside the finding's completed case requests")

    for citation in correction.citations:
        record = retained(EvidenceRecord, logical.state_id, citation.evidence_record_id)
        if record is None or record.source_key != citation.source_key:
            raise ValueError("Citation record is unavailable in the finding's state and source")
        if (
            retained(
                CaseEvidenceLink, logical.state_id, logical.case_id, citation.evidence_record_id
            )
            is None
        ):
            raise ValueError("Citation record is outside the finding's case")
        resolve_pointer(
            {"payload": record.payload, "timestamps": record.timestamps}, citation.pointer
        )
        if citation.request_id is not None:
            check_result(citation.request_id, citation.source_key)
            if (
                retained(
                    RetrievalResultRecord,
                    logical.state_id,
                    citation.request_id,
                    citation.source_key,
                    citation.evidence_record_id,
                )
                is None
            ):
                raise ValueError("Citation record was not returned by its evidence request")
        if citation.copied_from_citation_id is not None:
            origin = retained(EvidenceCitation, logical.state_id, citation.copied_from_citation_id)
            fields = (
                "request_id",
                "source_key",
                "evidence_record_id",
                "pointer",
                "role",
                "explanation",
            )
            if origin is None or any(
                getattr(origin, field) != getattr(citation, field) for field in fields
            ):
                raise ValueError("Citation does not match its origin")

    for statement in correction.rationale + correction.limitations:
        for result in statement.results:
            check_result(result.request_id, result.source_key)


def persist_correction(
    db: Session, parent: FindingRevision, event: FindingReviewEvent, correction: Correction
) -> None:
    citations = [
        FindingRevisionCitation(
            state_id=event.state_id,
            citation_id=uuid4(),
            revision_id=event.new_revision_id,
            ordinal=ordinal,
            **citation.model_dump(),
        )
        for ordinal, citation in enumerate(correction.citations)
    ]
    refs, content = [], {}
    for kind, statements in (
        ("rationale", correction.rationale),
        ("limitations", correction.limitations),
    ):
        content[kind] = []
        for index, statement in enumerate(statements):
            statement_refs = [
                FindingRevisionResultRef(
                    state_id=event.state_id,
                    result_ref_id=uuid4(),
                    revision_id=event.new_revision_id,
                    statement_kind=kind,
                    statement_index=index,
                    explanation=statement.text,
                    **result.model_dump(),
                )
                for result in statement.results
            ]
            refs.extend(statement_refs)
            content[kind].append(
                {
                    "text": statement.text,
                    "kind": statement.kind,
                    "citation_ids": [
                        str(citations[i].citation_id) for i in statement.citation_ordinals
                    ],
                    "result_ref_ids": [str(ref.result_ref_id) for ref in statement_refs],
                }
            )

    revision = FindingRevision(
        state_id=event.state_id,
        revision_id=event.new_revision_id,
        logical_finding_id=event.logical_finding_id,
        visitor_context_id=event.visitor_context_id,
        revision_no=parent.revision_no + 1,
        parent_revision_id=parent.revision_id,
        source="human_corrected",
        claim=correction.claim,
        kind=correction.kind,
        proposed_status=correction.proposed_status,
        rationale=content["rationale"],
        limitations=content["limitations"],
        next_questions=correction.next_questions,
        change_reason=event.reason,
        created_by_actor_id=event.actor_id,
        created_at=event.created_at,
    )
    db.add(revision)
    db.flush()
    db.add_all(citations + refs)
    db.flush()
    revision.is_sealed = True
    db.flush()
