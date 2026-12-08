# ruff: noqa: F811 -- pytest injects imported shared fixtures.
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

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
from app.catalog import canonical_digest
from app.finding_review import (
    Correction,
    ImpactDecision,
    ResultReferenceInput,
    ReviewCommand,
    ReviewConflict,
    ReviewNotFound,
    RevisionCitationInput,
    RevisionStatement,
    persist_system_impact,
    record_review,
)
from app.finding_review_api import BulkApproved, BulkReceipt, ReviewEventView
from app.findings_provider import MockFindingsProvider
from app.impact_classification import EVIDENCE_POINTER, ImpactInputs, ImpactRuleset
from app.main import create_app
from app.models import (
    ActorSession,
    AIGenerationRequest,
    CaseEvidenceLink,
    EvidenceRecord,
    Finding,
    FindingApprovalBatch,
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
def review(enabled, request):
    client, connection, _, clock, _ = enabled
    thread, case = getattr(request, "param", ("payment_failures", "case-failure-001"))
    workspace = prepare(client, thread, case)
    result = generate(client, workspace, thread, case)
    assert result.status_code == 201, result.text
    engineer = AuthSession.model_validate(client.get("/api/v1/auth/session").json())
    state_id = UUID(workspace["state_id"])
    investigation_id = UUID(workspace["investigation_id"])
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db, db.begin():
        lead = create_review_lead(db, engineer, clock)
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


def create_review_lead(db, engineer, clock):
    lead_actor = WorkspaceActor(
        visitor_context_id=engineer.visitor_context_id,
        actor_ref="test-lead",
        display_name="Test Lead",
        role="lead",
    )
    db.add(lead_actor)
    db.flush()
    lead_session = ActorSession(
        visitor_context_id=engineer.visitor_context_id,
        actor_id=lead_actor.actor_id,
        session_token_hash=uuid4().bytes + uuid4().bytes,
        created_at=clock(),
        expires_at=engineer.expires_at,
    )
    db.add(lead_session)
    db.flush()
    return engineer.model_copy(
        update={
            "actor_id": lead_actor.actor_id,
            "actor_ref": lead_actor.actor_ref,
            "display_name": lead_actor.display_name,
            "role": "lead",
            "session_id": lead_session.session_id,
        }
    )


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


def retain_bulk_approval_receipt(db, investigation, event):
    receipt = BulkReceipt(
        investigation_id=investigation,
        state_id=event.state_id,
        draft_version=event.draft_version,
        batch_id=event.bulk_batch_id,
        results=[
            BulkApproved(
                logical_finding_id=event.logical_finding_id,
                expected_revision_id=event.revision_id,
                event=ReviewEventView.model_validate(event, from_attributes=True),
            )
        ],
    )
    db.add(
        FindingApprovalBatch(
            batch_id=event.bulk_batch_id,
            investigation_id=investigation,
            actor_id=event.actor_id,
            idempotency_key=event.idempotency_key,
            request_digest=event.request_digest,
            receipt=receipt.model_dump(mode="json"),
        )
    )
    db.flush()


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
    confirmation = ImpactDecision(classification="routine", reason="Lead verified impact scope.")

    def act(actor, action, **values):
        return record_review(
            db, actor, investigation, review_command(db, logical, action, **values), clock
        )

    original = logical.current_revision_id
    validate = act(engineer, "validate")
    approved = act(lead, "approve", impact_confirmation=confirmation)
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
    assert act(lead, "approve", impact_confirmation=confirmation).revision_id == new.revision_id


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


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_approval_requires_impact_assessment_and_attributable_decision(review, bulk):
    db, clock, engineer, lead, investigation, logical = review
    validation = record_review(
        db, engineer, investigation, review_command(db, logical, "validate"), clock
    )
    assert validation.impact_snapshot is None
    before = review_projection(db, logical)
    approve = review_command(db, logical, "approve", bulk_batch_id=uuid4() if bulk else None)
    with pytest.raises(IntegrityError, match="Approval requires a revision impact assessment"):
        record_review(db, lead, investigation, approve, clock)
    with (
        pytest.raises(IntegrityError, match="Approval requires a revision impact assessment"),
        db.begin_nested(),
    ):
        db.execute(
            FindingReviewEvent.__table__.insert().values(
                state_id=logical.state_id,
                logical_finding_id=logical.logical_finding_id,
                revision_id=logical.current_revision_id,
                visitor_context_id=lead.visitor_context_id,
                actor_id=lead.actor_id,
                actor_role="lead",
                event_type="approve",
                bulk_batch_id=approve.bulk_batch_id,
                draft_version=approve.expected_draft_version + 1,
                created_at=clock(),
                impact_snapshot={"lead_confirmed_classification": "needs_assessment"},
            )
        )
    assert review_projection(db, logical) == before
    assert db.scalar(select(func.count()).select_from(FindingImpactAssessment)) == 0
    seed_impact(db, logical, "routine")
    confirmed = approve.model_copy(
        update={"impact_confirmation": ImpactDecision(classification="routine")}
    )
    if bulk:
        # This legacy validation predates its assessment, so bulk lacks audited provenance.
        with pytest.raises(IntegrityError, match="audited Engineer recommendation"):
            record_review(db, lead, investigation, confirmed, clock)
        assert review_projection(db, logical) == before
        return
    approved = record_review(db, lead, investigation, confirmed, clock)
    assert approved.new_review_status == "approved"
    assert approved.impact_snapshot["revision_id"] == str(approved.revision_id)
    assert approved.lead_decision_classification == "routine"
    assert approved.lead_decision_session_id == lead.session_id
    assert approved.bulk_batch_id == approve.bulk_batch_id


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
    command = review_command(
        db,
        logical,
        "approve",
        impact_confirmation=ImpactDecision(
            classification="routine", reason="Independently scoped to a routine incident"
        ),
    )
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


def persist_review_impact(review, **overrides):
    db, clock, engineer, _, investigation, logical = review
    args = {
        "workspace_id": engineer.visitor_context_id,
        "investigation_id": investigation,
        "state_id": logical.state_id,
        "revision_id": logical.current_revision_id,
        "expected_draft_version": db.get(WorkingDraft, investigation).draft_version,
        "clock": clock,
    }
    return persist_system_impact(db, **(args | overrides))


def seed_impact(db, logical, classification):
    assessment = FindingImpactAssessment(
        state_id=logical.state_id,
        revision_id=logical.current_revision_id,
        ruleset_version="legacy",
        system_classification=classification,
        high_impact_origin=classification == "high_impact",
        trigger_hits=["legacy"] if classification == "high_impact" else [],
        threshold_results={},
    )
    db.add(assessment)
    db.flush()
    return assessment


def cite_impact_observations(review, observations, *, repeat_citations=False):
    db, clock, engineer, _, investigation, logical = review
    correction = correction_from_origin(db, logical)
    for source, kind, fields in observations:
        record_id = f"test-impact-{uuid4()}"
        payload = {
            "impact_evidence_v1": {
                "case_id": logical.case_id,
                "subject": "same-operation",
                "kind": kind,
            }
            | fields
        }
        db.add(
            EvidenceRecord(
                state_id=logical.state_id,
                evidence_record_id=record_id,
                source_key=source,
                source_name=source,
                record_type="test_impact_observation",
                fixture_provenance={},
                source_digest=canonical_digest(payload),
                payload=payload,
                raw_markdown="",
                timestamps=[],
                field_provenance={},
            )
        )
        db.flush()
        db.add(
            CaseEvidenceLink(
                state_id=logical.state_id,
                case_id=logical.case_id,
                evidence_record_id=record_id,
                category="direct_ref_match",
                matched_fields={},
                explanation="Synthetic case evidence",
            )
        )
        correction.citations.append(
            RevisionCitationInput(
                source_key=source,
                evidence_record_id=record_id,
                pointer=EVIDENCE_POINTER,
                role="supports",
                explanation="This caller text claims a confirmed critical risk",
            )
        )
        if repeat_citations:
            correction.citations.append(
                correction.citations[-1].model_copy(update={"explanation": "Second citation"})
            )
    db.flush()
    record_review(
        db,
        engineer,
        investigation,
        review_command(
            db,
            logical,
            "propose_correction",
            correction=correction,
            reason="Test the cited source observations",
        ),
        clock,
    )


CAPTURE = ("stripe", "captures", {"captured_ids": ["cap-1"]})
DUPLICATE_REPORT = ("zendesk", "duplicate_report", {"reported_charge_count": 2})
LEDGER = (
    "internal_payments",
    "loss_ledger",
    {
        "mechanism": "settlement_shortfall",
        "estimated_loss_usd": "10000",
    },
)
PROVIDER_LOSS = ("stripe", "provider_loss", {"unrecovered_usd": "10000"})
REMEDIATION = (
    "zendesk",
    "remediation_case",
    {
        "status": "open",
        "customer_effect": "funds_unavailable",
        "action": "refund",
        "customer_id": "customer-101",
        "payment_id": "payment-101",
    },
)
REFUND = (
    "stripe",
    "remediation_status",
    {
        "status": "pending",
        "action": "refund",
        "outstanding_usd": "100",
        "customer_id": "customer-101",
        "payment_id": "payment-101",
    },
)
INCIDENT = (
    "incident_alert",
    "payment_incident",
    {
        "status": "active",
        "severity": "sev1",
        "component": "payment_processing",
        "provider": "stripe",
        "region": "APAC",
        "start": "2026-10-20T02:00:00Z",
        "end": None,
        "observed_at": "2026-10-20T02:31:00Z",
    },
)
AVAILABILITY = (
    "metrics",
    "payment_availability",
    {
        "component": "payment_processing",
        "scope": "service",
        "quality": "reliable",
        "eligible_attempts": 100,
        "successful_attempts": 0,
        "provider": "stripe",
        "region": "APAC",
        "start": "2026-10-20T02:15:00Z",
        "end": "2026-10-20T02:30:00Z",
    },
)
GAP = (
    "internal_payments",
    "reconciliation_gap",
    {
        "gap": "settlement_unverified",
        "exposure_usd": "10000",
    },
)
SETTLEMENT = (
    "stripe",
    "settlement_status",
    {
        "status": "unverified",
        "unreconciled_capture_ids": ["cap-1"],
    },
)


@pytest.mark.parametrize(
    ("rule", "first", "corroboration"),
    [
        ("duplicate_charge_or_capture", CAPTURE, DUPLICATE_REPORT),
        ("significant_financial_loss", LEDGER, PROVIDER_LOSS),
        ("unresolved_material_customer_remediation", REMEDIATION, REFUND),
        ("critical_payment_service_disruption", INCIDENT, AVAILABILITY),
        ("high_uncertainty_serious_consequences", GAP, SETTLEMENT),
    ],
)
def test_critical_qualification_requires_relevant_correlated_retained_sources(
    review, rule, first, corroboration
):
    source, kind, data = corroboration
    unrelated = (
        first,
        (source, kind, data | {"subject": "unrelated-operation"}),
        (source, kind, data | {"case_id": "unrelated-case"}),
        (source, "payment_status", {"status": "succeeded", "confirmed": True}),
        (first[0], kind, data),
    )
    cite_impact_observations(review, unrelated)
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "needs_assessment"
    assert assessment.trigger_hits == []
    assert assessment.threshold_results["critical_risks"][rule]["status"] == "unknown"

    cite_impact_observations(review, (first, corroboration))
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "high_impact"
    assert assessment.trigger_hits == [rule]
    result = assessment.threshold_results["critical_risks"][rule]
    assert result["signal_status"] == "corroborated"
    assert {ref["source_key"] for ref in result["evidence"]} == {source, first[0]}


def test_system_impact_writer_accepts_only_retained_data_and_server_policy(review):
    for overrides in (
        {"inputs": ImpactInputs()},
        {"rules": ImpactRuleset(customer_threshold=1)},
    ):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            persist_review_impact(review, **overrides)
    assert persist_review_impact(review).system_classification == "needs_assessment"


@pytest.mark.parametrize(
    "invalid",
    [
        {"end": "2026-10-20T02:14:59Z"},
        {"end": None},
        {"start": "2026-10-20T02:15:00"},
        {"start": "0001-01-01T00:00:00+01:00"},
        {"end": "9999-12-31T23:59:59.999999-01:00"},
        {"start": "2026-02-30T02:15:00Z"},
        {"start": "1790000000"},
        {"start": False},
        {"start": "2026-10-20T01:45:00Z", "end": "2026-10-20T02:00:00Z"},
        {"start": "2026-10-20T02:20:00Z", "end": "2026-10-20T02:35:00Z"},
        {"eligible_attempts": "110"},
        {"eligible_attempts": -5},
        {"successful_attempts": 101},
        {"successful_attempts": False},
        {"provider": "different-processor"},
        {"region": "EU"},
        {"quality": "incomplete"},
        {"unsupported_field": True},
    ],
)
def test_malformed_outage_telemetry_stays_unresolved(review, invalid):
    source, kind, data = AVAILABILITY
    cite_impact_observations(review, (INCIDENT, (source, kind, data | invalid)))
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "needs_assessment"
    assert (
        assessment.threshold_results["critical_risks"]["critical_payment_service_disruption"][
            "status"
        ]
        == "unknown"
    )


@pytest.mark.parametrize(
    ("start", "end", "observed_at", "matched"),
    [
        (
            "0001-01-01T01:00:00+01:00",
            "0001-01-01T00:15:00Z",
            "0001-01-01T00:15:00Z",
            True,
        ),
        (
            "9999-12-31T23:44:59.999999Z",
            "9999-12-31T22:59:59.999999-01:00",
            "9999-12-31T22:59:59.999999-01:00",
            True,
        ),
        (
            "2026-10-20T02:15:00Z",
            "2026-10-20T02:30:00Z",
            "9999-12-31T23:59:59.999999-01:00",
            False,
        ),
    ],
)
def test_outage_evidence_respects_utc_boundaries(review, start, end, observed_at, matched):
    cite_impact_observations(
        review,
        (
            (*INCIDENT[:2], INCIDENT[2] | {"start": start, "observed_at": observed_at}),
            (*AVAILABILITY[:2], AVAILABILITY[2] | {"start": start, "end": end}),
        ),
    )
    result = persist_review_impact(review)
    rule = "critical_payment_service_disruption"
    assert result.trigger_hits == ([rule] if matched else [])
    assert result.threshold_results["critical_risks"][rule]["status"] == (
        "matched" if matched else "unknown"
    )


@pytest.mark.parametrize(
    ("case_change", "provider_change", "matched"),
    [
        ({}, {"outstanding_usd": "0.01"}, False),
        ({}, {"outstanding_usd": "99.99"}, False),
        ({}, {"outstanding_usd": None}, False),
        ({"customer_effect": None}, {"outstanding_usd": "500"}, False),
        ({}, {"customer_id": "another-customer"}, False),
        ({}, {"payment_id": "another-payment"}, False),
        ({}, {}, True),
        ({}, {"outstanding_usd": "100.01"}, True),
    ],
)
def test_remediation_requires_material_linked_unavailable_funds(
    review, case_change, provider_change, matched
):
    case_source, case_kind, case = REMEDIATION
    source, kind, data = REFUND
    cite_impact_observations(
        review,
        ((case_source, case_kind, case | case_change), (source, kind, data | provider_change)),
    )
    result = persist_review_impact(review)
    rule = "unresolved_material_customer_remediation"
    assert result.trigger_hits == ([rule] if matched else [])
    assert result.system_classification == ("high_impact" if matched else "needs_assessment")


def test_trivial_remediation_does_not_mask_independent_critical_risk(review):
    cite_impact_observations(
        review,
        (
            REMEDIATION,
            (*REFUND[:2], REFUND[2] | {"outstanding_usd": "0.01"}),
            CAPTURE,
            ("zendesk", "duplicate_report", {"reported_charge_count": 3}),
        ),
    )
    result = persist_review_impact(review)
    assert result.trigger_hits == ["duplicate_charge_or_capture"]
    remediation = result.threshold_results["critical_risks"][
        "unresolved_material_customer_remediation"
    ]
    assert remediation["status"] == "unknown"


@pytest.fixture
def routine_impact_observations():
    normal = (
        CAPTURE,
        ("zendesk", "duplicate_report", {"reported_charge_count": 1}),
        ("internal_payments", "loss_ledger", {"confirmed_loss_usd": "0"}),
        ("stripe", "provider_loss", {"unrecovered_usd": "0"}),
        (
            *REMEDIATION[:2],
            REMEDIATION[2] | {"status": "closed", "customer_effect": "funds_restored"},
        ),
        (*REFUND[:2], REFUND[2] | {"status": "completed", "outstanding_usd": "0"}),
        (
            *INCIDENT[:2],
            INCIDENT[2] | {"status": "resolved", "severity": "sev3", "end": "2026-10-20T02:10:00Z"},
        ),
        (*AVAILABILITY[:2], AVAILABILITY[2] | {"successful_attempts": 100}),
        ("internal_payments", "reconciliation_gap", {"gap": "none", "exposure_usd": "0"}),
        ("stripe", "settlement_status", {"status": "verified", "unreconciled_capture_ids": []}),
    )
    normal = tuple((source, kind, fields | {"coverage": "case"}) for source, kind, fields in normal)
    start = datetime(2026, 10, 20, 2, 15, tzinfo=UTC)
    numeric = [
        ("internal_payments", "affected_customer_ids", {"customer_ids": []}),
        (
            "internal_payments",
            "financial_exposure",
            {"currency": "USD", "retry_deduplicated": True, "estimated_exposure_usd": "0"},
        ),
    ]
    for week in range(4):
        window = start - timedelta(weeks=week)
        numeric.append(
            (
                "metrics",
                "payment_window",
                {
                    "subject": window.isoformat(),
                    "start": window.isoformat(),
                    "end": (window + timedelta(minutes=15)).isoformat(),
                    "period": "historical" if week else "current",
                    "provider": "stripe",
                    "region": "APAC",
                    "reporting_timezone": "UTC",
                    "eligibility_definition": "terminal-payments",
                    "eligible_attempts": 100,
                    "failed_attempts": 0,
                    "quality": "reliable",
                    "known_incident": False,
                },
            )
        )
    return normal, numeric


def test_writer_persists_routine_only_with_affirmative_case_wide_rule_outs(
    review, routine_impact_observations
):
    normal, numeric = routine_impact_observations
    for evidence, expected in (
        (normal, "routine"),
        (normal[:-1], "needs_assessment"),
        (normal + (SETTLEMENT,), "needs_assessment"),
        (
            normal[:-1] + (("stripe", "settlement_status", normal[-1][2] | {"coverage": None}),),
            "needs_assessment",
        ),
    ):
        cite_impact_observations(review, (*evidence, *numeric))
        assessment = persist_review_impact(review)
        assert assessment.system_classification == expected
        if expected == "routine":
            assert all(
                result["status"] == "not_matched" and len(result["evidence"]) == 2
                for result in assessment.threshold_results["critical_risks"].values()
            )
        else:
            assert (
                "high_uncertainty_serious_consequences"
                in assessment.threshold_results["unresolved_rules"]
            )


@pytest.mark.parametrize(
    ("kind", "rule", "high", "low"),
    [
        (
            "affected_customer_ids",
            "affected_customers",
            {"customer_ids": [f"customer-{i}" for i in range(100)]},
            {"customer_ids": ["customer-0"]},
        ),
        (
            "financial_exposure",
            "financial_exposure",
            {"estimated_exposure_usd": "10000"},
            {"estimated_exposure_usd": "1"},
        ),
    ],
    ids=["customers-100-vs-1", "exposure-10000-vs-1"],
)
@pytest.mark.parametrize("layout", ["same-and-cross-subject", "cross-subject-only"])
def test_case_wide_aggregate_conflicts_prevent_routine(
    review, routine_impact_observations, kind, rule, high, low, layout
):
    normal, numeric = routine_impact_observations
    source, _, data = next(observation for observation in numeric if observation[1] == kind)
    evidence = [
        *normal,
        *(observation for observation in numeric if observation[1] != kind),
        (source, kind, data | high | {"coverage": "case"}),
        (source, kind, data | low | {"coverage": "case", "subject": "alternate-aggregate"}),
    ]
    if layout == "same-and-cross-subject":
        evidence.append((source, kind, data | low | {"coverage": "case"}))
    cite_impact_observations(review, evidence)
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "needs_assessment"
    assert assessment.trigger_hits == []
    result = assessment.threshold_results[rule]
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "conflicting"
    assert len(result["evidence"]) == (3 if layout == "same-and-cross-subject" else 2)

    # Independent source evidence can still qualify a different critical risk.
    cite_impact_observations(
        review,
        [*evidence, ("stripe", "captures", {"captured_ids": ["a", "b"], "subject": "other"})],
    )
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "high_impact"
    assert assessment.trigger_hits == ["duplicate_charge_or_capture"]
    assert rule in assessment.threshold_results["unresolved_rules"]


@pytest.mark.parametrize("offset_minutes", [0, 5], ids=["duplicate", "overlap"])
def test_malformed_duplicate_current_interval_prevents_routine(
    review, routine_impact_observations, offset_minutes
):
    normal, numeric = routine_impact_observations
    source, kind, data = next(
        observation for observation in numeric if observation[2].get("period") == "current"
    )
    offset = timedelta(minutes=offset_minutes)
    invalid = data | {
        "start": (datetime.fromisoformat(data["start"]) + offset).isoformat(),
        "end": (datetime.fromisoformat(data["end"]) + offset).isoformat(),
        "failed_attempts": "0",
    }
    cite_impact_observations(review, [*normal, *numeric, (source, kind, invalid)])
    assessment = persist_review_impact(review)
    assert assessment.system_classification == "needs_assessment"
    assert assessment.trigger_hits == []
    for rule in ("absolute_failure_rate", "historical_deterioration"):
        assert assessment.threshold_results[rule]["status"] == "insufficient_data"
        assert assessment.threshold_results[rule]["reason"] == "ambiguous_current_window"


@pytest.mark.parametrize("review", [("possible_duplicates", "case-duplicate-001")], indirect=True)
def test_frozen_duplicate_claim_requires_all_three_substantive_frozen_citations(review):
    db, clock, engineer, _, investigation, logical = review
    assert persist_review_impact(review).trigger_hits == []
    correction = correction_from_origin(db, logical)
    for source, record, field in (
        ("zendesk", "SYN-ZD-TICKET-002", "Reported issue"),
        ("internal_payments", "SYN-PO-ATT-002-B", "Capture reference"),
        ("stripe", "SYN-STRIPE-DUP-001", "Returned lifecycle events"),
    ):
        correction.citations.append(
            RevisionCitationInput(
                source_key=source,
                evidence_record_id=record,
                pointer=f"/payload/{field}",
                role="context",
                explanation="Cite retained scenario evidence",
            )
        )
    record_review(
        db,
        engineer,
        investigation,
        review_command(
            db, logical, "propose_correction", correction=correction, reason="Correlate records"
        ),
        clock,
    )
    assessment = persist_review_impact(review)
    assert assessment.trigger_hits == ["duplicate_charge_or_capture"]
    assert assessment.threshold_results["affected_customers"]["status"] == "unknown"
    assert assessment.threshold_results["financial_exposure"]["status"] == "unknown"
    assert assessment.threshold_results["historical_deterioration"]["status"] == "insufficient_data"
    duplicate = assessment.threshold_results["critical_risks"]["duplicate_charge_or_capture"]
    assert duplicate["signal_status"] == "corroborated"
    assert "bank posting remain unverified" in duplicate["rationale"]


def test_customer_and_financial_thresholds_use_retained_values(review):
    cite_impact_observations(
        review,
        (
            (
                "internal_payments",
                "affected_customer_ids",
                {
                    "customer_ids": [f"customer-{i}" for i in range(100)] + ["customer-0"],
                },
            ),
            (
                "internal_payments",
                "financial_exposure",
                {
                    "currency": "USD",
                    "retry_deduplicated": True,
                    "estimated_exposure_usd": "10000",
                    "confirmed_loss_usd": "50",
                },
            ),
        ),
    )
    assessment = persist_review_impact(review)
    assert assessment.trigger_hits == ["affected_customers", "financial_exposure"]
    assert assessment.threshold_results["affected_customers"]["distinct_affected_customers"] == 100
    assert assessment.threshold_results["financial_exposure"]["confirmed_loss_usd"] == "50"


@pytest.fixture
def baseline_observations():
    start = datetime(2026, 8, 14, 11, 47, tzinfo=UTC)
    observations = []
    for week in range(4):
        window_start = start - timedelta(weeks=week)
        observations.append(
            (
                "metrics",
                "payment_window",
                {
                    "subject": window_start.isoformat(),
                    "start": window_start.isoformat(),
                    "end": (window_start + timedelta(minutes=15)).isoformat(),
                    "period": "historical" if week else "current",
                    "provider": "stripe",
                    "region": "APAC",
                    "reporting_timezone": "Asia/Singapore",
                    "eligibility_definition": "terminal-payments",
                    "eligible_attempts": (100, 100, 200, 300)[week],
                    "failed_attempts": (8, 2, 4, 4)[week],
                    "quality": "reliable",
                    "known_incident": False,
                },
            )
        )
    return observations


@pytest.mark.parametrize("repeat_citations", [False, True])
def test_baseline_is_prepared_from_retained_telemetry(
    review, baseline_observations, repeat_citations
):
    cite_impact_observations(review, baseline_observations, repeat_citations=repeat_citations)
    assessment = persist_review_impact(review)
    assert assessment.trigger_hits == ["historical_deterioration"]
    result = assessment.threshold_results["historical_deterioration"]
    assert result["qualifying_windows"] == 3
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 600
    assert len({window["source_record_id"] for window in result["windows"]}) == 3
    assert all(len(window["evidence"]) == 1 for window in result["windows"])


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param("1784893620", "1784894520", id="numeric-strings"),
        pytest.param(1784893620, 1784894520, id="epoch-numbers"),
        pytest.param("2026-07-24T11:47:00Z", "1784894520", id="numeric-end-only"),
        pytest.param("2026-07-24T11:47:00", "2026-07-24T12:02:00", id="naive-iso"),
        pytest.param("2026-07-24 11:47:00Z", "2026-07-24 12:02:00Z", id="space-separator"),
        pytest.param("2026-02-30T11:47:00Z", "2026-02-30T12:02:00Z", id="malformed-date"),
        pytest.param("2026-07-24T12:47:00+00:60", "2026-07-24T13:02:00+00:60", id="bad-offset"),
    ],
)
def test_persisted_baseline_rejects_invalid_historical_timestamps(
    review, baseline_observations, start, end
):
    source, kind, data = baseline_observations[-1]
    baseline_observations[-1] = (source, kind, data | {"start": start, "end": end})
    cite_impact_observations(review, baseline_observations)
    result = persist_review_impact(review).threshold_results["historical_deterioration"]
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "too_few_qualifying_windows"
    assert result["qualifying_windows"] == 2
    assert len(result["windows"]) == 2


