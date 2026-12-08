"""Persistence commands used inside a caller-owned transaction with a verified actor."""

from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, model_validator
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from app.catalog import canonical_digest
from app.evidence import advance
from app.findings_schemas import CitationDraft, ProposalStatus, ShortText, StatementText
from app.findings_validation import resolve_pointer
from app.impact_classification import (
    Classification,
    ImpactInputs,
    assess_impact,
)
from app.impact_evidence import retained_impact_inputs
from app.models import (
    AIGenerationRequest,
    CaseEvidenceLink,
    EvidenceCitation,
    EvidenceRecord,
    EvidenceRequest,
    FindingImpactAssessment,
    FindingReviewEvent,
    FindingRevision,
    FindingRevisionCitation,
    FindingRevisionResultRef,
    Investigation,
    InvestigationState,
    LogicalFinding,
    RetrievalResult,
    RetrievalResultRecord,
    WorkingDraft,
    WorkspaceActor,
)
from app.visitor_sessions import AuthSession
from app.workspace_schemas import Schema


class ReviewConflict(ValueError):
    """A review command conflicts with persisted state."""

    def __init__(self, message: str, code: str = "REVIEW_CONFLICT"):
        super().__init__(message)
        self.code = code


class ReviewNotFound(LookupError):
    """The investigation or finding is outside the actor's workspace or missing."""


class ReviewInvalidDecision(ValueError):
    """A Lead decision requires additional or corrected input."""


class RevisionCitationInput(CitationDraft):
    source_key: str
    request_id: UUID | None = Field(default=None, strict=False)
    copied_from_citation_id: UUID | None = Field(default=None, strict=False)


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


class ImpactDecision(Schema):
    classification: Classification
    reason: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def check_reason(self):
        if self.reason is not None and not self.reason.strip():
            raise ValueError("Impact reason must be nonblank")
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
        "confirm_impact",
        "propose_correction",
        "publish_followup",
    ]
    idempotency_key: str = Field(min_length=1, max_length=128)
    reason: str | None = None
    follow_up_mode: Literal["manual", "ai"] | None = None
    correction: Correction | None = None
    bulk_batch_id: UUID | None = None
    impact_recommendation: ImpactDecision | None = None
    impact_confirmation: ImpactDecision | None = None

    @model_validator(mode="after")
    def check_command(self):
        if not self.idempotency_key.strip():
            raise ValueError("Idempotency key must have a nonblank value")
        if (self.action in {"propose_correction", "publish_followup"}) != (
            self.correction is not None
        ):
            raise ValueError("A successor payload is required only for revision creation")
        if self.impact_recommendation is not None and (
            self.action not in {"validate", "propose_correction"}
            or not self.impact_recommendation.reason
        ):
            raise ValueError(
                "An Engineer impact recommendation requires validation or correction and a reason"
            )
        if self.impact_confirmation is not None and self.action not in {
            "approve",
            "return_for_correction",
            "permanently_reject",
            "confirm_impact",
        }:
            raise ValueError("Impact confirmation requires a Lead decision")
        if self.action == "confirm_impact" and self.impact_confirmation is None:
            raise ValueError("A classification decision is required")
        return self


def revision_assessment(db: Session, revision: FindingRevision) -> FindingImpactAssessment | None:
    return db.scalar(
        select(FindingImpactAssessment)
        .where(
            FindingImpactAssessment.state_id == revision.state_id,
            FindingImpactAssessment.revision_id == revision.revision_id,
        )
        .execution_options(populate_existing=True)
    )


def prior_high_impact_revision(db: Session, revision: FindingRevision) -> UUID | None:
    return db.scalar(
        select(FindingRevision.revision_id)
        .join(
            FindingImpactAssessment,
            (FindingImpactAssessment.state_id == FindingRevision.state_id)
            & (FindingImpactAssessment.revision_id == FindingRevision.revision_id),
        )
        .where(
            FindingRevision.state_id == revision.state_id,
            FindingRevision.logical_finding_id == revision.logical_finding_id,
            FindingRevision.revision_no < revision.revision_no,
            FindingImpactAssessment.high_impact_origin.is_(True),
        )
        .order_by(FindingRevision.revision_no)
        .limit(1)
    )


