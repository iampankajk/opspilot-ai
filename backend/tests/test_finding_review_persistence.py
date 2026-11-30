# ruff: noqa: F811 -- pytest injects imported shared fixtures.
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import StringIO
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema
from test_evidence import retrieve
from test_findings import enabled as enabled
from test_findings import generate, prepare, read
from test_investigations import Clock, bootstrap
from test_investigations import context as context

from app import findings
from app.finding_review import (
    Correction,
    ResultReferenceInput,
    ReviewCommand,
    ReviewConflict,
    ReviewNotFound,
    RevisionCitationInput,
    RevisionStatement,
    record_review,
)
from app.findings_provider import MockFindingsProvider
from app.main import create_app
from app.models import (
    ActorSession,
    AIGenerationRequest,
    CaseEvidenceLink,
    EvidenceRecord,
    Finding,
    FindingImpactAssessment,
    FindingReviewEvent,
    FindingRevision,
    FindingRevisionCitation,
    FindingRevisionResultRef,
    LogicalFinding,
    WorkingDraft,
    WorkspaceActor,
)
from app.visitor_sessions import AuthSession, get_clock


@pytest.fixture
def review(enabled):
    client, connection, _, clock, _ = enabled
    workspace = prepare(client)
    result = generate(client, workspace)
    assert result.status_code == 201, result.text
    engineer = AuthSession.model_validate(client.get("/api/v1/auth/session").json())
    state_id = UUID(workspace["state_id"])
    investigation_id = UUID(workspace["investigation_id"])
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db, db.begin():
        lead_actor = WorkspaceActor(
            visitor_context_id=engineer.visitor_context_id,
            actor_ref="test-lead",
            display_name="Test Lead",
            role="lead",
        )
        db.add(lead_actor)
        db.flush()
        lead = engineer.model_copy(update={"actor_id": lead_actor.actor_id, "role": "lead"})
        # Select a finding with an actual evidence locator for validation.
        logical = db.scalar(
            select(LogicalFinding)
            .join(
                FindingRevisionCitation,
                (FindingRevisionCitation.state_id == LogicalFinding.state_id)
                & (FindingRevisionCitation.revision_id == LogicalFinding.current_revision_id),
            )
            .where(LogicalFinding.state_id == state_id)
        )
        yield db, clock, engineer, lead, investigation_id, logical
        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def review_command(db, logical, action, **overrides):
    return ReviewCommand(
        **(
            {
                "state_id": logical.state_id,
                "logical_finding_id": logical.logical_finding_id,
                "expected_revision_id": logical.current_revision_id,
                "expected_draft_version": db.get(
                    WorkingDraft, logical.investigation_id
                ).draft_version,
                "action": action,
                "idempotency_key": str(uuid4()),
            }
            | overrides
        )
    )


def correction_from_origin(db, logical, **overrides):
    citation = db.scalar(
        select(FindingRevisionCitation)
        .where(
            FindingRevisionCitation.state_id == logical.state_id,
            FindingRevisionCitation.revision_id == logical.current_revision_id,
        )
        .order_by(FindingRevisionCitation.ordinal)
    )
    return Correction(
        claim="Updated evidence finding",
        kind="observation",
        proposed_status="inconclusive",
        rationale=[
            RevisionStatement(
                text="Grounded correction",
                kind="evidence_statement",
                citation_ordinals=[0],
            ),
        ],
        citations=[
            RevisionCitationInput(
                source_key=citation.source_key,
                evidence_record_id=citation.evidence_record_id,
                request_id=citation.request_id,
                pointer=citation.pointer,
                role=citation.role,
                explanation=citation.explanation,
                copied_from_citation_id=citation.copied_from_citation_id,
            ).model_copy(update=overrides),
        ],
    )


def test_approved_revision_retains_approval_and_successor_requires_fresh_review(review):
    db, clock, engineer, lead, investigation, logical = review

    def act(actor, action, **values):
        return record_review(
            db, actor, investigation, review_command(db, logical, action, **values), clock
        )

    original = logical.current_revision_id
    validate = act(engineer, "validate")
    approved = act(lead, "approve")
    correction = act(
        engineer,
        "propose_correction",
        reason="New evidence",
        correction=correction_from_origin(db, logical),
    )
    old = db.get(FindingRevision, (logical.state_id, original))
    new = db.get(FindingRevision, (logical.state_id, logical.current_revision_id))
    assert validate.new_review_status == "awaiting_lead_review"
    assert approved.prior_review_status == "awaiting_lead_review"
    assert (old.review_status, old.is_superseded, old.superseded_by_revision_id) == (
        "approved",
        True,
        new.revision_id,
    )
    assert correction.new_superseded and correction.new_revision_id == new.revision_id
    assert correction.prior_review_status == correction.new_review_status == "approved"
    assert new.review_status == "awaiting_engineer_review"
    assert new.revision_no == 2 and new.parent_revision_id == old.revision_id
    assert new.created_by_actor_id == engineer.actor_id and new.is_sealed
    copied_id = UUID(new.rationale[0]["citation_ids"][0])
    copied = db.get(FindingRevisionCitation, (logical.state_id, copied_id))
    assert copied.revision_id == new.revision_id and copied.copied_from_citation_id is not None
    with pytest.raises(IntegrityError, match="Invalid finding review action"):
        act(lead, "approve")
    with pytest.raises(ReviewConflict, match="revision"):
        act(lead, "approve", expected_revision_id=old.revision_id)
    act(engineer, "validate")
    assert act(lead, "approve").revision_id == new.revision_id


@pytest.mark.parametrize(
    ("action", "status", "actor"),
    [
        ("request_further_investigation", "needs_further_investigation", "engineer"),
        ("reject_validation", "validation_rejected", "engineer"),
        ("return_for_correction", "returned_for_correction", "lead"),
        ("permanently_reject", "permanently_rejected", "lead"),
    ],
)
def test_review_alternatives_require_reason_and_enforce_permanent_rejection(
    review, action, status, actor
):
    db, clock, engineer, lead, investigation, logical = review
    revision_id = logical.current_revision_id
    correction = correction_from_origin(db, logical)
    if actor == "lead":
        record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    reviewer = lead if actor == "lead" else engineer
    wrong_reviewer = engineer if actor == "lead" else lead
    command = review_command(db, logical, action, reason="Evidence needs attention")
    with pytest.raises(IntegrityError, match="Invalid finding review action"):
        record_review(db, wrong_reviewer, investigation, command, clock)
    with pytest.raises(IntegrityError, match="requires a reason"):
        record_review(
            db, reviewer, investigation, command.model_copy(update={"reason": " \t"}), clock
        )
    event = record_review(db, reviewer, investigation, command, clock)
    assert event.new_review_status == status
    assert logical.is_permanently_rejected == (action == "permanently_reject")
    next_command = review_command(
        db,
        logical,
        "propose_correction",
        correction=correction,
        reason="Corrected finding",
    )
    if action == "permanently_reject":
        with pytest.raises(IntegrityError, match="Only the active revision"):
            record_review(db, engineer, investigation, next_command, clock)
        assert logical.current_revision_id == revision_id
    else:
        correction_event = record_review(db, engineer, investigation, next_command, clock)
        assert correction_event.new_revision_id == logical.current_revision_id
        assert db.get(FindingRevision, (logical.state_id, revision_id)).review_status == status


def test_stale_and_retried_actions_use_draft_version_revision_and_payload_digest(review):
    db, clock, engineer, lead, investigation, logical = review
    command = review_command(db, logical, "validate")
    first = record_review(db, engineer, investigation, command, clock)
    lead_command = review_command(db, logical, "approve")
    correction = record_review(
        db,
        engineer,
        investigation,
        review_command(
            db,
            logical,
            "propose_correction",
            correction=correction_from_origin(db, logical),
            reason="Revised while awaiting Lead",
        ),
        clock,
    )
    assert record_review(db, engineer, investigation, command, clock).event_id == first.event_id
    with pytest.raises(ReviewConflict, match="different payload"):
        record_review(
            db, engineer, investigation, command.model_copy(update={"reason": "edit"}), clock
        )
    with pytest.raises(ReviewConflict, match="draft version"):
        record_review(db, lead, investigation, lead_command, clock)
    assert db.get(WorkingDraft, investigation).draft_version == correction.draft_version
    assert (
        db.scalar(
            select(func.count())
            .select_from(FindingReviewEvent)
            .where(FindingReviewEvent.state_id == logical.state_id)
        )
        == 2
    )