def test_persisted_baseline_rejects_numeric_interval_before_duplicate_detection(
    review, baseline_observations
):
    source, kind, data = baseline_observations[1]
    invalid = data | {"start": "1786103220", "end": "1786104120", "failed_attempts": 101}
    cite_impact_observations(review, [*baseline_observations, (source, kind, invalid)])
    assessment = persist_review_impact(review)
    result = assessment.threshold_results["historical_deterioration"]
    assert result["status"] == "matched"
    assert result["qualifying_windows"] == len(result["windows"]) == 3
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 600
    assert assessment.threshold_results["ruleset"]["qualification_policy_version"] == (
        "retained-evidence-v5"
    )


@pytest.mark.parametrize(
    ("start", "end", "utc_start"),
    [
        ("0001-01-01T01:00:00+01:00", "0001-01-01T01:15:00+01:00", "0001-01-01T00:00:00+00:00"),
        (
            "9999-12-31T22:44:59.999999-0100",
            "9999-12-31T22:59:59.999999-0100",
            "9999-12-31T23:44:59.999999+00:00",
        ),
        ("0001-01-01T00:00:00+01:00", "0001-01-01T00:15:00+01:00", None),
        ("9999-12-31T22:45:00-01:00", "9999-12-31T23:00:00-01:00", None),
    ],
    ids=["utc-minimum", "utc-maximum", "utc-underflow", "utc-overflow"],
)
def test_persisted_payment_intervals_respect_utc_boundaries(
    review, baseline_observations, start, end, utc_start
):
    source, kind, data = baseline_observations[0]
    scoped = data | {
        "start": start,
        "end": end,
        "failed_attempts": 20,
        "reporting_timezone": "UTC",
    }
    cite_impact_observations(review, [(source, kind, scoped)])
    assessment = persist_review_impact(review)
    result = assessment.threshold_results["absolute_failure_rate"]
    if utc_start is None:
        assert result["status"] == "insufficient_data"
        assert result["reason"] == "current_window_missing"
    else:
        assert result["status"] == "matched"
        assert result["current"]["start"] == utc_start


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"failed_attempts": 3},
        {"subject": "alternate-aggregate"},
        {"failed_attempts": 101},
        {"failed_attempts": "2"},
    ],
)
def test_persisted_baseline_excludes_distinct_records_for_same_period(
    review, baseline_observations, changes
):
    source, kind, data = baseline_observations[1]
    cite_impact_observations(review, [*baseline_observations, (source, kind, data | changes)])
    assessment = persist_review_impact(review)
    result = assessment.threshold_results["historical_deterioration"]
    assert assessment.trigger_hits == []
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "too_few_qualifying_windows"
    assert result["qualifying_windows"] == 2
    duplicate = [window for window in result["windows"] if window["weeks_ago"] == 1]
    assert len({window["source_record_id"] for window in duplicate}) == 2
    assert {window["excluded_because"] for window in duplicate} == {
        "duplicate_or_overlapping_window"
    }