def assessment_values(
    inputs: ImpactInputs,
    existing: FindingImpactAssessment | None,
    prior_high: UUID | None,
) -> dict:
    result = assess_impact(inputs)
    details = result.threshold_results
    if prior_high is not None:
        details["high_impact_origin_revision_id"] = str(prior_high)
    return {
        **result.model_dump(),
        "high_impact_origin": result.high_impact_origin
        or prior_high is not None
        or bool(existing and existing.high_impact_origin),
    }


def persist_system_impact(
    db: Session,
    *,
    workspace_id: UUID,
    investigation_id: UUID,
    state_id: UUID,
    revision_id: UUID,
    expected_draft_version: int,
    clock: Callable[[], datetime],
) -> FindingImpactAssessment:
    """Evaluate retained evidence with server policy in a caller-owned transaction."""
    lock_review_investigation(db, investigation_id, workspace_id)
    draft = db.get(WorkingDraft, investigation_id, populate_existing=True)
    if draft is None or draft.state_id != state_id:
        raise ReviewConflict("Stale draft state", "STALE_STATE")
    revision = db.get(FindingRevision, (state_id, revision_id), populate_existing=True)
    if revision is None or revision.visitor_context_id != workspace_id:
        raise ReviewNotFound("Finding revision not found")
    logical = db.get(
        LogicalFinding, (state_id, revision.logical_finding_id), populate_existing=True
    )
    if logical is None or logical.investigation_id != investigation_id:
        raise ReviewNotFound("Finding revision not found")
    if draft.draft_version != expected_draft_version:
        raise ReviewConflict("Stale draft version", "STALE_DRAFT_VERSION")
    if (
        logical.current_revision_id != revision_id
        or not revision.is_sealed
        or revision.is_superseded
        or revision.review_status != "awaiting_engineer_review"
    ):
        raise ReviewConflict("System assessment requires the current revision awaiting review")

    assessment, changed = refresh_system_impact(db, revision, logical.case_id)
    if changed:
        advance(draft, clock)
        db.flush()
    return assessment


def trusted_assessment_values(
    db: Session,
    revision: FindingRevision,
    case_id: str,
    existing: FindingImpactAssessment | None = None,
) -> dict:
    return assessment_values(
        retained_impact_inputs(db, revision, case_id),
        existing,
        prior_high_impact_revision(db, revision),
    )


def refresh_system_impact(
    db: Session, revision: FindingRevision, case_id: str
) -> tuple[FindingImpactAssessment, bool]:
    existing = revision_assessment(db, revision)
    values = trusted_assessment_values(db, revision, case_id, existing)
    if existing is not None:
        before = existing.threshold_results.copy()
        first_high = before.pop("first_high_impact", None)
        if values == {
            "ruleset_version": existing.ruleset_version,
            "system_classification": existing.system_classification,
            "trigger_hits": existing.trigger_hits,
            "threshold_results": before,
            "high_impact_origin": existing.high_impact_origin,
        }:
            return existing, False
        if first_high is None and existing.system_classification == "high_impact":
            first_high = {
                "ruleset_version": existing.ruleset_version,
                "trigger_hits": existing.trigger_hits,
                "threshold_results": before,
            }
        if first_high is not None:
            values["threshold_results"]["first_high_impact"] = first_high
        for key, value in values.items():
            setattr(existing, key, value)
        assessment = existing
    else:
        assessment = FindingImpactAssessment(
            state_id=revision.state_id, revision_id=revision.revision_id, **values
        )
        db.add(assessment)
    db.flush()
    return assessment, True


def lock_review_investigation(db: Session, investigation_id: UUID, workspace_id: UUID) -> None:
    # This lock is shared with evidence and finding generation writes.
    investigation = db.scalar(
        select(Investigation)
        .where(
            Investigation.investigation_id == investigation_id,
            Investigation.visitor_context_id == workspace_id,
        )
        .with_for_update()
    )
    if investigation is None:
        raise ReviewNotFound("Investigation not found")