def test_impact_origin_is_latched_and_snapshotted_with_approval(review):
    db, clock, engineer, lead, investigation, logical = review
    assessment = FindingImpactAssessment(
        state_id=logical.state_id,
        revision_id=logical.current_revision_id,
        ruleset_version="test",
        system_classification="high_impact",
        trigger_hits=["test"],
        threshold_results={"baseline": "insufficient_data"},
        high_impact_origin=True,
    )
    db.add(assessment)
    db.flush()
    with pytest.raises(IntegrityError, match="clear high impact origin"), db.begin_nested():
        assessment.high_impact_origin = False
        db.flush()
    assessment.lead_confirmed_classification = "routine"
    assessment.lead_override_reason = "Independently scoped to a routine incident"
    db.flush()
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    command = review_command(db, logical, "approve")
    with pytest.raises(IntegrityError, match="requires a reason"):
        record_review(db, lead, investigation, command, clock)
    approval = record_review(
        db,
        lead,
        investigation,
        command.model_copy(update={"reason": "Reviewed critical trigger"}),
        clock,
    )
    assert approval.impact_snapshot["high_impact_origin"] is True
    assert approval.impact_snapshot["lead_confirmed_classification"] == "routine"
    assert approval.impact_snapshot["threshold_results"]["baseline"] == "insufficient_data"


def review_projection(db, logical):
    state_id, finding_id = logical.state_id, logical.logical_finding_id
    return db.execute(
        text("""
            SELECT to_jsonb(l), to_jsonb(d),
                (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.revision_no)
                 FROM finding_revisions r
                 WHERE r.state_id = l.state_id AND r.logical_finding_id = l.logical_finding_id),
                (SELECT jsonb_agg(to_jsonb(e) ORDER BY e.draft_version)
                 FROM finding_review_events e
                 WHERE e.state_id = l.state_id AND e.logical_finding_id = l.logical_finding_id),
                (SELECT jsonb_agg(to_jsonb(c) ORDER BY c.citation_id)
                 FROM finding_revision_citations c JOIN finding_revisions r
                    USING (state_id, revision_id)
                 WHERE r.state_id = l.state_id AND r.logical_finding_id = l.logical_finding_id),
                (SELECT jsonb_agg(to_jsonb(s) ORDER BY s.result_ref_id)
                 FROM finding_revision_result_refs s JOIN finding_revisions r
                    USING (state_id, revision_id)
                 WHERE r.state_id = l.state_id AND r.logical_finding_id = l.logical_finding_id)
            FROM logical_findings l JOIN working_drafts d USING (state_id, investigation_id)
            WHERE l.state_id = :state AND l.logical_finding_id = :finding
        """),
        {"state": state_id, "finding": finding_id},
    ).one()


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ("pointer", "Missing evidence field"),
        ("record", "outside the finding's case"),
        ("source", "unavailable in the finding's state and source"),
        ("citation_request", "outside the finding's completed case requests"),
        ("result_request", "outside the finding's completed case requests"),
        ("result_source", "outside the finding's completed case requests"),
        ("origin", "Citation does not match its origin"),
    ],
)
def test_invalid_correction_evidence_is_rejected_atomically(review, enabled, invalid, message):
    db, clock, engineer, _, investigation, logical = review
    client, _, _, _, _ = enabled
    draft = db.get(WorkingDraft, investigation)
    response = retrieve(
        client,
        {
            "investigation_id": str(investigation),
            "state_id": str(logical.state_id),
            "draft_version": draft.draft_version,
        },
        "possible_duplicates",
        "case-duplicate-001",
    )
    assert response.status_code == 200, response.text
    db.refresh(draft)
    foreign_request = UUID(response.json()["evidence_request_id"])
    foreign_record = db.execute(
        select(EvidenceRecord.evidence_record_id, EvidenceRecord.source_key)
        .join(
            CaseEvidenceLink,
            (CaseEvidenceLink.state_id == EvidenceRecord.state_id)
            & (CaseEvidenceLink.evidence_record_id == EvidenceRecord.evidence_record_id),
        )
        .where(
            CaseEvidenceLink.state_id == logical.state_id,
            CaseEvidenceLink.case_id == "case-duplicate-001",
            CaseEvidenceLink.evidence_record_id.not_in(
                select(CaseEvidenceLink.evidence_record_id).where(
                    CaseEvidenceLink.state_id == logical.state_id,
                    CaseEvidenceLink.case_id == logical.case_id,
                )
            ),
        )
        .limit(1)
    ).one()
    updates = {
        "pointer": {"pointer": "/payload/missing"},
        "record": {
            "evidence_record_id": foreign_record.evidence_record_id,
            "source_key": foreign_record.source_key,
        },
        "source": {"source_key": "wrong-source"},
        "citation_request": {"request_id": foreign_request},
        "origin": {"copied_from_citation_id": uuid4()},
    }
    correction = correction_from_origin(db, logical, **updates.get(invalid, {}))
    if invalid == "citation_request":
        correction.citations[0].copied_from_citation_id = None
    if invalid in {"result_request", "result_source"}:
        citation = correction.citations[0]
        correction.rationale[0].results = [
            ResultReferenceInput(
                request_id=foreign_request if invalid == "result_request" else citation.request_id,
                source_key=citation.source_key if invalid == "result_request" else "wrong-source",
            )
        ]
    command = review_command(
        db,
        logical,
        "propose_correction",
        reason="Correction",
        correction=correction,
    )
    before = review_projection(db, logical)
    with pytest.raises(ValueError, match=message):
        record_review(db, engineer, investigation, command, clock)
    assert review_projection(db, logical) == before


def test_correction_write_failure_rolls_back_audit_and_projections(review):
    db, clock, engineer, _, investigation, logical = review
    correction = correction_from_origin(db, logical)
    citation = correction.citations[0]
    result = ResultReferenceInput(request_id=citation.request_id, source_key=citation.source_key)
    correction.rationale[0].results = [result, result]
    command = review_command(
        db, logical, "propose_correction", reason="Correction", correction=correction
    )
    before = review_projection(db, logical)
    with pytest.raises(IntegrityError, match="uq_revision_result_statement"):
        record_review(db, engineer, investigation, command, clock)
    assert review_projection(db, logical) == before

    correction.rationale[0].results = [result]
    event = record_review(db, engineer, investigation, command, clock)
    assert (
        db.scalar(
            select(FindingRevisionResultRef).where(
                FindingRevisionResultRef.state_id == logical.state_id,
                FindingRevisionResultRef.revision_id == event.new_revision_id,
            )
        ).request_id
        == result.request_id
    )


def insert_sql_correction_event(db, clock, engineer, logical, successor, reason):
    db.execute(
        text("""
            INSERT INTO finding_review_events (
                state_id, event_id, logical_finding_id, revision_id, visitor_context_id,
                actor_id, actor_role, event_type, draft_version, created_at, new_revision_id, reason
            ) VALUES (
                :state, gen_random_uuid(), :finding, :revision, :workspace,
                :actor, 'engineer', 'propose_correction', :version, :created, :successor, :reason
            )
        """),
        {
            "state": logical.state_id,
            "finding": logical.logical_finding_id,
            "revision": logical.current_revision_id,
            "workspace": engineer.visitor_context_id,
            "actor": engineer.actor_id,
            "version": db.get(
                WorkingDraft, logical.investigation_id, populate_existing=True
            ).draft_version
            + 1,
            "created": clock(),
            "successor": successor,
            "reason": reason,
        },
    )


def test_direct_sql_cannot_reuse_revision_one_as_revision_two_successor(review):
    db, clock, engineer, _, investigation, logical = review
    original = logical.current_revision_id
    record_review(
        db,
        engineer,
        investigation,
        review_command(
            db,
            logical,
            "propose_correction",
            reason="New evidence",
            correction=correction_from_origin(db, logical),
        ),
        clock,
    )
    revision_two = logical.current_revision_id
    assert revision_two != original
    before = review_projection(db, logical)
    with pytest.raises(IntegrityError, match="successor must be a new revision"), db.begin_nested():
        insert_sql_correction_event(db, clock, engineer, logical, original, "Reuse")
    assert review_projection(db, logical) == before