def test_persisted_baseline_excludes_invalid_counts_from_weighted_totals(
    review, baseline_observations
):
    source, kind, data = baseline_observations[-1]
    start = datetime.fromisoformat(data["start"]) - timedelta(weeks=1)
    invalid = data | {
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=15)).isoformat(),
        "eligible_attempts": 100,
        "failed_attempts": 101,
    }
    cite_impact_observations(review, [*baseline_observations, (source, kind, invalid)])
    result = persist_review_impact(review).threshold_results["historical_deterioration"]
    assert result["status"] == "matched"
    assert result["qualifying_windows"] == 3
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 600
    assert next(w for w in result["windows"] if w["weeks_ago"] == 4)["excluded_because"] == (
        "invalid_window_data"
    )


@pytest.mark.parametrize("scope", [{"region": "NA"}, {"provider": "other-processor"}])
def test_persisted_baseline_ignores_out_of_scope_timezones(review, baseline_observations, scope):
    source, kind, data = baseline_observations[1]
    unrelated = (
        source,
        kind,
        data | scope | {"subject": "unrelated-aggregate", "reporting_timezone": "America/New_York"},
    )
    cite_impact_observations(review, [*baseline_observations, unrelated])
    assessment = persist_review_impact(review)
    result = assessment.threshold_results["historical_deterioration"]
    assert assessment.trigger_hits == ["historical_deterioration"]
    assert result["status"] == "matched"
    assert result["reporting_timezone"] == "Asia/Singapore"
    assert result["qualifying_windows"] == 3
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 600
    assert [row["excluded_because"] for row in result["windows"] if row["excluded_because"]] == [
        "incomparable_scope_or_eligibility"
    ]


