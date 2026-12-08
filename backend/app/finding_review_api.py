"""Workspace-scoped finding review views and commands."""

from collections import Counter
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AfterValidator, Field, StringConstraints, TypeAdapter, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.routing import compile_path

from app.actor_auth import CurrentActor, authenticate_actor
from app.api_errors import APIError
from app.catalog import canonical_digest
from app.evidence import conflict, owned_draft, reconcile_overdue
from app.finding_review import (
    Correction,
    ImpactDecision,
    ResultReferenceInput,
    ReviewCommand,
    ReviewConflict,
    ReviewInvalidDecision,
    ReviewNotFound,
    RevisionCitationInput,
    RevisionStatement,
    citation_value,
    record_review,
    review_command_digest,
    review_key_events,
    revision_assessment,
    revision_citations,
    revision_result_refs,
    trusted_assessment_values,
)
from app.findings_schemas import ShortText, StoredBasis, SystemTime, storable_text
from app.impact_classification import Classification
from app.investigations import no_query_overrides, not_found
from app.models import FindingApprovalBatch, FindingReviewEvent, FindingRevision, LogicalFinding
from app.visitor_sessions import (
    COOKIE_NAME,
    DEV_HTTP_COOKIE_NAME,
    AuthSession,
    Clock,
    get_clock,
    get_session_token,
)
from app.workspace_schemas import LocalID, Schema, ThreadKind

router = APIRouter(prefix="/api/v1")
FINDINGS = "/investigations/{investigation_id}/findings"
FINDING = FINDINGS + "/{logical_finding_id}"
INVESTIGATION = "/investigations/{investigation_id}"
CORRECTIONS = FINDING + "/corrections"
CORRECTION_HTTP_PATH, _, _ = compile_path("/api/v1" + CORRECTIONS)
CORRECTION_BODY_LIMIT = 32 * 1024
BULK_APPROVAL = INVESTIGATION + "/lead/bulk-approve"
BULK_HTTP_PATH, _, _ = compile_path("/api/v1" + BULK_APPROVAL)
BULK_BODY_LIMIT = 32 * 1024
CORRECTION_RESULT_LIMIT = 48
ACTOR_COOKIE_SCHEMES = {
    "ActorSession": COOKIE_NAME,
    "DevelopmentActorSession": DEV_HTTP_COOKIE_NAME,
}

ReviewStatus = Literal[
    "awaiting_engineer_review",
    "needs_further_investigation",
    "validation_rejected",
    "awaiting_lead_review",
    "returned_for_correction",
    "approved",
    "permanently_rejected",
]
Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
    AfterValidator(storable_text),
]
IdempotencyKey = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    AfterValidator(storable_text),
]
ReviewClock = Annotated[Clock, Depends(get_clock)]


class ReviewErrorDetail(Schema):
    code: str
    message: str
    request_id: UUID
    retryable: bool
    details: dict


class ReviewError(Schema):
    error: ReviewErrorDetail


def review_openapi(description: str, *, mutation: bool = False, extra_errors: dict | None = None):
    responses = {
        401: {"description": "Actor-session cookie missing, invalid, or expired."},
        404: {"description": "Resource missing or outside the actor's workspace."},
        409: {
            "description": "Stale state, revision, or draft version, invalid transition, "
            "operation pending, or idempotency-key conflict."
        },
        422: {"description": "Invalid request or evidence reference."},
    }
    details: dict = {"security": [{scheme: []} for scheme in ACTOR_COOKIE_SCHEMES]}
    if mutation:
        responses[403] = {"description": "Engineer role or same-origin request checks failed."}
        responses[413] = {"description": "Request body exceeds 4 KiB."}
        responses[415] = {"description": "Request body must use application/json."}
        details["parameters"] = [
            {
                "in": "header",
                "name": name,
                "required": True,
                "schema": schema,
                "description": summary,
            }
            for name, schema, summary in (
                ("Origin", {"type": "string"}, "Must equal the configured public origin."),
                (
                    "X-OpsPilot-Request",
                    {"type": "string", "const": "1"},
                    "Same-origin application marker.",
                ),
            )
        ]
    responses.update(extra_errors or {})
    return {
        "description": description,
        "responses": {
            code: {"model": ReviewError, **response} for code, response in responses.items()
        },
        "openapi_extra": details,
    }


class ReviewQuery(Schema):
    state_id: UUID