def test_two_sequential_corrections_pass_deferred_checks_in_one_transaction(review):
    db, clock, engineer, _, investigation, logical = review
    original_id = logical.current_revision_id
    events = [
        record_review(
            db,
            engineer,
            investigation,
            review_command(
                db,
                logical,
                "propose_correction",
                reason=reason,
                correction=correction_from_origin(db, logical),
            ),
            clock,
        )
        for reason in ("First correction", "Second correction")
    ]
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

    revision_ids = [original_id, *(event.new_revision_id for event in events)]
    revisions = [db.get(FindingRevision, (logical.state_id, rev)) for rev in revision_ids]
    assert [revision.revision_no for revision in revisions] == [1, 2, 3]
    assert [revision.parent_revision_id for revision in revisions] == [None, *revision_ids[:2]]
    assert [revision.superseded_by_revision_id for revision in revisions] == [
        *revision_ids[1:],
        None,
    ]
    assert [revision.is_superseded for revision in revisions] == [True, True, False]
    assert [event.revision_id for event in events] == revision_ids[:2]
    assert events[1].draft_version == events[0].draft_version + 1
    assert logical.current_revision_id == revision_ids[2]
    assert db.get(WorkingDraft, investigation).draft_version == events[1].draft_version


def test_pending_finding_cannot_be_reparented_to_completed_generation(review):
    db, _, _, _, _, logical = review
    completed = db.get(
        FindingRevision, (logical.state_id, logical.current_revision_id)
    ).origin_generation_id
    pending = uuid4()
    db.execute(
        text("""
        INSERT INTO ai_generation_requests
        SELECT (jsonb_populate_record(
            NULL::ai_generation_requests,
            to_jsonb(g) || jsonb_build_object(
                'generation_id', CAST(:pending AS uuid), 'status', 'pending',
                'finished_at', NULL, 'normalized_output', NULL
            )
        )).*
        FROM ai_generation_requests g WHERE g.state_id = :state AND g.generation_id = :completed
        """),
        {"state": logical.state_id, "pending": pending, "completed": completed},
    )
    unpublished = Finding(
        state_id=logical.state_id,
        generation_id=pending,
        thread_kind=logical.thread_kind,
        logical_finding_ref="unpublished",
        claim="Unpublished fixture",
        kind="observation",
    )
    db.add(unpublished)
    db.flush()
    before = review_projection(db, logical)
    with (
        pytest.raises(IntegrityError, match="AI origin parent keys are immutable") as error,
        db.begin_nested(),
    ):
        db.execute(
            text(
                "UPDATE findings SET generation_id = :completed "
                "WHERE state_id = :state AND finding_id = :finding"
            ),
            {"completed": completed, "state": logical.state_id, "finding": unpublished.finding_id},
        )
    assert error.value.orig.diag.column_name == "generation_id"
    db.refresh(unpublished)
    assert unpublished.generation_id == pending
    assert db.get(AIGenerationRequest, (logical.state_id, completed)).status == "completed"
    assert review_projection(db, logical) == before


EMBEDDED_REFERENCE_ATTACKS = [
    ("unused_citation", "Evidence statement requires a revision reference"),
    ("dangling_citation", "Embedded citation does not belong to this revision"),
    ("cross_revision_citation", "Embedded citation does not belong to this revision"),
    ("dangling_result", "Embedded result reference does not belong to this statement"),
    ("cross_revision_result", "Embedded result reference does not belong to this statement"),
    ("wrong_statement_kind", "Embedded result reference does not belong to this statement"),
    ("wrong_statement_index", "Embedded result reference does not belong to this statement"),
    ("malformed_citation_id", "Embedded revision reference must be a UUID"),
    ("embedded_next_question", "Revision next questions must contain only text"),
]


def embedded_reference_payload(attack, citation_id, result_id, foreign_citation, foreign_result):
    statement = {
        "text": "Evidence review",
        "kind": "evidence_statement",
        "citation_ids": [str(citation_id)],
        "result_ref_ids": [str(result_id)],
    }
    rationale, limitations, next_questions = [statement], [], []
    if attack == "unused_citation":
        statement["citation_ids"] = []
        statement["result_ref_ids"] = []
    elif attack == "dangling_citation":
        statement["citation_ids"] = [str(uuid4())]
    elif attack == "cross_revision_citation":
        statement["citation_ids"] = [str(foreign_citation)]
    elif attack == "dangling_result":
        statement["result_ref_ids"] = [str(uuid4())]
    elif attack == "cross_revision_result":
        statement["result_ref_ids"] = [str(foreign_result)]
    elif attack in {"wrong_statement_kind", "wrong_statement_index"}:
        destination = limitations if attack == "wrong_statement_kind" else rationale
        destination.append(statement | {"text": "Wrong statement"})
        statement["result_ref_ids"] = []
    elif attack == "malformed_citation_id":
        statement["citation_ids"] = ["not-a-uuid"]
    elif attack == "embedded_next_question":
        next_questions = [statement]
    return tuple(map(json.dumps, (rationale, limitations, next_questions)))


@pytest.mark.parametrize(("attack", "message"), EMBEDDED_REFERENCE_ATTACKS)
def test_direct_sql_sealing_rejects_invalid_embedded_refs_atomically(review, attack, message):
    db, clock, engineer, _, investigation, logical = review
    correction = correction_from_origin(db, logical)
    evidence = correction.citations[0]
    correction.rationale[0].results = [
        ResultReferenceInput(request_id=evidence.request_id, source_key=evidence.source_key)
    ]
    prior_event = record_review(
        db,
        engineer,
        investigation,
        review_command(db, logical, "propose_correction", correction=correction, reason="Valid"),
        clock,
    )
    state = logical.state_id
    prior = db.get(FindingRevision, (state, prior_event.new_revision_id))
    citation_id, result_id, successor = uuid4(), uuid4(), uuid4()
    foreign_citation = UUID(prior.rationale[0]["citation_ids"][0])
    foreign_result = UUID(prior.rationale[0]["result_ref_ids"][0])
    rationale, limitations, questions = embedded_reference_payload(
        attack, citation_id, result_id, foreign_citation, foreign_result
    )
    values = {
        "state": state,
        "successor": successor,
        "predecessor": prior.revision_id,
        "reason": "Direct SQL",
        "actor": engineer.actor_id,
        "created": clock(),
        "rationale": rationale,
        "limitations": limitations,
        "questions": questions,
        "citation": citation_id,
        "result": result_id,
        "foreign_citation": foreign_citation,
        "foreign_result": foreign_result,
    }
    before = review_projection(db, logical)
    with pytest.raises(IntegrityError, match=message) as error, db.begin_nested():
        insert_sql_correction_event(db, clock, engineer, logical, successor, values["reason"])
        db.execute(
            text("""
            INSERT INTO finding_revisions (
                state_id, revision_id, logical_finding_id, visitor_context_id, revision_no,
                parent_revision_id, source, claim, kind, proposed_status, rationale, limitations,
                next_questions, change_reason, created_by_actor_id, created_at
            )
            SELECT state_id, :successor, logical_finding_id, visitor_context_id, revision_no + 1,
                revision_id, 'human_corrected', claim, kind, proposed_status,
                CAST(:rationale AS jsonb), CAST(:limitations AS jsonb), CAST(:questions AS jsonb),
                :reason, :actor, :created
            FROM finding_revisions WHERE state_id = :state AND revision_id = :predecessor
        """),
            values,
        )
        db.execute(
            text("""
            INSERT INTO finding_revision_citations (
                state_id, revision_id, citation_id, request_id, source_key, evidence_record_id,
                pointer, role, explanation, ordinal, copied_from_citation_id
            )
            SELECT state_id, :successor, :citation, request_id, source_key, evidence_record_id,
                pointer, role, explanation, ordinal, copied_from_citation_id
            FROM finding_revision_citations
            WHERE state_id = :state AND citation_id = :foreign_citation
        """),
            values,
        )
        db.execute(
            text("""
            INSERT INTO finding_revision_result_refs (
                state_id, revision_id, result_ref_id, request_id, source_key,
                statement_kind, statement_index, explanation
            )
            SELECT state_id, :successor, :result, request_id, source_key,
                statement_kind, statement_index, explanation
            FROM finding_revision_result_refs
            WHERE state_id = :state AND result_ref_id = :foreign_result
        """),
            values,
        )
        db.execute(
            text("""
            UPDATE finding_revisions SET is_sealed = true
            WHERE state_id = :state AND revision_id = :successor
        """),
            values,
        )
    assert error.value.orig.sqlstate == "23514"
    assert review_projection(db, logical) == before