@pytest.mark.parametrize("timezone", ["America/New_York", "Invalid/Timezone", None])
def test_persisted_baseline_excludes_in_scope_inconsistent_timezone(
    review, baseline_observations, timezone
):
    source, kind, data = baseline_observations[1]
    baseline_observations[1] = (source, kind, data | {"reporting_timezone": timezone})
    cite_impact_observations(review, baseline_observations)
    result = persist_review_impact(review).threshold_results["historical_deterioration"]
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "too_few_qualifying_windows"
    assert result["reporting_timezone"] == "Asia/Singapore"
    assert result["qualifying_windows"] == 2
    assert next(row for row in result["windows"] if row["weeks_ago"] == 1)["excluded_because"] == (
        "inconsistent_historical_reporting_timezone"
    )


def test_persisted_baseline_requires_current_timezone(review, baseline_observations):
    source, kind, data = baseline_observations[0]
    baseline_observations[0] = (
        source,
        kind,
        data | {"reporting_timezone": None, "failed_attempts": 20},
    )
    cite_impact_observations(review, baseline_observations)
    assessment = persist_review_impact(review)
    assert assessment.trigger_hits == ["absolute_failure_rate"]
    result = assessment.threshold_results["historical_deterioration"]
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "reporting_timezone_unavailable"