class OverviewQuery(ReviewQuery):
    thread_kind: ThreadKind | None = None
    case_id: LocalID | None = None
    review_status: ReviewStatus | None = None


class AuditQuery(ReviewQuery):
    logical_finding_id: UUID | None = None


class Mutation(ReviewQuery):
    expected_draft_version: int = Field(ge=0, strict=True)
    idempotency_key: IdempotencyKey


class LeadConfirmation(ImpactDecision):
    reason: Reason | None = Field(
        default=None, description="Required for a classification override."
    )


class LeadDecision(Mutation):
    action: Literal["confirm_impact", "approve", "return_for_correction", "permanently_reject"]
    rationale: Reason | None = Field(
        default=None,
        description="Required for return, permanent rejection, and high-impact approval.",
    )
    impact_confirmation: LeadConfirmation | None = Field(
        default=None, description="Required for confirm_impact."
    )

    @model_validator(mode="after")
    def check_action(self):
        if (
            self.action in {"return_for_correction", "permanently_reject"}
            and self.rationale is None
        ):
            raise ValueError("This decision requires a rationale")
        if self.action == "confirm_impact" and (
            self.impact_confirmation is None or self.rationale is not None
        ):
            raise ValueError("Classification-only review requires only the impact confirmation")
        return self


class BulkApprovalItem(Schema):
    logical_finding_id: UUID
    expected_revision_id: UUID
    rationale: Reason | None = None


class BulkApproval(Mutation):
    items: list[BulkApprovalItem] = Field(min_length=1, max_length=10)
    shared_rationale: Reason | None = None

    @model_validator(mode="after")
    def distinct_findings(self):
        if len({item.logical_finding_id for item in self.items}) != len(self.items):
            raise ValueError("Each finding can appear only once in a batch")
        return self


class EngineerRecommendation(ImpactDecision):
    reason: Reason


class EngineerDecision(Mutation):
    action: Literal["validate", "request_further_investigation", "reject_validation"]
    reason: Reason | None = None
    follow_up_mode: Literal["manual", "ai"] | None = None
    impact_recommendation: EngineerRecommendation | None = None

    @model_validator(mode="after")
    def check_action(self):
        if self.action != "validate" and self.reason is None:
            raise ValueError("This decision requires a reason")
        if self.follow_up_mode is not None and self.action != "request_further_investigation":
            raise ValueError("Follow-up mode requires a request for further investigation")
        if self.impact_recommendation is not None and self.action != "validate":
            raise ValueError("An Engineer impact recommendation requires validation")
        return self


class CorrectionResultRef(ResultReferenceInput):
    statement_kind: Literal["rationale", "limitations"]
    statement_index: int = Field(ge=0, strict=True)


class EngineerCorrection(Mutation, Correction):
    expected_revision_id: UUID
    change_reason: Reason
    impact_recommendation: EngineerRecommendation | None = Field(
        default=None, description="Optional Engineer recommendation for the new revision."
    )
    rationale: list[RevisionStatement] = Field(min_length=1, max_length=8)
    limitations: list[RevisionStatement] = Field(default_factory=list, max_length=8)
    next_questions: list[ShortText] = Field(default_factory=list, max_length=8)
    citations: list[RevisionCitationInput] = Field(default_factory=list, max_length=24)
    result_refs: list[CorrectionResultRef] = Field(
        default_factory=list, max_length=CORRECTION_RESULT_LIMIT
    )

    @model_validator(mode="before")
    @classmethod
    def place_result_references(cls, payload):
        if not isinstance(payload, dict) or "result_refs" not in payload:
            return payload
        refs = TypeAdapter(list[CorrectionResultRef]).validate_python(payload["result_refs"])
        placed = dict(payload)
        for kind in {ref.statement_kind for ref in refs}:
            statements = payload.get(kind)
            if not isinstance(statements, list):
                raise ValueError("Result reference requires an existing statement")
            placed[kind] = list(statements)
        for ref in refs:
            statements = placed[ref.statement_kind]
            if ref.statement_index >= len(statements):
                raise ValueError("Result reference requires an existing statement")
            statement = statements[ref.statement_index]
            if not isinstance(statement, dict) or not isinstance(
                results := statement.get("results", []), list
            ):
                raise ValueError("Result reference requires a valid statement")
            statements[ref.statement_index] = statement | {
                "results": [*results, ref.model_dump(include={"request_id", "source_key"})]
            }
        return placed

    @model_validator(mode="after")
    def check_duplicate_references(self):
        statements = self.rationale + self.limitations
        if sum(len(statement.results) for statement in statements) > CORRECTION_RESULT_LIMIT:
            raise ValueError("Correction has too many statement result references")
        for statement in statements:
            results = {(result.request_id, result.source_key) for result in statement.results}
            if len(results) != len(statement.results) or len(
                set(statement.citation_ordinals)
            ) != len(statement.citation_ordinals):
                raise ValueError("A statement cannot repeat an evidence reference")
        return self