def test_approved_evidence_and_ai_origin_are_immutable(review):
    db, clock, engineer, lead, investigation, logical = review
    for actor, action in ((engineer, "validate"), (lead, "approve")):
        record_review(db, actor, investigation, review_command(db, logical, action), clock)
    before = review_projection(db, logical)
    revision = db.get(FindingRevision, (logical.state_id, logical.current_revision_id))
    citation = db.scalar(
        select(FindingRevisionCitation).where(
            FindingRevisionCitation.state_id == logical.state_id,
            FindingRevisionCitation.revision_id == logical.current_revision_id,
        )
    )
    values = {
        "state": logical.state_id,
        "record": citation.evidence_record_id,
        "request": citation.request_id,
        "source": citation.source_key,
        "case": logical.case_id,
        "finding": logical.origin_finding_id,
        "proposal": revision.origin_proposal_id,
        "generation": revision.origin_generation_id,
        "citation": citation.copied_from_citation_id,
    }
    for statement in (
        "UPDATE evidence_records SET payload = '{}' "
        "WHERE state_id = :state AND evidence_record_id = :record",
        "DELETE FROM case_evidence_links "
        "WHERE state_id = :state AND case_id = :case AND evidence_record_id = :record",
        "UPDATE retrieval_results SET limitations = '[]' "
        "WHERE state_id = :state AND request_id = :request AND source_key = :source",
        "UPDATE findings SET claim = 'changed' WHERE state_id = :state AND finding_id = :finding",
        "UPDATE ai_proposals SET rationale = '[]' "
        "WHERE state_id = :state AND proposal_id = :proposal",
        "UPDATE ai_generation_requests SET normalized_output = '{}' "
        "WHERE state_id = :state AND generation_id = :generation",
        "UPDATE evidence_citations SET explanation = 'changed' "
        "WHERE state_id = :state AND citation_id = :citation",
        """
        INSERT INTO evidence_citations (
            state_id, citation_id, proposal_id, request_id, source_key, evidence_record_id,
            pointer, role, explanation, ordinal
        )
        SELECT state_id, gen_random_uuid(), proposal_id, request_id, source_key, evidence_record_id,
               pointer, role, explanation, 7
        FROM evidence_citations WHERE state_id = :state AND citation_id = :citation
        """,
    ):
        with pytest.raises(IntegrityError, match="provenance is immutable"), db.begin_nested():
            db.execute(text(statement), values)
    assert review_projection(db, logical) == before


def test_database_enforces_workspace_role_and_audit_immutability(review):
    db, clock, engineer, _, investigation, logical = review
    invalid_actor = engineer.model_copy(update={"visitor_context_id": uuid4()})
    validate = review_command(db, logical, "validate")
    with pytest.raises(ReviewNotFound):
        record_review(db, invalid_actor, investigation, validate, clock)

    for field, value in (("actor_role", "lead"), ("actor_id", uuid4())):
        values = {
            "state_id": logical.state_id,
            "event_id": uuid4(),
            "finding_id": logical.logical_finding_id,
            "revision_id": logical.current_revision_id,
            "workspace_id": logical.visitor_context_id,
            "actor_id": engineer.actor_id,
            "actor_role": "engineer",
            "draft_version": validate.expected_draft_version + 1,
            "created_at": clock(),
        } | {field: value}
        with (
            pytest.raises(IntegrityError, match="requires an active workspace actor"),
            db.begin_nested(),
        ):
            db.execute(
                text("""
                INSERT INTO finding_review_events (
                    state_id, event_id, logical_finding_id, revision_id, visitor_context_id,
                    actor_id, actor_role, event_type, draft_version, created_at
                ) VALUES (
                    :state_id, :event_id, :finding_id, :revision_id, :workspace_id,
                    :actor_id, :actor_role, 'validate', :draft_version, :created_at
                )
            """),
                values,
            )

    event = record_review(db, engineer, investigation, validate, clock)
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for statement in (
        "UPDATE finding_review_events SET reason = 'rewritten' WHERE state_id = :state",
        "DELETE FROM finding_review_events WHERE state_id = :state",
        "TRUNCATE finding_review_events",
        "UPDATE finding_revisions SET claim = 'rewritten' WHERE state_id = :state",
        "UPDATE finding_revisions SET review_status = 'approved' WHERE state_id = :state",
        "UPDATE finding_revision_citations SET pointer = '/payload/other' WHERE state_id = :state",
        """
        INSERT INTO finding_revision_citations (
            state_id, citation_id, revision_id, source_key, evidence_record_id,
            pointer, role, explanation, ordinal
        )
        SELECT state_id, gen_random_uuid(), revision_id, source_key, evidence_record_id,
               pointer, role, explanation, ordinal + 10
        FROM finding_revision_citations WHERE state_id = :state
        """,
    ):
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(text(statement), {"state": event.state_id})


def test_generation_slots_allow_only_targeted_followups(review, enabled):
    db, clock, engineer, _, investigation, logical = review
    client, _, _, _, _ = enabled
    workspace = {"investigation_id": str(investigation), "state_id": str(logical.state_id)}
    original = read(client, workspace).json()

    def new_generation(kind, target, *, pending=False):
        generation_id = uuid4()
        db.execute(
            text("""
                INSERT INTO ai_generation_requests
                SELECT (jsonb_populate_record(
                    NULL::ai_generation_requests,
                    to_jsonb(g) || jsonb_build_object(
                        'generation_id', CAST(:generation_id AS uuid),
                        'generation_kind', CAST(:kind AS text),
                        'follow_up_of_logical_finding_id', CAST(:target AS uuid)
                    ) || CASE WHEN :pending THEN jsonb_build_object(
                        'status', 'pending', 'finished_at', NULL, 'normalized_output', NULL
                    ) ELSE '{}'::jsonb END
                )).*
                FROM ai_generation_requests g
                WHERE g.state_id = :state AND g.generation_kind = 'initial'
            """),
            {
                "kind": kind,
                "target": target,
                "state": logical.state_id,
                "generation_id": generation_id,
                "pending": pending,
            },
        )
        return generation_id

    with pytest.raises(IntegrityError, match="uq_ai_generation_completed_scope"), db.begin_nested():
        pending = new_generation("initial", None, pending=True)
        db.execute(
            text("""
                UPDATE ai_generation_requests n
                SET status = 'completed', finished_at = g.finished_at,
                    normalized_output = g.normalized_output
                FROM ai_generation_requests g
                WHERE n.state_id = :state AND n.generation_id = :pending
                  AND g.state_id = n.state_id AND g.generation_kind = 'initial'
                  AND g.status = 'completed'
            """),
            {"state": logical.state_id, "pending": pending},
        )
    with pytest.raises(IntegrityError, match="eligible current revision"), db.begin_nested():
        new_generation("followup", logical.logical_finding_id)
    record_review(
        db,
        engineer,
        investigation,
        review_command(db, logical, "request_further_investigation", reason="Gather more evidence"),
        clock,
    )
    with pytest.raises(IntegrityError, match="eligible current revision"), db.begin_nested():
        new_generation("followup", uuid4())
    new_generation("followup", logical.logical_finding_id)
    new_generation("followup", logical.logical_finding_id)
    updated = read(client, workspace).json()
    assert updated.pop("request_id") != original.pop("request_id")
    assert updated == original | {
        "draft_version": db.get(WorkingDraft, investigation).draft_version
    }