def test_persisted_baseline_matches_local_period_across_dst(review, baseline_observations):
    # New York 10:00 local shifts from 15:00 UTC to 14:00 UTC in March.
    current_start = datetime(2026, 3, 18, 14, tzinfo=UTC)
    observations = []
    for week, (source, kind, data) in enumerate(baseline_observations):
        start = current_start - timedelta(weeks=week) + timedelta(hours=int(week >= 2))
        start = start.astimezone(ZoneInfo("America/New_York"))
        observations.append(
            (
                source,
                kind,
                data
                | {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=15)).isoformat(),
                    "region": "NA",
                    "reporting_timezone": "America/New_York",
                },
            )
        )
    cite_impact_observations(review, observations)
    result = persist_review_impact(review).threshold_results["historical_deterioration"]
    assert result["status"] == "matched"
    assert result["qualifying_windows"] == 3
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 600


def test_review_created_assessment_also_verifies_retained_evidence(review):
    db, clock, engineer, lead, investigation, logical = review
    cite_impact_observations(
        review, (("stripe", "captures", {"captured_ids": ["cap-1", "cap-2"]}),)
    )
    recommendation = ImpactDecision(classification="routine", reason="Engineer disagrees")
    event = record_review(
        db,
        engineer,
        investigation,
        review_command(db, logical, "validate", impact_recommendation=recommendation),
        clock,
    )
    assert event.impact_snapshot["system_classification"] == "high_impact"
    assert event.impact_snapshot["engineer_recommended_classification"] == "routine"
    approve = review_command(
        db,
        logical,
        "approve",
        impact_confirmation=ImpactDecision(classification="routine", reason="Lead disagrees"),
    )
    with pytest.raises(IntegrityError, match="requires a reason"):
        record_review(db, lead, investigation, approve, clock)