class ImpactSummary(Schema):
    assessment_id: UUID | None = Field(description="Null for a computed, unpersisted preview.")
    persisted: bool = True
    ruleset_version: str
    system_classification: Classification
    high_impact_origin: bool
    engineer_recommended_classification: Classification | None
    lead_confirmed_classification: Classification | None


class ImpactView(ImpactSummary):
    trigger_hits: list[str]
    threshold_results: dict
    engineer_reason: str | None
    lead_override_reason: str | None


class CitationView(Schema):
    citation_id: UUID
    ordinal: int
    request_id: UUID | None
    source_key: str
    evidence_record_id: str
    pointer: str
    role: Literal["supports", "contradicts", "context"]
    explanation: str
    copied_from_citation_id: UUID | None
    value: object = None
    broken: bool = False


class ResultRefView(Schema):
    result_ref_id: UUID
    request_id: UUID
    source_key: str
    statement_kind: Literal["rationale", "limitations"]
    statement_index: int
    explanation: str


class RevisionSummary(Schema):
    revision_id: UUID
    revision_no: int
    source: Literal["ai", "human_corrected", "ai_followup"]
    claim: str
    review_status: ReviewStatus
    pending_reviewer: Literal["engineer", "lead"] | None
    citation_count: int
    has_broken_citations: bool
    impact_assessment: ImpactSummary | None


class RevisionView(RevisionSummary):
    impact_assessment: ImpactView | None
    parent_revision_id: UUID | None
    origin_generation_id: UUID | None
    origin_proposal_id: UUID | None
    origin_evidence_request_id: UUID | None
    kind: Literal["observation", "hypothesis"]
    proposed_status: Literal["confirmed", "not_confirmed", "inconclusive"]
    rationale: list[StoredBasis]
    limitations: list[StoredBasis]
    next_questions: list[str]
    change_reason: str | None
    created_by_actor_id: UUID | None
    created_at: SystemTime
    is_superseded: bool
    superseded_at: SystemTime | None
    superseded_by_revision_id: UUID | None
    citations: list[CitationView]
    result_refs: list[ResultRefView]


class ReviewEventView(Schema):
    event_id: UUID
    logical_finding_id: UUID
    revision_id: UUID
    new_revision_id: UUID | None
    actor_id: UUID
    actor_role: Literal["engineer", "lead"]
    event_type: str
    prior_review_status: ReviewStatus
    new_review_status: ReviewStatus
    prior_superseded: bool
    new_superseded: bool
    reason: str | None
    lead_decision_classification: Classification | None
    lead_decision_reason: str | None
    bulk_batch_id: UUID | None
    follow_up_mode: Literal["manual", "ai"] | None
    impact_snapshot: dict | None
    successor_impact_recommendation: EngineerRecommendation | None = None
    draft_version: int
    created_at: SystemTime


class FindingSummary(Schema):
    logical_finding_id: UUID
    logical_finding_ref: str
    thread_kind: ThreadKind
    case_id: LocalID
    origin_finding_id: UUID | None
    current_revision: RevisionSummary


class DraftView(Schema):
    investigation_id: UUID
    state_id: UUID
    draft_version: int


class Overview(DraftView):
    counts_by_status: dict[ReviewStatus, int]
    findings: list[FindingSummary]


class Detail(DraftView):
    finding: FindingSummary
    revisions: list[RevisionView]
    audit_events: list[ReviewEventView]


class ReviewReceipt(DraftView):
    event: ReviewEventView


class AuditView(DraftView):
    audit_events: list[ReviewEventView]


class BulkResult(Schema):
    logical_finding_id: UUID
    expected_revision_id: UUID


class BulkApproved(BulkResult):
    outcome: Literal["approved"] = "approved"
    event: ReviewEventView