def test_database_rejects_completed_insert_and_incomplete_initial_publication(review, enabled):
    db, _, _, _, investigation, logical = review
    client, _, _, _, _ = enabled
    other_scope = ("possible_duplicates", "case-duplicate-001")
    workspace = {
        "investigation_id": str(investigation),
        "state_id": str(logical.state_id),
        "draft_version": db.get(WorkingDraft, investigation).draft_version,
    }
    response = retrieve(client, workspace, *other_scope)
    assert response.status_code == 200, response.text
    generation_id = uuid4()
    values = {
        "state": logical.state_id,
        "new_generation": generation_id,
        "case": other_scope[1],
        "thread": other_scope[0],
        "request": UUID(response.json()["evidence_request_id"]),
    }
    clone = text("""
        INSERT INTO ai_generation_requests
        SELECT (jsonb_populate_record(
            NULL::ai_generation_requests,
            to_jsonb(g) || jsonb_build_object(
                'generation_id', CAST(:new_generation AS uuid),
                'case_id', CAST(:case AS text), 'thread_kind', CAST(:thread AS text),
                'evidence_request_id', CAST(:request AS uuid)
            ) || CASE WHEN :pending THEN jsonb_build_object(
                'status', 'pending', 'finished_at', NULL, 'normalized_output', NULL
            ) ELSE '{}'::jsonb END
        )).*
        FROM ai_generation_requests g
        WHERE g.state_id = :state AND g.status = 'completed' AND g.generation_kind = 'initial'
    """)
    with pytest.raises(IntegrityError, match="must complete from pending"), db.begin_nested():
        db.execute(clone, values | {"pending": False})
    assert db.get(AIGenerationRequest, (logical.state_id, generation_id)) is None

    db.execute(clone, values | {"pending": True})
    before = review_projection(db, logical)
    with pytest.raises(IntegrityError, match="missing or has extra findings"), db.begin_nested():
        db.execute(
            text("""
            UPDATE ai_generation_requests n
            SET status = 'completed', finished_at = g.finished_at,
                normalized_output = g.normalized_output
            FROM ai_generation_requests g
            WHERE n.state_id = :state AND n.generation_id = :new_generation
              AND g.state_id = n.state_id AND g.status = 'completed'
        """),
            values,
        )
    generation = db.get(AIGenerationRequest, (logical.state_id, generation_id))
    assert generation.status == "pending"
    assert generation.finished_at is None and generation.normalized_output is None
    assert review_projection(db, logical) == before
    assert (
        db.scalar(
            select(func.count())
            .select_from(FindingRevision)
            .where(FindingRevision.origin_generation_id == generation_id)
        )
        == 0
    )


def insert_extra_initial_relationship(connection, state, relationship):
    if relationship == "case":
        return connection.scalar(
            text("""
                WITH original AS (
                    SELECT state_id, finding_id, thread_kind, case_id
                    FROM finding_cases WHERE state_id = :state ORDER BY finding_id LIMIT 1
                ), extra_case AS (
                    INSERT INTO payment_cases
                    SELECT (jsonb_populate_record(NULL::payment_cases, to_jsonb(p)
                        || '{"case_id":"review-extra-case","case_reference":"Review extra case"}')
                    ).*
                    FROM payment_cases p JOIN original o USING (state_id, case_id)
                    RETURNING state_id, case_id
                ), extra_thread AS (
                    INSERT INTO case_threads (state_id, case_id, thread_kind)
                    SELECT c.state_id, c.case_id, o.thread_kind
                    FROM extra_case c JOIN original o USING (state_id)
                    RETURNING state_id, case_id, thread_kind
                )
                INSERT INTO finding_cases (state_id, finding_id, case_id, thread_kind)
                SELECT t.state_id, o.finding_id, t.case_id, t.thread_kind
                FROM extra_thread t JOIN original o USING (state_id)
                RETURNING case_id
            """),
            {"state": state},
        )
    return connection.scalar(
        text("""
            INSERT INTO assessment_result_refs (
                state_id, result_ref_id, proposal_id, request_id, source_key,
                statement_kind, statement_index, explanation
            )
            SELECT p.state_id, gen_random_uuid(), p.proposal_id, r.request_id, r.source_key,
                'rationale', 0, p.rationale -> 0 ->> 'text'
            FROM ai_proposals p JOIN retrieval_results r ON r.state_id = p.state_id
                AND r.request_id = p.evidence_request_id
            WHERE p.state_id = :state AND NOT EXISTS (
                SELECT 1 FROM assessment_result_refs ar
                WHERE ar.state_id = p.state_id AND ar.proposal_id = p.proposal_id
                  AND ar.statement_kind = 'rationale' AND ar.statement_index = 0
                  AND ar.source_key = r.source_key
            )
            ORDER BY p.proposal_id, r.source_key LIMIT 1
            RETURNING result_ref_id
        """),
        {"state": state},
    )


def review_publication_counts(connection, state):
    return {
        table: connection.scalar(
            text(f"SELECT count(*) FROM {table} WHERE state_id = :state"), {"state": state}
        )
        for table in (
            "findings",
            "finding_cases",
            "ai_proposals",
            "evidence_citations",
            "assessment_result_refs",
            "logical_findings",
            "finding_revisions",
            "finding_revision_citations",
            "finding_revision_result_refs",
            "finding_review_events",
        )
    }


@pytest.mark.parametrize("relationship", ["case", "result"])
def test_initial_completion_rejects_extra_relationship_and_retries_atomically(
    enabled, monkeypatch, relationship
):
    client, connection, _, _, _ = enabled
    workspace = prepare(client)
    state = UUID(workspace["state_id"])
    publish = findings.publish

    def publish_with_invalid_attempt(db, operation, output, clock):
        with pytest.raises(
            IntegrityError, match="publication does not match its normalized output"
        ):
            with db.begin_nested():
                publish(db, operation, output, clock)
                assert insert_extra_initial_relationship(db.connection(), state, relationship)
                db.flush()

        # Only the pending generation survives. The retry republishes the same attempt.
        assert operation.status == "pending"
        assert operation.finished_at is None and operation.normalized_output is None
        assert not any(review_publication_counts(db.connection(), state).values())
        publish(db, operation, output, clock)

    monkeypatch.setattr(findings, "publish", publish_with_invalid_attempt)
    response = generate(client, workspace)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["findings"] and result["generation_status"] == "completed"
    assert read(client, workspace).json()["findings"] == result["findings"]
    with Session(bind=connection) as db:
        generation = db.scalars(
            select(AIGenerationRequest).where(AIGenerationRequest.state_id == state)
        ).one()
        assert str(generation.generation_id) == result["successful_generation_id"]
    counts = review_publication_counts(connection, state)
    for table in ("findings", "finding_cases", "logical_findings", "finding_revisions"):
        assert counts[table] == len(result["findings"])
    assert counts["assessment_result_refs"] == counts["finding_revision_result_refs"] == 0


@pytest.mark.parametrize("empty", [False, True], ids=["ordinary", "empty"])
def test_valid_initial_publication_matches_legacy_findings_get(enabled, empty):
    client, connection, app, _, _ = enabled
    if empty:
        app.state.findings_provider.transform = lambda result, _: replace(
            result,
            output_json=json.dumps(
                {
                    "schema_version": "task5.v1",
                    "findings": [],
                    "no_findings_reason": "no_assessable_claims",
                }
            ),
        )
    workspace = prepare(client)
    response = generate(client, workspace)
    assert response.status_code == 201, response.text
    result = response.json()
    assert bool(result["findings"]) is not empty
    restored = read(client, workspace).json()
    assert restored["generation_status"] == "completed"
    assert restored["findings"] == result["findings"]
    assert restored["no_findings_reason"] == ("no_assessable_claims" if empty else None)
    counts = review_publication_counts(connection, UUID(workspace["state_id"]))
    for table in ("findings", "finding_cases", "logical_findings", "finding_revisions"):
        assert counts[table] == len(result["findings"])
    if empty:
        assert not any(counts.values())


def with_statement_result_refs(result, bundle, kinds=("rationale", "limitations")):
    output = json.loads(result.output_json)
    source = bundle["evidence"]["source_outcomes"][0]["source_key"]
    for finding in output["findings"]:
        for kind in kinds:
            if finding[kind]:
                finding[kind][0]["result_source_keys"] = [source]
    return replace(result, output_json=json.dumps(output))


def change_result_explanation(connection, state, kind):
    return connection.execute(
        text("""
            WITH original AS (
                SELECT result_ref_id, explanation FROM assessment_result_refs
                WHERE state_id = :state AND statement_kind = :kind
                ORDER BY result_ref_id LIMIT 1
            )
            UPDATE assessment_result_refs ref
            SET explanation = original.explanation || ' '
            FROM original
            WHERE ref.state_id = :state AND ref.result_ref_id = original.result_ref_id
            RETURNING ref.result_ref_id, original.explanation
        """),
        {"state": state, "kind": kind},
    ).one()


def assert_exact_result_explanations(connection, state):
    rows = connection.execute(
        text("""
            SELECT ar.statement_kind, ar.explanation, rr.explanation,
                (CASE WHEN ar.statement_kind = 'rationale' THEN p.rationale ELSE p.limitations END)
                    -> ar.statement_index ->> 'text' AS statement_text
            FROM assessment_result_refs ar
            JOIN ai_proposals p USING (state_id, proposal_id)
            JOIN finding_revision_result_refs rr ON rr.state_id = ar.state_id
                AND rr.result_ref_id = ar.result_ref_id AND rr.revision_id = p.proposal_id
            WHERE ar.state_id = :state
        """),
        {"state": state},
    ).all()
    assert {kind for kind, *_ in rows} == {"rationale", "limitations"}
    assert all(legacy == copied == statement for _, legacy, copied, statement in rows)