def apply_impact_decision(
    db: Session, revision: FindingRevision, case_id: str, actor: AuthSession, command: ReviewCommand
) -> None:
    recommendation = command.impact_recommendation
    confirmation = command.impact_confirmation
    prior_high = (
        prior_high_impact_revision(db, revision)
        if command.action == "approve" or confirmation is not None
        else None
    )
    if recommendation is None and confirmation is None and prior_high is None:
        return
    if (recommendation is not None and actor.role != "engineer") or (
        (confirmation is not None or prior_high is not None) and actor.role != "lead"
    ):
        raise PermissionError("Impact decision requires the authorized reviewer role")

    assessment = revision_assessment(db, revision)
    if assessment is None:
        inputs = retained_impact_inputs(db, revision, case_id)
        values = assessment_values(inputs, None, prior_high)
        assessment = FindingImpactAssessment(
            state_id=revision.state_id, revision_id=revision.revision_id, **values
        )
        db.add(assessment)
    elif prior_high is not None and not assessment.high_impact_origin:
        assessment.high_impact_origin = True
        assessment.threshold_results = assessment.threshold_results | {
            "high_impact_origin_revision_id": str(prior_high)
        }
    if recommendation is not None:
        assessment.engineer_recommended_classification = recommendation.classification
        assessment.engineer_reason = recommendation.reason
    if confirmation is not None:
        if (
            confirmation.classification != assessment.system_classification
            and not confirmation.reason
        ):
            raise ReviewInvalidDecision("A Lead impact override requires a reason")
        assessment.lead_confirmed_classification = confirmation.classification
        assessment.lead_override_reason = confirmation.reason
    db.flush()


def latest_followup_intent(db: Session, revision: FindingRevision) -> FindingReviewEvent | None:
    return db.scalar(
        select(FindingReviewEvent)
        .where(
            FindingReviewEvent.state_id == revision.state_id,
            FindingReviewEvent.revision_id == revision.revision_id,
            FindingReviewEvent.event_type == "request_further_investigation",
        )
        .order_by(FindingReviewEvent.draft_version.desc())
        .limit(1)
    )


def review_key_events(investigation_id: UUID, actor_id: UUID, key: str):
    return (
        select(FindingReviewEvent)
        .join(InvestigationState, InvestigationState.state_id == FindingReviewEvent.state_id)
        .where(
            InvestigationState.investigation_id == investigation_id,
            FindingReviewEvent.actor_id == actor_id,
            FindingReviewEvent.idempotency_key == key,
        )
    )


def engineer_key_attempts(investigation_id: UUID, actor_id: UUID, key: str):
    return (
        select(AIGenerationRequest)
        .join(
            InvestigationState,
            InvestigationState.state_id == AIGenerationRequest.state_id,
        )
        .where(
            InvestigationState.investigation_id == investigation_id,
            AIGenerationRequest.generation_kind == "followup",
            AIGenerationRequest.budget["followup"]["actor_id"].as_string() == str(actor_id),
            AIGenerationRequest.budget["followup"]["key"].as_string() == key,
        )
    )