class BulkBlocked(BulkResult):
    outcome: Literal["blocked"] = "blocked"
    code: str
    message: str


class BulkReceipt(DraftView):
    batch_id: UUID
    results: list[Annotated[BulkApproved | BulkBlocked, Field(discriminator="outcome")]]


def revision_view(db: Session, revision: FindingRevision, case_id: str, *, full: bool = False):
    citations = []
    for citation in revision_citations(db, revision):
        view = CitationView.model_validate(citation, from_attributes=True)
        try:
            view.value = citation_value(db, citation)
        except ValueError:
            view.broken = True
        citations.append(view)
    assessment = revision_assessment(db, revision)
    impact = None
    if assessment is not None:
        impact = ImpactView.model_validate(assessment, from_attributes=True)
    elif not revision.is_superseded:
        impact = ImpactView(
            **trusted_assessment_values(db, revision, case_id),
            assessment_id=None,
            persisted=False,
            engineer_recommended_classification=None,
            engineer_reason=None,
            lead_confirmed_classification=None,
            lead_override_reason=None,
        )
    fields = {
        "pending_reviewer": {
            "awaiting_engineer_review": "engineer",
            "awaiting_lead_review": "lead",
            "needs_further_investigation": "engineer",
            "returned_for_correction": "engineer",
        }.get(revision.review_status),
        "citation_count": len(citations),
        "has_broken_citations": not citations or any(c.broken for c in citations),
        "impact_assessment": impact,
    }
    model = RevisionView if full else RevisionSummary
    if full:
        fields.update(
            citations=citations,
            result_refs=[
                ResultRefView.model_validate(ref, from_attributes=True)
                for ref in revision_result_refs(db, revision)
            ],
        )
    fields.update(
        {name: getattr(revision, name) for name in model.model_fields if name not in fields}
    )
    return model.model_validate(fields)


def finding_summary(logical: LogicalFinding, current: RevisionSummary) -> FindingSummary:
    return FindingSummary(
        **{
            name: getattr(logical, name)
            for name in FindingSummary.model_fields
            if name != "current_revision"
        },
        current_revision=current,
    )


def current_findings(investigation_id: UUID, state_id: UUID):
    return (
        select(LogicalFinding, FindingRevision)
        .join(
            FindingRevision,
            (FindingRevision.state_id == LogicalFinding.state_id)
            & (FindingRevision.revision_id == LogicalFinding.current_revision_id),
        )
        .where(
            LogicalFinding.state_id == state_id,
            LogicalFinding.investigation_id == investigation_id,
        )
        .order_by(
            LogicalFinding.thread_kind, LogicalFinding.case_id, LogicalFinding.logical_finding_ref
        )
    )


def finding_audit(db: Session, state_id: UUID, logical_finding_id: UUID | None):
    statement = select(FindingReviewEvent).where(FindingReviewEvent.state_id == state_id)
    if logical_finding_id is not None:
        statement = statement.where(FindingReviewEvent.logical_finding_id == logical_finding_id)
    return [
        ReviewEventView.model_validate(event, from_attributes=True)
        for event in db.scalars(statement.order_by(FindingReviewEvent.draft_version))
    ]