@pytest.mark.parametrize("kind", ["rationale", "limitations"])
def test_initial_completion_rejects_mismatched_explanation_and_retries(enabled, monkeypatch, kind):
    client, connection, app, _, _ = enabled
    app.state.findings_provider.transform = with_statement_result_refs
    workspace = prepare(client)
    state = UUID(workspace["state_id"])
    publish = findings.publish

    def publish_with_invalid_attempt(db, operation, output, clock):
        with (
            pytest.raises(
                IntegrityError, match="Result reference explanation differs from statement text"
            ) as error,
            db.begin_nested(),
        ):
            publish(db, operation, output, clock)
            change_result_explanation(db.connection(), state, kind)
            db.flush()
        assert f"statement={kind}[0]" in error.value.orig.diag.message_detail
        assert operation.status == "pending"
        assert operation.finished_at is None and operation.normalized_output is None
        assert not any(review_publication_counts(db.connection(), state).values())
        publish(db, operation, output, clock)

    monkeypatch.setattr(findings, "publish", publish_with_invalid_attempt)
    response = generate(client, workspace)
    assert response.status_code == 201, response.text
    with Session(bind=connection) as db:
        generation = db.scalars(
            select(AIGenerationRequest).where(AIGenerationRequest.state_id == state)
        ).one()
        assert str(generation.generation_id) == response.json()["successful_generation_id"]
    assert_exact_result_explanations(connection, state)
    assert read(client, workspace).json()["findings"] == response.json()["findings"]


def test_concurrent_retries_commit_one_event(database):
    engine, settings = database
    app = create_app(settings.model_copy(update={"ai_findings_enabled": True}))
    clock = Clock()
    app.dependency_overrides[get_clock] = lambda: clock
    with TestClient(app, base_url="https://localhost:3000") as client:
        app.state.findings_provider = MockFindingsProvider()
        bootstrap(client)
        workspace = prepare(client)
        response = generate(client, workspace)
        assert response.status_code == 201, response.text
        actor = AuthSession.model_validate(client.get("/api/v1/auth/session").json())
    state, investigation = UUID(workspace["state_id"]), UUID(workspace["investigation_id"])
    with Session(engine) as db:
        logical = db.scalar(
            select(LogicalFinding)
            .join(
                FindingRevisionCitation,
                (FindingRevisionCitation.state_id == LogicalFinding.state_id)
                & (FindingRevisionCitation.revision_id == LogicalFinding.current_revision_id),
            )
            .where(LogicalFinding.state_id == state)
        )
        command = review_command(db, logical, "validate")

    ready = Barrier(3, timeout=5)

    def attempt(payload):
        ready.wait()
        try:
            with Session(engine) as db, db.begin():
                return record_review(db, actor, investigation, payload, clock).event_id
        except ReviewConflict:
            return None

    competing = command.model_copy(
        update={
            "action": "reject_validation",
            "idempotency_key": "competing",
            "reason": "Insufficient",
        }
    )
    # Either action may win. Its retry must replay, and the other action must conflict.
    with ThreadPoolExecutor(max_workers=3) as workers:
        event_ids = list(workers.map(attempt, [command, command, competing]))
    if event_ids[0] is None:
        assert event_ids[1] is None and event_ids[2] is not None
    else:
        assert event_ids[0] == event_ids[1] and event_ids[2] is None
    with Session(engine) as db:
        events = db.scalars(
            select(FindingReviewEvent).where(FindingReviewEvent.state_id == state)
        ).all()
        assert len(events) == 1
        assert (
            db.get(WorkingDraft, investigation).draft_version == command.expected_draft_version + 1
        )


def migration_sql(direction, versions):
    buffer = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=buffer)
    getattr(command, direction)(config, versions, sql=True)
    # Keep migration DDL within the existing test transaction and its disposable data.
    return "\n".join(
        line for line in buffer.getvalue().splitlines() if line not in {"BEGIN;", "COMMIT;"}
    )


@pytest.fixture
def migration_schema(database, monkeypatch):
    engine, settings = database
    schema_name = f"review_migration_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema_name))
    url = engine.url.update_query_dict({"options": f"-csearch_path={schema_name}"})
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    scoped = create_engine(url, hide_parameters=True)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    try:
        yield scoped, settings, config
    finally:
        scoped.dispose()
        with engine.begin() as connection:
            connection.execute(DropSchema(schema_name, cascade=True))


@pytest.fixture
def populated_review_schema(migration_schema, monkeypatch, request):
    scoped, settings, config = migration_schema
    command.upgrade(config, "head")
    monkeypatch.setattr("app.main.build_engine", lambda settings: scoped)
    app = create_app(settings.model_copy(update={"ai_findings_enabled": True}))

    class SourceOutcomeProvider(MockFindingsProvider):
        async def generate(self, bundle, *, timeout):
            result = await super().generate(bundle, timeout=timeout)
            return with_statement_result_refs(
                result, bundle, getattr(request, "param", ("rationale",))
            )

    with TestClient(app, base_url="https://localhost:3000") as client:
        app.state.findings_provider = SourceOutcomeProvider()
        bootstrap(client)
        workspace = prepare(client)
        result = generate(client, workspace)
        assert result.status_code == 201, result.text
    return scoped, config, UUID(workspace["state_id"])


def test_migration_downgrade_and_populated_upgrade_preserve_legacy_graph(populated_review_schema):
    scoped, config, state = populated_review_schema
    tables = [
        "findings",
        "finding_cases",
        "ai_proposals",
        "evidence_citations",
        "assessment_result_refs",
        "ai_generation_requests",
    ]

    def legacy_snapshot(connection):
        return {
            table: connection.scalars(
                text(f"""
                    SELECT to_jsonb(source) -
                        ARRAY['generation_kind', 'follow_up_of_logical_finding_id']
                    FROM {table} source WHERE state_id = :state
                    ORDER BY to_jsonb(source)::text
                """),
                {"state": state},
            ).all()
            for table in tables
        }

    with scoped.connect() as connection:
        expected = legacy_snapshot(connection)
    assert all(expected.values())
    command.downgrade(config, "0006_actor_auth")
    with scoped.connect() as connection:
        assert legacy_snapshot(connection) == expected
        assert connection.scalar(text("SELECT to_regclass('logical_findings')")) is None
    command.upgrade(config, "head")
    with scoped.connect() as connection:
        assert legacy_snapshot(connection) == expected
    with Session(scoped) as db:
        with pytest.raises(IntegrityError, match="are retained"), db.begin_nested():
            db.execute(
                text("DELETE FROM finding_revision_result_refs WHERE state_id = :state"),
                {"state": state},
            )
        revisions = db.scalars(
            select(FindingRevision).where(FindingRevision.state_id == state)
        ).all()
        assert len(revisions) == len(expected["findings"])
        proposals = {UUID(p["proposal_id"]): p for p in expected["ai_proposals"]}
        for revision in revisions:
            proposal = proposals[revision.revision_id]
            assert revision.review_status == "awaiting_engineer_review"
            assert revision.source == "ai" and revision.revision_no == 1 and revision.is_sealed
            assert revision.rationale == proposal["rationale"]
            assert revision.limitations == proposal["limitations"]
            assert revision.next_questions == proposal["next_questions"]
        citations = db.scalars(
            select(FindingRevisionCitation).where(FindingRevisionCitation.state_id == state)
        ).all()
        assert {str(c.copied_from_citation_id) for c in citations} == {
            c["citation_id"] for c in expected["evidence_citations"]
        }
        refs = db.scalars(
            select(FindingRevisionResultRef).where(FindingRevisionResultRef.state_id == state)
        ).all()
        assert {str(ref.result_ref_id) for ref in refs} == {
            ref["result_ref_id"] for ref in expected["assessment_result_refs"]
        }
        assert (
            db.scalar(
                select(func.count())
                .select_from(FindingReviewEvent)
                .where(FindingReviewEvent.state_id == state)
            )
            == 0
        )