@pytest.mark.parametrize("classification", ["routine", "high_impact"])
def test_database_requires_lead_confirmation_even_with_forged_bulk_snapshot(review, classification):
    db, clock, engineer, lead, investigation, logical = review
    assessment = seed_impact(db, logical, classification)
    record_review(
        db,
        engineer,
        investigation,
        review_command(
            db,
            logical,
            "validate",
            impact_recommendation=ImpactDecision(
                classification=classification,
                reason="Engineer recommends this classification",
            ),
        ),
        clock,
    )
    before = review_projection(db, logical)
    approve = review_command(
        db,
        logical,
        "approve",
        bulk_batch_id=uuid4(),
        reason="Verified critical evidence" if classification == "high_impact" else None,
    )
    with pytest.raises(IntegrityError, match="requires Lead impact confirmation"):
        record_review(db, lead, investigation, approve, clock)
    with (
        pytest.raises(IntegrityError, match="requires Lead impact confirmation"),
        db.begin_nested(),
    ):
        db.execute(
            FindingReviewEvent.__table__.insert().values(
                state_id=logical.state_id,
                logical_finding_id=logical.logical_finding_id,
                revision_id=logical.current_revision_id,
                visitor_context_id=lead.visitor_context_id,
                actor_id=lead.actor_id,
                actor_role="lead",
                event_type="approve",
                reason=approve.reason,
                bulk_batch_id=approve.bulk_batch_id,
                draft_version=approve.expected_draft_version + 1,
                created_at=clock(),
                impact_snapshot={"lead_confirmed_classification": classification},
            )
        )
    assert review_projection(db, logical) == before
    assert assessment.lead_confirmed_classification is None
    event = record_review(
        db,
        lead,
        investigation,
        approve.model_copy(
            update={
                "impact_confirmation": ImpactDecision(classification=classification),
                "bulk_batch_id": approve.bulk_batch_id if classification == "routine" else None,
            }
        ),
        clock,
    )
    assert event.impact_snapshot["lead_confirmed_classification"] == classification
    assert event.impact_snapshot["lead_override_reason"] is None
    assert event.reason == approve.reason
    if event.bulk_batch_id is not None:
        retain_bulk_approval_receipt(db, investigation, event)


def test_standalone_lead_classification_requires_matching_session_and_retains_history(review):
    db, clock, engineer, lead, investigation, logical = review
    seed_impact(db, logical, "routine")
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    classify = review_command(
        db, logical, "confirm_impact", impact_confirmation=ImpactDecision(classification="routine")
    )
    before = review_projection(db, logical)
    with pytest.raises(IntegrityError, match="active matching actor session"):
        record_review(
            db,
            lead.model_copy(update={"session_id": engineer.session_id}),
            investigation,
            classify,
            clock,
            lead_workflow=True,
        )
    assert review_projection(db, logical) == before
    event = record_review(db, lead, investigation, classify, clock, lead_workflow=True)
    assert event.prior_review_status == event.new_review_status == "awaiting_lead_review"
    assert event.lead_decision_session_id == lead.session_id
    assert event.impact_snapshot["lead_confirmed_classification"] == "routine"
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    ddl = migration_sql("downgrade", "0016_bulk_engineer_provenance:0012_correction_recommendation")
    with pytest.raises(DBAPIError, match="Cannot downgrade with Lead"), db.begin_nested():
        db.connection().exec_driver_sql(ddl)
    assert db.get(FindingReviewEvent, (logical.state_id, event.event_id)) is not None


@pytest.mark.parametrize("bulk", [False, True])
def test_prefilled_impact_cannot_replace_attributable_lead_decision(review, bulk):
    db, clock, engineer, lead, investigation, logical = review
    assessment = seed_impact(db, logical, "routine" if bulk else "needs_assessment")
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    assessment.lead_confirmed_classification = "routine"
    assessment.lead_override_reason = "Prefilled by another writer"
    db.flush()
    approve = review_command(db, logical, "approve", bulk_batch_id=uuid4() if bulk else None)
    before = review_projection(db, logical)

    with pytest.raises(IntegrityError, match="attributable Lead impact confirmation"):
        record_review(db, lead, investigation, approve, clock)
    with pytest.raises(ReviewConflict, match="Stale finding revision"):
        record_review(
            db,
            lead,
            investigation,
            approve.model_copy(
                update={
                    "expected_revision_id": uuid4(),
                    "impact_confirmation": ImpactDecision(classification="needs_assessment"),
                }
            ),
            clock,
        )
    with pytest.raises(PermissionError, match="role"):
        record_review(
            db,
            engineer,
            investigation,
            approve.model_copy(
                update={
                    "impact_confirmation": ImpactDecision(classification="needs_assessment"),
                }
            ),
            clock,
        )

    values = {
        "state_id": logical.state_id,
        "logical_finding_id": logical.logical_finding_id,
        "revision_id": logical.current_revision_id,
        "visitor_context_id": lead.visitor_context_id,
        "actor_id": lead.actor_id,
        "actor_role": "lead",
        "event_type": "approve",
        "bulk_batch_id": approve.bulk_batch_id,
        "draft_version": approve.expected_draft_version + 1,
        "created_at": clock(),
        "impact_snapshot": {"lead_confirmed_classification": "routine"},
    }
    for extra, error in (
        ({"lead_decision_session_id": lead.session_id}, "attributable Lead impact confirmation"),
        (
            {
                "lead_decision_classification": "routine",
                "lead_decision_reason": None if bulk else assessment.lead_override_reason,
                "lead_decision_session_id": engineer.session_id,
            },
            "active matching actor session",
        ),
        (
            {
                "lead_decision_classification": "needs_assessment",
                "lead_decision_session_id": lead.session_id,
            },
            "does not match the assessed review action",
        ),
        ({"revision_id": uuid4()}, "Only the active revision"),
    ):
        with pytest.raises(IntegrityError, match=error), db.begin_nested():
            db.execute(FindingReviewEvent.__table__.insert().values(**(values | extra)))
    assert review_projection(db, logical) == before

    # A rejected session rolls back the classification projection as well as the audit event.
    confirmation = ImpactDecision(
        classification="routine", reason=None if bulk else "Lead independently verified scope"
    )
    confirmed = approve.model_copy(update={"impact_confirmation": confirmation})
    spoofed = lead.model_copy(update={"session_id": engineer.session_id})
    with pytest.raises(IntegrityError, match="active matching actor session"):
        record_review(db, spoofed, investigation, confirmed, clock)
    assert review_projection(db, logical) == before
    assert assessment.lead_override_reason == "Prefilled by another writer"

    event = record_review(db, lead, investigation, confirmed, clock)
    assert event.actor_id == lead.actor_id and event.actor_role == "lead"
    assert event.revision_id == logical.current_revision_id
    assert event.impact_snapshot["assessment_id"] == str(assessment.assessment_id)
    assert event.lead_decision_session_id == lead.session_id
    assert event.lead_decision_classification == "routine"
    assert event.lead_decision_reason == confirmation.reason
    assert event.impact_snapshot["lead_override_reason"] == confirmation.reason
    assert record_review(db, lead, investigation, confirmed, clock).event_id == event.event_id
    if bulk:
        retain_bulk_approval_receipt(db, investigation, event)