def lead_impact_decision(
    db: Session, revision: FindingRevision, actor: AuthSession, command: ReviewCommand
) -> tuple[ImpactDecision | None, UUID | None]:
    if actor.role != "lead":
        raise PermissionError("Lead role required")
    validation = db.scalar(
        select(FindingReviewEvent.actor_id).where(
            FindingReviewEvent.state_id == revision.state_id,
            FindingReviewEvent.revision_id == revision.revision_id,
            FindingReviewEvent.event_type == "validate",
        )
    )
    if (
        revision.review_status != "awaiting_lead_review"
        or revision.is_superseded
        or not revision.is_sealed
        or validation in (None, actor.actor_id)
        or revision.created_by_actor_id == actor.actor_id
    ):
        raise ReviewConflict(
            "Only a current, independently validated revision is eligible for Lead review",
            "INVALID_REVIEW_TRANSITION",
        )

    confirmation = command.impact_confirmation
    if command.action != "approve":
        return confirmation, None
    assessment = revision_assessment(db, revision)
    if assessment is None:
        raise ReviewConflict("Approval requires a stored assessment", "IMPACT_ASSESSMENT_REQUIRED")

    latest_confirmation = (
        select(FindingReviewEvent)
        .where(
            FindingReviewEvent.state_id == revision.state_id,
            FindingReviewEvent.revision_id == revision.revision_id,
            FindingReviewEvent.event_type == "confirm_impact",
        )
        .order_by(FindingReviewEvent.draft_version.desc())
        .limit(1)
    )
    high_origin = assessment.high_impact_origin or prior_high_impact_revision(db, revision)
    if command.bulk_batch_id is not None:
        if (
            high_origin
            or assessment.system_classification != "routine"
            or assessment.lead_confirmed_classification not in (None, "routine")
            or not db.scalar(
                select(
                    func.review_has_routine_engineer_validation(
                        revision.state_id, revision.logical_finding_id, revision.revision_id
                    )
                )
            )
            or assessment.trigger_hits != []
            or not isinstance(assessment.threshold_results, dict)
            or assessment.threshold_results.get("unresolved_rules", []) != []
            or assessment.threshold_results.get("input_quality", "sufficient") != "sufficient"
            or db.scalar(
                latest_confirmation.with_only_columns(
                    FindingReviewEvent.lead_decision_classification
                )
            )
            not in (None, "routine")
        ):
            raise ReviewConflict(
                "This finding requires individual review", "INDIVIDUAL_REVIEW_REQUIRED"
            )
        # The authenticated bulk request confirms each included routine system classification.
        return ImpactDecision(classification="routine"), None

    reused_event_id = None
    if confirmation is None:
        match = db.execute(
            latest_confirmation.add_columns(
                FindingReviewEvent.impact_snapshot
                == func.to_jsonb(FindingImpactAssessment.__table__.table_valued()),
            ).join(
                FindingImpactAssessment,
                (FindingImpactAssessment.state_id == FindingReviewEvent.state_id)
                & (FindingImpactAssessment.revision_id == FindingReviewEvent.revision_id),
            )
        ).one_or_none()
        if match is None or not match[1] or match[0].actor_id != actor.actor_id:
            raise ReviewConflict(
                "Approval requires an attributable Lead classification",
                "IMPACT_CONFIRMATION_REQUIRED",
            )
        prior = match[0]
        reused_event_id = prior.event_id
        confirmation = ImpactDecision(
            classification=prior.lead_decision_classification, reason=prior.lead_decision_reason
        )
    if confirmation.classification == "needs_assessment":
        raise ReviewConflict(
            "Resolve the impact classification before approving", "IMPACT_CONFIRMATION_REQUIRED"
        )
    if (high_origin or confirmation.classification == "high_impact") and not (
        command.reason and command.reason.strip()
    ):
        raise ReviewInvalidDecision("High-impact approval requires a written rationale")
    return confirmation, reused_event_id


def review_command_digest(command: ReviewCommand) -> str:
    payload = command.model_dump(mode="json")
    # Preserve the digest of existing commands without an impact decision.
    for key in ("impact_recommendation", "impact_confirmation", "follow_up_mode"):
        if payload[key] is None:
            del payload[key]
    return canonical_digest(payload)