def test_repeatable_read_cannot_overwrite_newly_approved_evidence(populated_review_schema):
    scoped, _, state = populated_review_schema
    with scoped.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
        record, source, original_payload, finding = stale.execute(
            text("""
                SELECT e.evidence_record_id, e.source_key, e.payload, l.logical_finding_id
                FROM logical_findings l JOIN case_evidence_links c USING (state_id, case_id)
                JOIN evidence_records e USING (state_id, evidence_record_id)
                WHERE l.state_id = :state AND e.payload <> '{}'::jsonb
                  AND NOT EXISTS (
                      SELECT 1 FROM finding_revision_citations rc
                      WHERE rc.state_id = e.state_id
                        AND rc.evidence_record_id = e.evidence_record_id
                  )
                ORDER BY l.logical_finding_id, e.evidence_record_id LIMIT 1
            """),
            {"state": state},
        ).one()
        payload_field = next(iter(original_payload)).replace("~", "~0").replace("/", "~1")
        clock = Clock()
        with Session(scoped) as db, db.begin():
            logical = db.get(LogicalFinding, (state, finding))
            actor, actor_session = db.execute(
                select(WorkspaceActor, ActorSession)
                .join(ActorSession, ActorSession.actor_id == WorkspaceActor.actor_id)
                .where(
                    WorkspaceActor.visitor_context_id == logical.visitor_context_id,
                    WorkspaceActor.role == "engineer",
                )
            ).one()
            engineer = AuthSession(
                session_id=actor_session.session_id,
                visitor_context_id=actor.visitor_context_id,
                actor_id=actor.actor_id,
                actor_ref=actor.actor_ref,
                display_name=actor.display_name,
                role="engineer",
                expires_at=actor_session.expires_at,
            )
            lead_actor = WorkspaceActor(
                visitor_context_id=logical.visitor_context_id,
                actor_ref="test-lead",
                display_name="Test Lead",
                role="lead",
            )
            db.add(lead_actor)
            db.flush()
            lead = engineer.model_copy(update={"actor_id": lead_actor.actor_id, "role": "lead"})
            correction = Correction(
                claim="Newly cited evidence",
                kind="observation",
                proposed_status="inconclusive",
                rationale=[
                    RevisionStatement(
                        text="An uncited case record supplies the evidence",
                        kind="evidence_statement",
                        citation_ordinals=[0],
                    )
                ],
                citations=[
                    RevisionCitationInput(
                        source_key=source,
                        evidence_record_id=record,
                        pointer=f"/payload/{payload_field}",
                        role="supports",
                        explanation="Retain this evidence",
                    )
                ],
            )

            def act(actor, action, **overrides):
                return record_review(
                    db,
                    actor,
                    logical.investigation_id,
                    review_command(db, logical, action, **overrides),
                    clock,
                )

            event = act(
                engineer, "propose_correction", correction=correction, reason="New evidence"
            )
            approved_revision = event.new_revision_id
            act(engineer, "validate")
            act(lead, "approve")

        # The first connection still sees the original snapshot after the approval commits.
        assert (
            stale.scalar(
                text(
                    "SELECT count(*) FROM finding_revision_citations "
                    "WHERE state_id = :state AND revision_id = :revision"
                ),
                {"state": state, "revision": approved_revision},
            )
            == 0
        )
        with pytest.raises(DBAPIError) as error:
            stale.execute(
                text(
                    "UPDATE evidence_records SET payload = '{}' "
                    "WHERE state_id = :state AND evidence_record_id = :record"
                ),
                {"state": state, "record": record},
            )
        assert error.value.orig.sqlstate == "40001"
        stale.rollback()

    with Session(scoped) as db:
        assert db.get(EvidenceRecord, (state, record)).payload == original_payload
        assert db.get(LogicalFinding, (state, finding)).current_revision_id == approved_revision
        assert db.get(FindingRevision, (state, approved_revision)).review_status == "approved"
        citation = db.scalar(
            select(FindingRevisionCitation).where(
                FindingRevisionCitation.state_id == state,
                FindingRevisionCitation.revision_id == approved_revision,
            )
        )
        assert citation.evidence_record_id == record


@pytest.mark.parametrize(
    "corruption",
    [
        """
        UPDATE ai_generation_requests
        SET normalized_output = jsonb_set(normalized_output, '{findings,0,claim}',
            to_jsonb('Different published claim'::text))
        WHERE state_id = :state AND status = 'completed'
        """,
        "UPDATE findings SET is_active = false WHERE state_id = :state",
        "DELETE FROM finding_cases WHERE state_id = :state",
    ],
    ids=["different_output", "inactive_finding", "missing_case_link"],
)
def test_backfill_rejects_generation_output_that_does_not_match_findings(
    populated_review_schema, corruption
):
    scoped, config, state = populated_review_schema
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        connection.execute(text(corruption), {"state": state})
    with pytest.raises(IntegrityError, match="publication does not match its normalized output"):
        command.upgrade(config, "head")
    with scoped.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0006_actor_auth"
        )
        assert connection.scalar(text("SELECT to_regclass('finding_revisions')")) is None


@pytest.mark.parametrize("relationship", ["case", "result"])
def test_backfill_rejects_extra_relationship_and_retries_atomically(
    populated_review_schema, relationship
):
    scoped, config, state = populated_review_schema
    with scoped.connect() as connection:
        expected = review_publication_counts(connection, state)
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        extra = insert_extra_initial_relationship(connection, state, relationship)
        assert extra is not None

    with pytest.raises(IntegrityError, match="publication does not match its normalized output"):
        command.upgrade(config, "head")

    table, key = (
        ("finding_cases", "case_id")
        if relationship == "case"
        else ("assessment_result_refs", "result_ref_id")
    )
    with scoped.begin() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0006_actor_auth"
        )
        assert connection.scalar(text("SELECT to_regclass('finding_revisions')")) is None
        assert (
            connection.scalar(
                text("SELECT status FROM ai_generation_requests WHERE state_id = :state"),
                {"state": state},
            )
            == "completed"
        )
        # The failing migration rolls back its own writes, including every copied revision.
        assert (
            connection.scalar(
                text(
                    f"DELETE FROM {table} "
                    f"WHERE state_id = :state AND {key} = :extra RETURNING {key}"
                ),
                {"state": state, "extra": extra},
            )
            == extra
        )
        if relationship == "case":
            for table in ("case_threads", "payment_cases"):
                connection.execute(
                    text(f"DELETE FROM {table} WHERE state_id = :state AND case_id = :extra"),
                    {"state": state, "extra": extra},
                )

    command.upgrade(config, "head")
    with scoped.connect() as connection:
        assert review_publication_counts(connection, state) == expected


@pytest.mark.parametrize("relationship", ["case", "result"])
def test_repeatable_read_completion_cannot_miss_extra_relationship(
    populated_review_schema, relationship
):
    scoped, config, state = populated_review_schema
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        generation = connection.execute(
            text("""
                SELECT finished_at, normalized_output
                FROM ai_generation_requests WHERE state_id = :state
            """),
            {"state": state},
        ).one()
        connection.execute(
            text("""
                UPDATE ai_generation_requests
                SET status = 'pending', finished_at = NULL, normalized_output = NULL
                WHERE state_id = :state
            """),
            {"state": state},
        )
    command.upgrade(config, "head")

    status = text("SELECT status FROM ai_generation_requests WHERE state_id = :state")
    with scoped.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
        assert stale.scalar(status, {"state": state}) == "pending"
        with scoped.begin() as writer:
            assert insert_extra_initial_relationship(writer, state, relationship)
        with pytest.raises(DBAPIError) as error:
            stale.execute(
                text("""
                    UPDATE ai_generation_requests
                    SET status = 'completed', finished_at = :finished,
                        normalized_output = CAST(:output AS jsonb)
                    WHERE state_id = :state
                """),
                {
                    "state": state,
                    "finished": generation.finished_at,
                    "output": json.dumps(generation.normalized_output),
                },
            )
        assert error.value.orig.sqlstate == "40001"
        stale.rollback()
    with scoped.connect() as connection:
        assert connection.scalar(status, {"state": state}) == "pending"
        assert review_publication_counts(connection, state)["finding_revisions"] == 0