@pytest.mark.parametrize("legacy_revision", ["0008_impact_approval", "0009_lead_impact_decision"])
def test_impact_attribution_migration_preserves_legacy_approval(review, legacy_revision):
    db, clock, engineer, lead, investigation, logical = review
    if legacy_revision == "0008_impact_approval":
        assessment = seed_impact(db, logical, "routine")
        assessment.lead_confirmed_classification = "routine"
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    db.connection().exec_driver_sql(
        migration_sql("downgrade", f"0016_bulk_engineer_provenance:{legacy_revision}")
    )
    event_id, batch_id = uuid4(), uuid4()
    insert_legacy = text("""
        INSERT INTO finding_review_events
            (state_id, event_id, logical_finding_id, revision_id, visitor_context_id,
             actor_id, actor_role, event_type, bulk_batch_id, draft_version, created_at)
        VALUES (:state, :event, :logical, :revision, :workspace, :actor, 'lead', 'approve', :batch,
                :version, :created_at)
        RETURNING to_jsonb(finding_review_events)
    """)
    legacy_event = db.execute(
        insert_legacy,
        {
            "state": logical.state_id,
            "event": event_id,
            "batch": batch_id,
            "logical": logical.logical_finding_id,
            "revision": logical.current_revision_id,
            "workspace": lead.visitor_context_id,
            "actor": lead.actor_id,
            "version": db.get(WorkingDraft, investigation).draft_version + 1,
            "created_at": clock(),
        },
    ).scalar_one()
    db.connection().exec_driver_sql(
        migration_sql("upgrade", f"{legacy_revision}:0016_bulk_engineer_provenance")
    )
    historic = db.get(FindingReviewEvent, (logical.state_id, event_id))
    assert historic.new_review_status == "approved"
    assert historic.impact_snapshot == legacy_event["impact_snapshot"]
    assert historic.lead_decision_classification is None
    assert historic.bulk_batch_id == batch_id
    assert db.get(FindingApprovalBatch, batch_id) is None
    if legacy_revision == "0009_lead_impact_decision":
        assert historic.impact_snapshot is None
        assert db.scalar(
            text("SELECT to_jsonb(e) FROM finding_review_events e WHERE event_id = :event"),
            {"event": event_id},
        ) == (
            legacy_event
            | {
                "follow_up_mode": None,
                "successor_impact_recommendation": None,
                "reused_impact_event_id": None,
            }
        )


def test_system_assessment_reassessment_and_audited_human_downgrade(review):
    db, clock, engineer, lead, investigation, logical = review
    draft = db.get(WorkingDraft, investigation)
    start_version = draft.draft_version
    assessment = seed_impact(db, logical, "high_impact")

    def persist(**overrides):
        return persist_review_impact(review, **overrides)

    with pytest.raises(ReviewNotFound):
        persist(workspace_id=uuid4())
    assert persist().system_classification == "needs_assessment"
    assert assessment.high_impact_origin
    assert assessment.threshold_results["first_high_impact"]["trigger_hits"] == ["legacy"]
    assert persist().assessment_id == assessment.assessment_id
    assert draft.draft_version == start_version + 1
    with pytest.raises(ReviewConflict, match="draft version"):
        persist(expected_draft_version=start_version)

    validate = review_command(
        db,
        logical,
        "validate",
        impact_recommendation=ImpactDecision(classification="routine", reason="Narrower scope"),
    )
    with pytest.raises(PermissionError, match="role"):
        record_review(db, lead, investigation, validate, clock)
    engineer_event = record_review(db, engineer, investigation, validate, clock)
    assert engineer_event.impact_snapshot["engineer_recommended_classification"] == "routine"
    assert engineer_event.impact_snapshot["lead_confirmed_classification"] is None
    assert record_review(db, engineer, investigation, validate, clock) is engineer_event
    with pytest.raises(ReviewConflict, match="awaiting review"):
        persist()

    approve = review_command(
        db, logical, "approve", impact_confirmation=ImpactDecision(classification="routine")
    )
    with pytest.raises(PermissionError, match="role"):
        record_review(db, engineer, investigation, approve, clock)
    with pytest.raises(ValueError, match="override requires a reason"):
        record_review(db, lead, investigation, approve, clock)
    approve = approve.model_copy(
        update={
            "impact_confirmation": ImpactDecision(
                classification="routine", reason="Reviewed the revised scope"
            )
        }
    )
    with pytest.raises(IntegrityError, match="requires a reason"):
        record_review(db, lead, investigation, approve, clock)
    assert assessment.lead_confirmed_classification is None
    assert assessment.lead_override_reason is None
    event = record_review(
        db,
        lead,
        investigation,
        approve.model_copy(update={"reason": "Verified critical origin"}),
        clock,
    )
    assert event.impact_snapshot["lead_confirmed_classification"] == "routine"
    assert event.impact_snapshot["lead_override_reason"] == "Reviewed the revised scope"
    assert event.impact_snapshot["high_impact_origin"] is True
    assert engineer_event.impact_snapshot["lead_confirmed_classification"] is None


@pytest.mark.parametrize("recommended", [False, True], ids=["no-recommendation", "recommendation"])
def test_approval_justification_survives_correction_without_reassessment(review, recommended):
    db, clock, engineer, lead, investigation, logical = review
    origin = logical.current_revision_id
    origin_assessment = seed_impact(db, logical, "high_impact")
    recommendation = ImpactDecision(classification="routine", reason="Narrowed scope.")
    requested = recommendation if recommended else None
    correction = review_command(
        db,
        logical,
        "propose_correction",
        reason="New evidence",
        correction=correction_from_origin(db, logical),
        impact_recommendation=requested,
    )
    correction_event = record_review(db, engineer, investigation, correction, clock)
    assert correction_event.actor_id == engineer.actor_id
    assert correction_event.new_revision_id == logical.current_revision_id
    assert correction_event.successor_impact_recommendation == (
        recommendation.model_dump(mode="json") if recommended else None
    )
    assert correction_event.impact_snapshot["revision_id"] == str(origin)
    assert origin_assessment.engineer_reason is None
    revised = db.get(FindingRevision, (logical.state_id, logical.current_revision_id))
    assert revised.review_status == "awaiting_engineer_review"
    assert record_review(db, engineer, investigation, correction, clock) is correction_event
    successor = db.scalar(
        select(FindingImpactAssessment).where(
            FindingImpactAssessment.state_id == logical.state_id,
            FindingImpactAssessment.revision_id == logical.current_revision_id,
        )
    )
    assert successor.high_impact_origin
    expected_classification = recommendation.classification if recommended else None
    expected_reason = recommendation.reason if recommended else None
    assert successor.engineer_recommended_classification == expected_classification
    assert successor.engineer_reason == expected_reason
    assert successor.system_classification == "needs_assessment"
    assert successor.lead_confirmed_classification is None
    with pytest.raises(IntegrityError, match="Invalid finding review action"):
        record_review(
            db,
            lead,
            investigation,
            review_command(
                db,
                logical,
                "approve",
                reason="Reviewed origin",
                impact_confirmation=ImpactDecision(
                    classification="routine", reason="Scoped impact"
                ),
            ),
            clock,
        )
    validation = record_review(
        db, engineer, investigation, review_command(db, logical, "validate"), clock
    )
    assert validation.impact_snapshot["engineer_reason"] == expected_reason
    approve = review_command(db, logical, "approve")
    with pytest.raises(IntegrityError, match="requires Lead impact confirmation"):
        record_review(
            db, lead, investigation, approve.model_copy(update={"reason": "Reviewed origin"}), clock
        )
    approve = approve.model_copy(
        update={
            "impact_confirmation": ImpactDecision(classification="routine", reason="Scoped impact"),
        }
    )
    with pytest.raises(IntegrityError, match="requires a reason"):
        record_review(db, lead, investigation, approve, clock)
    assert successor.lead_confirmed_classification is None
    event = record_review(
        db, lead, investigation, approve.model_copy(update={"reason": "Reviewed origin"}), clock
    )
    assert event.impact_snapshot["high_impact_origin"] is True
    assert event.impact_snapshot["engineer_recommended_classification"] == expected_classification
    assert event.impact_snapshot["engineer_reason"] == expected_reason
    assert event.impact_snapshot["system_classification"] == "needs_assessment"
    assert event.impact_snapshot["threshold_results"]["high_impact_origin_revision_id"] == str(
        origin
    )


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
    record_review(db, engineer, investigation, review_command(db, logical, "validate"), clock)
    approve = review_command(
        db,
        logical,
        "approve",
        impact_confirmation=ImpactDecision(classification="routine", reason="Lead verified scope."),
    )
    record_review(db, lead, investigation, approve, clock)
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
            lead = create_review_lead(db, engineer, clock)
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
            act(
                lead,
                "approve",
                impact_confirmation=ImpactDecision(
                    classification="routine", reason="Lead verified scope."
                ),
            )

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
    ddl = migration_sql("downgrade", "0016_bulk_engineer_provenance:0006_actor_auth")
    with pytest.raises(DBAPIError, match="non-regenerable review data"), db.begin_nested():
        db.connection().exec_driver_sql(ddl)
    assert review_projection(db, logical) == before
    assert (
        db.scalar(text("SELECT version_num FROM alembic_version"))
        == "0016_bulk_engineer_provenance"
    )