def record_review(
    db: Session,
    actor: AuthSession,
    investigation_id: UUID,
    command: ReviewCommand,
    clock: Callable[[], datetime],
    *,
    engineer_workflow: bool = False,
    lead_workflow: bool = False,
    followup: AIGenerationRequest | None = None,
) -> FindingReviewEvent:
    """Append a decision or replay its event. PostgreSQL enforces roles and transitions."""
    lock_review_investigation(db, investigation_id, actor.visitor_context_id)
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
        raise ReviewConflict("Stale draft state", "STALE_STATE")
    key = (command.state_id, command.logical_finding_id)
    logical = db.get(LogicalFinding, key, populate_existing=True)
    if logical is None or logical.investigation_id != investigation_id:
        raise ReviewNotFound("Finding not found")

    if (command.action == "publish_followup") != (followup is not None):
        raise ValueError("Follow-up publication requires a completed generation")

    digest = review_command_digest(command)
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
            raise ReviewConflict(
                "Idempotency key already used with a different payload", "IDEMPOTENCY_KEY_REUSED"
            )
        return replay

    if engineer_workflow and followup is None:
        scope = (investigation_id, actor.actor_id, command.idempotency_key)
        if (
            db.scalar(review_key_events(*scope).limit(1)) is not None
            or db.scalar(engineer_key_attempts(*scope).limit(1)) is not None
        ):
            raise ReviewConflict(
                "Idempotency key already used for another Engineer command",
                "IDEMPOTENCY_KEY_REUSED",
            )

    if draft.draft_version != command.expected_draft_version:
        raise ReviewConflict("Stale draft version", "STALE_DRAFT_VERSION")
    if logical.current_revision_id != command.expected_revision_id:
        raise ReviewConflict("Stale finding revision", "STALE_FINDING_REVISION")
    revision = db.get(
        FindingRevision, (command.state_id, command.expected_revision_id), populate_existing=True
    )
    mode = None
    if command.action == "request_further_investigation":
        mode = command.follow_up_mode or ("manual" if engineer_workflow else None)
    elif followup is not None:
        mode = "ai"
    if engineer_workflow:
        if actor.role != "engineer":
            raise PermissionError("Engineer role required")
        if logical.is_permanently_rejected or revision.is_superseded or not revision.is_sealed:
            raise ReviewConflict(
                "Only the current active revision can be reviewed", "INVALID_REVIEW_TRANSITION"
            )
        change_mode = False
        if (
            command.action == "request_further_investigation"
            and revision.review_status == "needs_further_investigation"
            and command.follow_up_mode is not None
        ):
            prior = latest_followup_intent(db, revision)
            change_mode = prior is not None and prior.follow_up_mode != mode
        if (
            command.correction is None
            and revision.review_status != "awaiting_engineer_review"
            and not change_mode
        ):
            raise ReviewConflict(
                "Only a revision awaiting Engineer review accepts a decision",
                "INVALID_REVIEW_TRANSITION",
            )
    if command.action == "validate":
        check_citations(db, revision)
    if command.correction is not None:
        check_correction_evidence(db, logical, command.correction)
        if engineer_workflow and not correction_changes_revision(db, revision, command.correction):
            raise ReviewConflict("Correction does not change the revision", "NO_REVISION_CHANGE")

    # Keep an event, its projection, and any successor content in the same savepoint.
    # Deferred foreign keys verify the successor at the outer transaction's commit.
    new_revision_id = uuid4() if command.correction is not None else None
    confirmation = command.impact_confirmation
    reused_event_id = None
    if lead_workflow:
        # The assessment guard uses this revision lock too.
        db.refresh(revision, with_for_update=True)
        confirmation, reused_event_id = lead_impact_decision(db, revision, actor, command)
        command = command.model_copy(update={"impact_confirmation": confirmation})
    if command.bulk_batch_id is not None and confirmation is not None and actor.role != "lead":
        raise PermissionError("Impact decision requires the authorized reviewer role")
    correction_recommendation = (
        command.impact_recommendation if command.action == "propose_correction" else None
    )
    with db.begin_nested():
        # Leave previously decided assessments intact when superseding historical revisions.
        if engineer_workflow and (
            revision.review_status == "awaiting_engineer_review"
            or revision_assessment(db, revision) is None
        ):
            refresh_system_impact(db, revision, logical.case_id)
        # The bulk trigger checks the original assessment before applying its routine confirmation.
        if (
            correction_recommendation is None
            and reused_event_id is None
            and command.bulk_batch_id is None
        ):
            apply_impact_decision(db, revision, logical.case_id, actor, command)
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
                follow_up_mode=mode,
                successor_impact_recommendation=(
                    correction_recommendation.model_dump(mode="json")
                    if correction_recommendation is not None
                    else None
                ),
                lead_decision_session_id=actor.session_id if actor.role == "lead" else None,
                lead_decision_classification=confirmation.classification if confirmation else None,
                lead_decision_reason=confirmation.reason if confirmation else None,
                reused_impact_event_id=reused_event_id,
                bulk_batch_id=command.bulk_batch_id,
                idempotency_key=command.idempotency_key,
                request_digest=digest,
                draft_version=draft.draft_version + 1,
                created_at=clock(),
            )
            .returning(FindingReviewEvent)
        ).one()
        if command.correction is not None:
            successor = persist_correction(
                db, revision, event, command.correction, logical.case_id, followup=followup
            )
            if engineer_workflow and revision_assessment(db, successor) is None:
                refresh_system_impact(db, successor, logical.case_id)
            if correction_recommendation is not None:
                apply_impact_decision(db, successor, logical.case_id, actor, command)
    for projection in (draft, logical, revision):
        db.expire(projection)
    return event