@pytest.mark.parametrize("populated_review_schema", [("rationale", "limitations")], indirect=True)
@pytest.mark.parametrize("kind", ["rationale", "limitations"])
def test_backfill_rejects_mismatched_explanation_and_retries(populated_review_schema, kind):
    scoped, config, state = populated_review_schema
    with scoped.connect() as connection:
        expected = review_publication_counts(connection, state)
        assert_exact_result_explanations(connection, state)
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        ref_id, original = change_result_explanation(connection, state, kind)

    with pytest.raises(
        IntegrityError, match="Result reference explanation differs from statement text"
    ) as error:
        command.upgrade(config, "head")
    assert f"statement={kind}[0]" in error.value.orig.diag.message_detail
    assert f"result_ref_id={ref_id}" in error.value.orig.diag.message_detail

    with scoped.begin() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0006_actor_auth"
        )
        for table in ("logical_findings", "finding_revisions", "finding_review_events"):
            assert connection.scalar(text("SELECT to_regclass(:table)"), {"table": table}) is None
        assert (
            connection.scalar(
                text("SELECT status FROM ai_generation_requests WHERE state_id = :state"),
                {"state": state},
            )
            == "completed"
        )
        key = {"state": state, "ref_id": ref_id}
        assert (
            connection.scalar(
                text(
                    "SELECT explanation FROM assessment_result_refs "
                    "WHERE state_id = :state AND result_ref_id = :ref_id"
                ),
                key,
            )
            == original + " "
        )
        connection.execute(
            text(
                "UPDATE assessment_result_refs SET explanation = :original "
                "WHERE state_id = :state AND result_ref_id = :ref_id"
            ),
            key | {"original": original},
        )

    command.upgrade(config, "head")
    with scoped.connect() as connection:
        assert review_publication_counts(connection, state) == expected
        assert_exact_result_explanations(connection, state)


def test_downgrade_refuses_permanent_rejection_without_changing_history(review):
    db, clock, engineer, lead, investigation, logical = review
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    record_review(
        db,
        lead,
        investigation,
        review_command(db, logical, "permanently_reject", reason="Insufficient evidence"),
        clock,
    )
    assert logical.is_permanently_rejected
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    before = review_projection(db, logical)
    ddl = migration_sql("downgrade", "0007_human_findings_review:0006_actor_auth")
    with pytest.raises(DBAPIError, match="non-regenerable review data"), db.begin_nested():
        db.connection().exec_driver_sql(ddl)
    assert review_projection(db, logical) == before
    assert (
        db.scalar(text("SELECT version_num FROM alembic_version")) == "0007_human_findings_review"
    )


def test_downgrade_refuses_impact_data_without_review_events(populated_review_schema):
    scoped, config, state = populated_review_schema
    with Session(scoped) as db, db.begin():
        revision = db.scalar(select(FindingRevision).where(FindingRevision.state_id == state))
        db.add(
            FindingImpactAssessment(
                state_id=state,
                revision_id=revision.revision_id,
                ruleset_version="test",
                system_classification="routine",
                trigger_hits=[],
                threshold_results={},
            )
        )
    with pytest.raises(DBAPIError, match="non-regenerable review data"):
        command.downgrade(config, "0006_actor_auth")
    with Session(scoped) as db:
        assert (
            db.scalar(text("SELECT version_num FROM alembic_version"))
            == "0007_human_findings_review"
        )
        assert db.scalar(select(func.count()).select_from(FindingImpactAssessment)) == 1
        assert db.scalar(select(func.count()).select_from(FindingReviewEvent)) == 0


@pytest.mark.parametrize("corruption", ["missing_proposal", "invalid_proposal"])
def test_populated_backfill_aborts_for_invalid_origin(populated_review_schema, corruption):
    scoped, config, state = populated_review_schema
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        finding, proposal = connection.execute(
            text(
                "SELECT finding_id, current_proposal_id FROM findings "
                "WHERE state_id = :state LIMIT 1"
            ),
            {"state": state},
        ).one()
        if corruption == "missing_proposal":
            connection.execute(
                text("UPDATE findings SET current_proposal_id = NULL WHERE finding_id = :finding"),
                {"finding": finding},
            )
        else:
            connection.execute(
                text("UPDATE ai_proposals SET rationale = '{}' WHERE proposal_id = :proposal"),
                {"proposal": proposal},
            )

    with pytest.raises(
        IntegrityError, match="Task 5A finding has missing or invalid origin proposal"
    ) as error:
        command.upgrade(config, "head")
    assert error.value.orig.diag.message_detail == f"state_id={state}, finding_id={finding}"
    with scoped.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0006_actor_auth"
        )
        assert connection.scalar(text("SELECT to_regclass('logical_findings')")) is None
        if corruption == "missing_proposal":
            assert (
                connection.scalar(
                    text("SELECT current_proposal_id FROM findings WHERE finding_id = :finding"),
                    {"finding": finding},
                )
                is None
            )
        else:
            assert (
                connection.scalar(
                    text("SELECT rationale FROM ai_proposals WHERE proposal_id = :proposal"),
                    {"proposal": proposal},
                )
                == {}
            )


@pytest.mark.parametrize(("attack", "message"), EMBEDDED_REFERENCE_ATTACKS)
def test_populated_backfill_rejects_invalid_embedded_refs(populated_review_schema, attack, message):
    scoped, config, state = populated_review_schema
    command.downgrade(config, "0006_actor_auth")
    with scoped.begin() as connection:
        target, other = connection.execute(
            text("""
                SELECT proposal_id,
                    rationale -> 0 -> 'citation_ids' ->> 0 AS citation_id,
                    rationale -> 0 -> 'result_ref_ids' ->> 0 AS result_id
                FROM ai_proposals
                WHERE state_id = :state AND rationale -> 0 -> 'citation_ids' ->> 0 IS NOT NULL
                    AND rationale -> 0 -> 'result_ref_ids' ->> 0 IS NOT NULL
                ORDER BY proposal_id LIMIT 2
            """),
            {"state": state},
        ).all()
        rationale, limitations, questions = embedded_reference_payload(
            attack, target.citation_id, target.result_id, other.citation_id, other.result_id
        )
        values = {"state": state, "proposal": target.proposal_id}
        corrupt = connection.scalar(
            text("""
                UPDATE ai_proposals p
                SET rationale = CAST(:rationale AS jsonb),
                    limitations = CAST(:limitations AS jsonb),
                    next_questions = CAST(:questions AS jsonb)
                WHERE state_id = :state AND proposal_id = :proposal
                RETURNING to_jsonb(p)
            """),
            values | {"rationale": rationale, "limitations": limitations, "questions": questions},
        )

    with pytest.raises(IntegrityError, match=message) as error:
        command.upgrade(config, "head")
    detail = error.value.orig.diag.message_detail
    assert f"revision_id={target.proposal_id}" in detail
    assert f"state_id={state}" in detail
    with scoped.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0006_actor_auth"
        )
        assert connection.scalar(text("SELECT to_regclass('finding_revisions')")) is None
        assert (
            connection.scalar(
                text(
                    "SELECT to_jsonb(p) FROM ai_proposals p "
                    "WHERE state_id = :state AND proposal_id = :proposal"
                ),
                values,
            )
            == corrupt
        )


@pytest.mark.parametrize(
    ("before", "after", "locked_table", "direction"),
    [
        ("0006_actor_auth", "0007_human_findings_review", "ai_generation_requests", "upgrade"),
        ("0007_human_findings_review", "0006_actor_auth", "finding_review_events", "downgrade"),
    ],
)
def test_migration_lock_timeout_rolls_back_and_allows_retry(
    database, migration_schema, monkeypatch, before, after, locked_table, direction
):
    scoped, _, config = migration_schema
    command.upgrade(config, before)
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT_MS", "75")
    monkeypatch.setenv("MIGRATION_STATEMENT_TIMEOUT_MS", "2500")
    migrate = getattr(command, direction)
    with scoped.begin() as blocker:
        blocker.exec_driver_sql(f"LOCK TABLE {locked_table} IN ACCESS SHARE MODE")
        with pytest.raises(DBAPIError) as error:
            migrate(config, after)
        assert error.value.orig.sqlstate == "55P03"
        with scoped.begin() as probe:
            # The failed transaction acquired this lock before reaching the blocker.
            probe.exec_driver_sql("LOCK TABLE investigations IN ACCESS EXCLUSIVE MODE NOWAIT")
            assert probe.scalar(text("SELECT version_num FROM alembic_version")) == before
            assert (probe.scalar(text("SELECT to_regclass('finding_review_events')")) is None) == (
                direction == "upgrade"
            )

    migrate(config, after)
    with scoped.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == after
    request_engine, _ = database
    with request_engine.connect() as connection:
        assert connection.scalar(text("SHOW lock_timeout")) == "3s"
        assert connection.scalar(text("SHOW statement_timeout")) == "3s"