@pytest.mark.parametrize("attributed_approval", [True, False], ids=["blocked", "allowed"])
def test_lead_impact_attribution_downgrade(populated_review_schema, attributed_approval):
    scoped, config, state = populated_review_schema
    clock = Clock()
    with Session(scoped) as db, db.begin():
        logical = db.scalar(
            select(LogicalFinding)
            .join(
                FindingRevisionCitation,
                (FindingRevisionCitation.state_id == LogicalFinding.state_id)
                & (FindingRevisionCitation.revision_id == LogicalFinding.current_revision_id),
            )
            .where(LogicalFinding.state_id == state)
        )
        actor, session = db.execute(
            select(WorkspaceActor, ActorSession)
            .join(ActorSession, ActorSession.actor_id == WorkspaceActor.actor_id)
            .where(
                WorkspaceActor.visitor_context_id == logical.visitor_context_id,
                WorkspaceActor.role == "engineer",
            )
        ).one()
        engineer = AuthSession(
            session_id=session.session_id,
            visitor_context_id=actor.visitor_context_id,
            actor_id=actor.actor_id,
            actor_ref=actor.actor_ref,
            display_name=actor.display_name,
            role="engineer",
            expires_at=session.expires_at,
        )
        if attributed_approval:
            seed_impact(db, logical, "routine")
        record_review(
            db,
            engineer,
            logical.investigation_id,
            review_command(db, logical, "validate"),
            clock,
        )
        if attributed_approval:
            lead = create_review_lead(db, engineer, clock)
            decision = ImpactDecision(classification="routine", reason="Lead verified scope")
            approval = record_review(
                db,
                lead,
                logical.investigation_id,
                review_command(db, logical, "approve", impact_confirmation=decision),
                clock,
            )
            assert approval.new_review_status == "approved"
            assert approval.lead_decision_session_id == lead.session_id
            assert approval.lead_decision_classification == decision.classification
            assert approval.lead_decision_reason == decision.reason

    review_events = text("SELECT to_jsonb(e) FROM finding_review_events e ORDER BY draft_version")
    with scoped.connect() as connection:
        before = connection.scalars(review_events).all()
    if attributed_approval:
        with pytest.raises(IntegrityError, match="Cannot downgrade with attributed Lead decisions"):
            command.downgrade(config, "0008_impact_approval")
    else:
        command.downgrade(config, "0008_impact_approval")
        with scoped.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                "0008_impact_approval"
            )
            event = connection.scalars(review_events).one()
            assert "lead_decision_session_id" not in event
            assert event["event_type"] == "validate"
        command.upgrade(config, "head")

    with scoped.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
            "0016_bulk_engineer_provenance"
        )
        assert connection.scalars(review_events).all() == before
        assert (
            connection.scalar(
                text("""
                SELECT tgenabled FROM pg_trigger
                WHERE tgrelid = 'finding_review_events'::regclass
                  AND tgname = 'verify_lead_impact_decision'
            """)
            )
            == "O"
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
            == "0016_bulk_engineer_provenance"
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


def test_followup_mode_history_requires_an_attributable_change(review):
    db, clock, engineer, _, investigation, logical = review
    mode_action = "request_further_investigation"
    # Historic requests had a reason but no recoverable choice of follow-up mode.
    old = record_review(
        db,
        engineer,
        investigation,
        review_command(db, logical, mode_action, reason="Which attempt was completed?"),
        clock,
    )
    assert old.follow_up_mode is None
    manual = record_review(
        db,
        engineer,
        investigation,
        review_command(
            db, logical, mode_action, reason="Inspect manually.", follow_up_mode="manual"
        ),
        clock,
        engineer_workflow=True,
    )
    assert manual.prior_review_status == manual.new_review_status == "needs_further_investigation"
    repeat = review_command(
        db,
        logical,
        mode_action,
        reason="Still manual.",
        follow_up_mode="manual",
    )
    # Even a persistence caller that bypasses the HTTP guard cannot append a no-op mode decision.
    with pytest.raises(IntegrityError, match="must change the follow-up mode"):
        record_review(db, engineer, investigation, repeat, clock)
    ai = record_review(
        db,
        engineer,
        investigation,
        review_command(
            db,
            logical,
            mode_action,
            reason="Can the provider correlate the capture?",
            follow_up_mode="ai",
        ),
        clock,
        engineer_workflow=True,
    )
    db.expire_all()
    assert ai.actor_id == engineer.actor_id
    assert [event.follow_up_mode for event in (old, manual, ai)] == [None, "manual", "ai"]
    assert [event.reason for event in (old, manual, ai)] == [
        "Which attempt was completed?",
        "Inspect manually.",
        "Can the provider correlate the capture?",
    ]
    assert logical.current_revision_id == old.revision_id == manual.revision_id == ai.revision_id
    assert ai.draft_version == manual.draft_version + 1


def test_explicit_validation_recommendation_retains_original_correction_audit(review):
    db, clock, engineer, _, investigation, logical = review
    original = ImpactDecision(classification="routine", reason="Review the narrower scope.")
    updated = ImpactDecision(classification="high_impact", reason="Other evidence needs review.")
    correction = review_command(
        db,
        logical,
        "propose_correction",
        reason="Constrain the claim.",
        correction=correction_from_origin(db, logical),
        impact_recommendation=original,
    )
    creation = record_review(db, engineer, investigation, correction, clock)
    assert creation.successor_impact_recommendation == original.model_dump(mode="json")
    validation = record_review(
        db,
        engineer,
        investigation,
        review_command(db, logical, "validate", impact_recommendation=updated),
        clock,
    )
    assert validation.impact_snapshot["engineer_recommended_classification"] == "high_impact"
    assert validation.impact_snapshot["engineer_reason"] == updated.reason
    assert validation.impact_snapshot["system_classification"] == "needs_assessment"
    assert validation.impact_snapshot["high_impact_origin"] is False
    db.refresh(creation)
    assert creation.successor_impact_recommendation == original.model_dump(mode="json")