def revision_citations(db: Session, revision: FindingRevision) -> list[FindingRevisionCitation]:
    return list(
        db.scalars(
            select(FindingRevisionCitation)
            .where(
                FindingRevisionCitation.state_id == revision.state_id,
                FindingRevisionCitation.revision_id == revision.revision_id,
            )
            .order_by(FindingRevisionCitation.ordinal)
        )
    )


def revision_result_refs(db: Session, revision: FindingRevision) -> list[FindingRevisionResultRef]:
    return list(
        db.scalars(
            select(FindingRevisionResultRef)
            .where(
                FindingRevisionResultRef.state_id == revision.state_id,
                FindingRevisionResultRef.revision_id == revision.revision_id,
            )
            .order_by(
                FindingRevisionResultRef.statement_kind,
                FindingRevisionResultRef.statement_index,
                FindingRevisionResultRef.request_id,
                FindingRevisionResultRef.source_key,
            )
        )
    )


def citation_value(db: Session, citation: FindingRevisionCitation) -> object:
    record = db.get(EvidenceRecord, (citation.state_id, citation.evidence_record_id))
    if record is None or record.source_key != citation.source_key:
        raise ValueError("Citation record is unavailable")
    return resolve_pointer(
        {"payload": record.payload, "timestamps": record.timestamps}, citation.pointer
    )


def check_citations(db: Session, revision: FindingRevision) -> None:
    citations = revision_citations(db, revision)
    if not citations:
        raise ValueError("Validation requires evidence citations")
    for citation in citations:
        citation_value(db, citation)


def correction_changes_revision(
    db: Session, revision: FindingRevision, correction: Correction
) -> bool:
    for field in ("claim", "kind", "proposed_status", "next_questions"):
        if getattr(revision, field) != getattr(correction, field):
            return True
    citations = revision_citations(db, revision)
    fields = ("source_key", "request_id", "evidence_record_id", "pointer", "role", "explanation")
    if [tuple(getattr(c, f) for f in fields) for c in citations] != [
        tuple(getattr(c, f) for f in fields) for c in correction.citations
    ]:
        return True

    ordinals = {str(c.citation_id): c.ordinal for c in citations}
    refs = {
        str(r.result_ref_id): (r.request_id, r.source_key)
        for r in revision_result_refs(db, revision)
    }
    for field in ("rationale", "limitations"):
        previous = [
            (
                row["text"],
                row["kind"],
                {ordinals[c] for c in row["citation_ids"]},
                {refs[r] for r in row["result_ref_ids"]},
            )
            for row in getattr(revision, field)
        ]
        proposed = [
            (
                row.text,
                row.kind,
                set(row.citation_ordinals),
                {(r.request_id, r.source_key) for r in row.results},
            )
            for row in getattr(correction, field)
        ]
        if previous != proposed:
            return True
    return False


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
    db: Session,
    parent: FindingRevision,
    event: FindingReviewEvent,
    correction: Correction,
    case_id: str,
    *,
    followup: AIGenerationRequest | None = None,
) -> FindingRevision:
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
        source="ai_followup" if followup else "human_corrected",
        origin_generation_id=followup.generation_id if followup else None,
        origin_evidence_request_id=followup.evidence_request_id if followup else None,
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
    if prior_high := prior_high_impact_revision(db, revision):
        inputs = retained_impact_inputs(db, revision, case_id)
        db.add(
            FindingImpactAssessment(
                state_id=revision.state_id,
                revision_id=revision.revision_id,
                **assessment_values(inputs, None, prior_high),
            )
        )
        db.flush()
    return revision