@router.get(
    FINDINGS,
    response_model=Overview,
    **review_openapi(
        "List the current findings in an owned investigation. Case and thread are filters. "
        "An unknown or unmatched case returns an empty collection."
    ),
)
def overview(
    investigation_id: UUID,
    query: Annotated[OverviewQuery, Query()],
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    with Session(request.app.state.engine) as db, db.begin():
        draft = owned_draft(db, request, investigation_id, clock, query.state_id)
        reconcile_overdue(db, draft, clock)
        statement = current_findings(investigation_id, draft.state_id)
        if query.thread_kind is not None:
            statement = statement.where(LogicalFinding.thread_kind == query.thread_kind)
        if query.case_id is not None:
            statement = statement.where(LogicalFinding.case_id == query.case_id)
        rows = db.execute(statement).all()
        result = Overview(
            investigation_id=investigation_id,
            state_id=draft.state_id,
            draft_version=draft.draft_version,
            counts_by_status=Counter(revision.review_status for _, revision in rows),
            findings=[
                finding_summary(logical, revision_view(db, revision, logical.case_id))
                for logical, revision in rows
                if query.review_status is None or query.review_status == revision.review_status
            ],
        )
        authenticate_actor(db, get_session_token(request), clock)
        return result


@router.get(
    FINDING,
    response_model=Detail,
    **review_openapi(
        "Read revision history, evidence and audit events. A missing current assessment is "
        "shown as a trusted read-only preview and persisted by a later review mutation."
    ),
)
def detail(
    investigation_id: UUID,
    logical_finding_id: UUID,
    query: Annotated[ReviewQuery, Query()],
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    with Session(request.app.state.engine) as db, db.begin():
        draft = owned_draft(db, request, investigation_id, clock, query.state_id)
        logical = db.get(LogicalFinding, (draft.state_id, logical_finding_id))
        if logical is None or logical.investigation_id != investigation_id:
            raise not_found()
        reconcile_overdue(db, draft, clock)
        revisions = [
            revision_view(db, revision, logical.case_id, full=True)
            for revision in db.scalars(
                select(FindingRevision)
                .where(
                    FindingRevision.state_id == draft.state_id,
                    FindingRevision.logical_finding_id == logical_finding_id,
                )
                .order_by(FindingRevision.revision_no)
            )
        ]
        result = Detail(
            investigation_id=investigation_id,
            state_id=draft.state_id,
            draft_version=draft.draft_version,
            revisions=revisions,
            finding=finding_summary(
                logical, next(r for r in revisions if r.revision_id == logical.current_revision_id)
            ),
            audit_events=finding_audit(db, draft.state_id, logical_finding_id),
        )
        authenticate_actor(db, get_session_token(request), clock)
        return result


@router.get(
    INVESTIGATION + "/lead-queue",
    response_model=Overview,
    **review_openapi(
        "List current revisions awaiting Lead review. Counts describe the queue.",
        extra_errors={
            403: {"description": "Same-workspace actor must be a Lead."},
            503: {"description": "Database is unavailable."},
        },
    ),
)
def lead_queue(
    investigation_id: UUID,
    query: Annotated[ReviewQuery, Query()],
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    with Session(request.app.state.engine) as db, db.begin():
        draft = owned_draft(
            db, request, investigation_id, clock, query.state_id, allowed_roles=("lead",)
        )
        reconcile_overdue(db, draft, clock)
        rows = db.execute(
            current_findings(investigation_id, draft.state_id).where(
                FindingRevision.review_status == "awaiting_lead_review",
                FindingRevision.is_sealed.is_(True),
                FindingRevision.is_superseded.is_(False),
                LogicalFinding.is_permanently_rejected.is_(False),
            )
        ).all()
        result = Overview(
            investigation_id=investigation_id,
            state_id=draft.state_id,
            draft_version=draft.draft_version,
            counts_by_status=Counter(revision.review_status for _, revision in rows),
            findings=[
                finding_summary(logical, revision_view(db, revision, logical.case_id))
                for logical, revision in rows
            ],
        )
        authenticate_actor(db, get_session_token(request), clock)
        return result


@router.get(
    INVESTIGATION + "/audit-events",
    response_model=AuditView,
    **review_openapi(
        "List review events in draft-version order, optionally for one finding.",
        extra_errors={503: {"description": "Database is unavailable."}},
    ),
)
def audit_events(
    investigation_id: UUID,
    query: Annotated[AuditQuery, Query()],
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    with Session(request.app.state.engine) as db, db.begin():
        draft = owned_draft(db, request, investigation_id, clock, query.state_id)
        if query.logical_finding_id is not None:
            logical = db.get(LogicalFinding, (draft.state_id, query.logical_finding_id))
            if logical is None or logical.investigation_id != investigation_id:
                raise not_found()
        reconcile_overdue(db, draft, clock)
        result = AuditView(
            investigation_id=investigation_id,
            state_id=draft.state_id,
            draft_version=draft.draft_version,
            audit_events=finding_audit(db, draft.state_id, query.logical_finding_id),
        )
        authenticate_actor(db, get_session_token(request), clock)
        return result


def review_receipt(investigation_id: UUID, event: FindingReviewEvent) -> ReviewReceipt:
    return ReviewReceipt(
        investigation_id=investigation_id,
        state_id=event.state_id,
        draft_version=event.draft_version,
        event=ReviewEventView.model_validate(event, from_attributes=True),
    )


def lead_write_context(db: Session, request: Request, investigation_id: UUID, clock: Clock):
    no_query_overrides(request)
    draft = owned_draft(db, request, investigation_id, clock, allowed_roles=("lead",))
    db.refresh(draft, with_for_update=True)
    actor = authenticate_actor(db, get_session_token(request), clock, lock=True)
    return draft, actor


def approval_batch(db: Session, investigation_id: UUID, actor: AuthSession, key: str):
    return db.scalar(
        select(FindingApprovalBatch).where(
            FindingApprovalBatch.investigation_id == investigation_id,
            FindingApprovalBatch.actor_id == actor.actor_id,
            FindingApprovalBatch.idempotency_key == key,
        )
    )


@router.post(
    FINDING + "/revisions/{revision_id}/lead-decision",
    response_model=ReviewReceipt,
    **review_openapi(
        "Use confirm_impact with impact_confirmation and omit rationale. "
        "Overrides require impact_confirmation.reason. Approval accepts explicit confirmation or "
        "reuses this Lead's prior confirmation of identical assessment content. "
        "Return and permanent rejection require rationale.",
        mutation=True,
        extra_errors={
            403: {"description": "Lead role or same-origin request checks failed."},
            503: {"description": "Database failure. Retry with the same key."},
        },
    ),
)
def lead_decision(
    investigation_id: UUID,
    logical_finding_id: UUID,
    revision_id: UUID,
    body: LeadDecision,
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    command = ReviewCommand(
        logical_finding_id=logical_finding_id,
        expected_revision_id=revision_id,
        reason=body.rationale,
        **body.model_dump(exclude={"rationale"}),
    )
    with Session(request.app.state.engine) as db, db.begin():
        draft, actor = lead_write_context(db, request, investigation_id, clock)
        scope = investigation_id, actor.actor_id, body.idempotency_key
        if approval_batch(db, investigation_id, actor, body.idempotency_key) is not None:
            raise conflict("IDEMPOTENCY_KEY_REUSED", draft)
        event = db.scalar(review_key_events(*scope).limit(1))
        if event is not None:
            if event.request_digest != review_command_digest(command):
                raise conflict("IDEMPOTENCY_KEY_REUSED", draft)
        else:
            try:
                event = record_review(
                    db, actor, investigation_id, command, clock, lead_workflow=True
                )
            except ReviewNotFound:
                raise not_found() from None
            except ReviewConflict as exc:
                raise APIError(
                    409,
                    exc.code,
                    str(exc),
                    details={"state_id": str(draft.state_id), "draft_version": draft.draft_version},
                ) from None
            except ReviewInvalidDecision as exc:
                raise APIError(422, "INVALID_LEAD_DECISION", str(exc)) from None
        authenticate_actor(db, get_session_token(request), clock)
        return review_receipt(investigation_id, event)


@router.post(
    BULK_APPROVAL,
    response_model=BulkReceipt,
    **review_openapi(
        "Confirm and approve up to ten routine revisions. Reports one outcome per requested item. "
        "Items requiring individual review are blocked. Exact retries replay the original receipt.",
        mutation=True,
        extra_errors={
            403: {"description": "Lead role or same-origin request checks failed."},
            413: {"description": "Request body exceeds 32 KiB."},
            503: {"description": "Database failure. Retry with the same key."},
        },
    ),
)
def bulk_approve(
    investigation_id: UUID,
    body: BulkApproval,
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    digest = canonical_digest(body.model_dump(mode="json"))
    with Session(request.app.state.engine) as db, db.begin():
        draft, actor = lead_write_context(db, request, investigation_id, clock)
        batch = approval_batch(db, investigation_id, actor, body.idempotency_key)
        if batch is not None:
            if batch.request_digest != digest:
                raise conflict("IDEMPOTENCY_KEY_REUSED", draft)
            authenticate_actor(db, get_session_token(request), clock)
            return BulkReceipt.model_validate(batch.receipt)
        scope = investigation_id, actor.actor_id, body.idempotency_key
        if db.scalar(review_key_events(*scope).limit(1)) is not None:
            raise conflict("IDEMPOTENCY_KEY_REUSED", draft)
        if draft.state_id != body.state_id:
            raise conflict("STALE_STATE", draft)
        if draft.draft_version != body.expected_draft_version:
            raise conflict("STALE_DRAFT_VERSION", draft)

        batch_id = uuid4()
        results: list[BulkApproved | BulkBlocked] = []
        for item in body.items:
            target = item.model_dump(exclude={"rationale"})
            command = ReviewCommand(
                state_id=body.state_id,
                expected_draft_version=draft.draft_version,
                action="approve",
                reason=item.rationale or body.shared_rationale,
                bulk_batch_id=batch_id,
                idempotency_key=body.idempotency_key,
                **target,
            )
            try:
                event = record_review(
                    db, actor, investigation_id, command, clock, lead_workflow=True
                )
            except ReviewNotFound:
                results.append(
                    BulkBlocked(**target, code="NOT_FOUND", message="Finding not found.")
                )
            except ReviewConflict as exc:
                results.append(BulkBlocked(**target, code=exc.code, message=str(exc)))
            else:
                results.append(
                    BulkApproved(
                        **target, event=ReviewEventView.model_validate(event, from_attributes=True)
                    )
                )

        receipt = BulkReceipt(
            investigation_id=investigation_id,
            state_id=draft.state_id,
            draft_version=draft.draft_version,
            batch_id=batch_id,
            results=results,
        )
        db.add(
            FindingApprovalBatch(
                batch_id=batch_id,
                investigation_id=investigation_id,
                actor_id=actor.actor_id,
                idempotency_key=body.idempotency_key,
                request_digest=digest,
                receipt=receipt.model_dump(mode="json"),
            )
        )
        db.flush()
        authenticate_actor(db, get_session_token(request), clock)
        return receipt


def run_review(
    request: Request, investigation_id: UUID, command: ReviewCommand, clock: Clock
) -> ReviewReceipt:
    no_query_overrides(request)
    with Session(request.app.state.engine) as db, db.begin():
        draft = owned_draft(
            db, request, investigation_id, clock, command.state_id, allowed_roles=("engineer",)
        )
        actor = authenticate_actor(db, get_session_token(request), clock, lock=True)
        try:
            event = record_review(
                db, actor, investigation_id, command, clock, engineer_workflow=True
            )
        except ReviewNotFound:
            raise not_found() from None
        except ReviewConflict as exc:
            raise APIError(
                409,
                exc.code,
                str(exc),
                details={"state_id": str(draft.state_id), "draft_version": draft.draft_version},
            ) from None
        except ValueError as exc:
            raise APIError(422, "INVALID_REVIEW_EVIDENCE", str(exc)) from None
        authenticate_actor(db, get_session_token(request), clock)
        return review_receipt(investigation_id, event)


@router.post(
    FINDING + "/revisions/{revision_id}/engineer-decision",
    response_model=ReviewReceipt,
    **review_openapi(
        "Validate, reject validation, or request further investigation. A new request defaults "
        "to manual when mode is omitted. To change mode, repeat the reasoned investigation "
        "decision with a different explicit mode while the same revision needs investigation.",
        mutation=True,
    ),
)
def decide(
    investigation_id: UUID,
    logical_finding_id: UUID,
    revision_id: UUID,
    payload: EngineerDecision,
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    command = ReviewCommand(
        **payload.model_dump(),
        logical_finding_id=logical_finding_id,
        expected_revision_id=revision_id,
    )
    return run_review(request, investigation_id, command, clock)


@router.post(
    CORRECTIONS,
    response_model=ReviewReceipt,
    status_code=201,
    **review_openapi(
        "Create a corrected revision awaiting Engineer review. An optional reasoned impact "
        "recommendation applies to the new revision and does not validate it. The JSON request "
        "body may contain up to 32 KiB of UTF-8 bytes. The schema also bounds collections "
        "and statement result references.",
        mutation=True,
        extra_errors={413: {"description": "Correction request body exceeds 32 KiB."}},
    ),
)
def correct(
    investigation_id: UUID,
    logical_finding_id: UUID,
    payload: EngineerCorrection,
    request: Request,
    actor: CurrentActor,
    clock: ReviewClock,
):
    command = ReviewCommand(
        **payload.model_dump(include=set(Mutation.model_fields) | {"expected_revision_id"}),
        logical_finding_id=logical_finding_id,
        action="propose_correction",
        reason=payload.change_reason,
        impact_recommendation=payload.impact_recommendation,
        correction=Correction.model_validate(
            payload.model_dump(include=set(Correction.model_fields))
        ),
    )
    return run_review(request, investigation_id, command, clock)
