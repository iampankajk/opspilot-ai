import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from alembic import command as alembic
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_actor_auth import bootstrap_workspace, login_actor
from test_evidence import retrieve
from test_finding_review_persistence import migration_schema  # noqa: F401
from test_findings import ControlledProvider, endpoint, generate, prepare, read
from test_investigations import HEADERS

from app import finding_review
from app.catalog import canonical_digest
from app.finding_review_api import ReviewError
from app.findings_provider import ProviderResult
from app.main import create_app
from app.models import (
    AIGenerationRequest,
    CaseEvidenceLink,
    EvidenceRecord,
    FindingImpactAssessment,
    FindingReviewEvent,
    FindingRevision,
    WorkingDraft,
)

THREAD = "possible_duplicates"
CASE = "case-duplicate-001"
FOLLOWUP_OPENAPI_PATH = (
    "/api/v1/investigations/{investigation_id}/threads/{thread_kind}"
    "/cases/{case_id}/finding-followups"
)


@pytest.fixture
def review_api(migration_schema, monkeypatch):  # noqa: F811 -- fixture injection
    engine, settings, config = migration_schema
    alembic.upgrade(config, "head")
    monkeypatch.setattr("app.main.build_engine", lambda _: engine)
    app = create_app(settings.model_copy(update={"ai_findings_enabled": True}))
    with ExitStack() as stack:
        engineer, lead, foreign = [
            stack.enter_context(TestClient(app, base_url="https://localhost:3000"))
            for _ in range(3)
        ]
        owner = bootstrap_workspace(engineer).json()
        lead_credentials = next(a for a in owner["actor_credentials"] if a["role"] == "lead")
        assert (
            login_actor(
                lead,
                owner["visitor_context_id"],
                lead_credentials["actor_ref"],
                lead_credentials["access_code"],
            ).status_code
            == 200
        )
        app.state.findings_provider = ControlledProvider()
        workspace = prepare(engineer, THREAD, CASE)
        created = generate(engineer, workspace, THREAD, CASE)
        assert created.status_code == 201, created.text
        root = f"/api/v1/investigations/{workspace['investigation_id']}/findings"
        query = {"state_id": workspace["state_id"]}
        overview = engineer.get(root, params=query).json()
        finding = next(
            item for item in overview["findings"] if item["current_revision"]["citation_count"] > 0
        )
        detail = engineer.get(f"{root}/{finding['logical_finding_id']}", params=query).json()
        yield engine, app, engineer, lead, foreign, owner, workspace, root, detail


def detail_url(root, detail):
    return f"{root}/{detail['finding']['logical_finding_id']}"


def decision_url(root, detail):
    revision = detail["finding"]["current_revision"]["revision_id"]
    return f"{detail_url(root, detail)}/revisions/{revision}/engineer-decision"


def command(detail, **fields):
    return {
        "state_id": detail["state_id"],
        "expected_draft_version": detail["draft_version"],
        "idempotency_key": str(uuid4()),
    } | fields


def correction(detail, **fields):
    revision = detail["revisions"][-1]
    cols = ("claim", "kind", "proposed_status", "next_questions")
    citation_cols = (
        "source_key",
        "request_id",
        "evidence_record_id",
        "pointer",
        "role",
        "explanation",
        "copied_from_citation_id",
    )
    ordinals = {c["citation_id"]: c["ordinal"] for c in revision["citations"]}
    refs = {r["result_ref_id"]: r for r in revision["result_refs"]}
    payload = command(
        detail,
        expected_revision_id=revision["revision_id"],
        change_reason="Clarify evidence.",
        citations=[{f: c[f] for f in citation_cols} for c in revision["citations"]],
        **{f: revision[f] for f in cols},
    )
    for field in ("rationale", "limitations"):
        payload[field] = [
            {
                "text": statement["text"],
                "kind": statement["kind"],
                "citation_ordinals": [ordinals[c] for c in statement["citation_ids"]],
                "results": [
                    {"request_id": refs[r]["request_id"], "source_key": refs[r]["source_key"]}
                    for r in statement["result_ref_ids"]
                ],
            }
            for statement in revision[field]
        ]
    return payload | fields


def post(client, url, payload):
    return client.post(url, json=payload, headers=HEADERS)


def get_detail(client, root, detail):
    response = client.get(detail_url(root, detail), params={"state_id": detail["state_id"]})
    assert response.status_code == 200, response.text
    return response.json()


def test_workspace_and_role_boundaries_and_read_contract(review_api):
    _, _, engineer, lead, foreign, owner, workspace, root, detail = review_api
    query = {"state_id": workspace["state_id"]}
    url = decision_url(root, detail)
    payload = command(detail, action="validate")
    assert foreign.get(root, params=query).status_code == 401
    assert post(foreign, url, payload).status_code == 401
    assert bootstrap_workspace(foreign).status_code == 201
    assert foreign.get(detail_url(root, detail), params=query).status_code == 404
    assert post(foreign, url, payload).status_code == 404
    assert post(lead, url, payload).status_code == 403
    assert (
        post(lead, detail_url(root, detail) + "/corrections", correction(detail)).status_code == 403
    )
    assert engineer.post(url, json=payload).status_code == 403
    assert get_detail(lead, root, detail) == detail
    assert (
        lead.get(root, params=query | {"thread_kind": THREAD, "case_id": CASE}).status_code == 200
    )
    revision = detail["revisions"][0]
    assert revision["review_status"] == "awaiting_engineer_review"
    assert not revision["has_broken_citations"]
    assert revision["citations"][0]["value"] is not None
    assert revision["impact_assessment"]["persisted"] is False
    assert "access_code" not in str(detail)
    for forbidden in (
        "actor_id",
        "impact_confirmation",
        "impact_facts",
        "evidence_quality",
        "ruleset_version",
        "impact_snapshot",
        "bulk_batch_id",
    ):
        assert post(engineer, url, payload | {forbidden: {}}).status_code == 422
    assert post(engineer, url, payload | {"action": "approve"}).status_code == 422
    assert get_detail(engineer, root, detail)["audit_events"] == []
    assert owner["current_session"]["role"] == "engineer"


def test_validate_recommend_retry_and_legacy_contract(review_api):
    _, _, client, _, _, owner, workspace, root, detail = review_api
    cases_url = root.removesuffix("/findings") + f"/threads/{THREAD}/cases"
    query = {"state_id": workspace["state_id"]}

    def progress():
        rows = client.get(cases_url, params=query).json()["cases"]
        return next(row["investigation_progress"] for row in rows if row["case_id"] == CASE)

    assert progress() == "not_started"
    legacy = read(client, workspace, THREAD, CASE).json()["findings"]
    payload = command(
        detail,
        action="validate",
        impact_recommendation={"classification": "routine", "reason": "Please verify scope."},
    )
    url = decision_url(root, detail)
    response = post(client, url, payload)
    assert response.status_code == 200, response.text
    event = response.json()["event"]
    assert event["actor_id"] == owner["current_session"]["actor_id"]
    assert event["prior_review_status"] == "awaiting_engineer_review"
    assert event["new_review_status"] == "awaiting_lead_review"
    assert event["impact_snapshot"]["system_classification"] == "needs_assessment"
    assert event["impact_snapshot"]["threshold_results"]["classification_rationale"]
    assert event["impact_snapshot"]["engineer_recommended_classification"] == "routine"
    assert event["impact_snapshot"]["lead_confirmed_classification"] is None
    assert post(client, url, payload).json() == response.json()
    assert post(client, url, payload | {"reason": "Different input"}).status_code == 409
    current = get_detail(client, root, detail)
    assert current["audit_events"] == [event]
    assert post(client, url, command(current, action="validate")).status_code == 409
    assert progress() == "in_progress"
    assert read(client, workspace, THREAD, CASE).json()["findings"] == legacy


@pytest.mark.parametrize(
    "action,status",
    [
        ("reject_validation", "validation_rejected"),
        ("request_further_investigation", "needs_further_investigation"),
    ],
)
def test_required_reason_and_correction_lineage(review_api, action, status):
    _, _, client, _, _, _, _, root, detail = review_api
    url = decision_url(root, detail)
    payload = command(detail, action=action, reason="  ")
    assert post(client, url, payload).status_code == 422
    response = post(client, url, payload | {"reason": "The interpretation needs review."})
    assert response.status_code == 200, response.text
    assert response.json()["event"]["new_review_status"] == status
    current = get_detail(client, root, detail)
    correction_url = detail_url(root, current) + "/corrections"
    assert post(client, correction_url, correction(current)).status_code == 409
    payload = correction(current, claim="The retained references warrant closer inspection.")
    response = post(client, correction_url, payload)
    assert response.status_code == 201, response.text
    assert post(client, correction_url, payload).json() == response.json()
    updated = get_detail(client, root, detail)
    old, new = updated["revisions"]
    assert old["is_superseded"] and old["review_status"] == status
    assert old["claim"] == detail["revisions"][0]["claim"]
    assert new["parent_revision_id"] == old["revision_id"]
    assert new["source"] == "human_corrected"
    assert new["review_status"] == "awaiting_engineer_review"
    assert new["impact_assessment"]["system_classification"] == "needs_assessment"
    assert (
        new["citations"][0]["copied_from_citation_id"]
        == old["citations"][0]["copied_from_citation_id"]
    )
    assert post(client, url, command(updated, action="validate")).status_code == 409
    assert (
        post(client, decision_url(root, updated), command(updated, action="validate")).status_code
        == 200
    )


def test_missing_citations_invalid_references_and_uncertain_reassessment(review_api):
    _, _, client, _, _, _, _, root, detail = review_api
    url = detail_url(root, detail) + "/corrections"
    malformed = correction(detail, claim="Test invalid locator.")
    malformed["citations"][0]["pointer"] = "/payload/does-not-exist"
    assert post(client, url, malformed).status_code == 422

    malformed = correction(detail, claim="Test invalid result.")
    malformed["rationale"][0]["results"] = [
        {"request_id": str(uuid4()), "source_key": "internal_payments"}
    ]
    assert post(client, url, malformed).status_code == 422
    malformed = correction(detail, claim="Test invalid statement citation.")
    malformed["rationale"][0]["citation_ordinals"] = [9999]
    assert post(client, url, malformed).status_code == 422
    assert get_detail(client, root, detail) == detail
    corrected = post(
        client,
        url,
        correction(
            detail,
            kind="hypothesis",
            proposed_status="inconclusive",
            citations=[],
            rationale=[
                {"text": "The outcome needs investigation.", "kind": "unverified_hypothesis"}
            ],
            limitations=[],
        ),
    )
    assert corrected.status_code == 201, corrected.text
    updated = get_detail(client, root, detail)
    revision = updated["revisions"][-1]
    assert revision["has_broken_citations"]
    assert revision["impact_assessment"]["system_classification"] == "needs_assessment"
    assert (
        post(
            client,
            decision_url(root, updated),
            command(updated, action="validate"),
        ).status_code
        == 422
    )
    assert get_detail(client, root, detail) == updated


def test_successful_followup_is_explicit_fenced_and_idempotent(review_api):
    engine, app, client, lead, _, _, workspace, root, detail = review_api
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    payload = command(
        detail,
        logical_finding_id=detail["finding"]["logical_finding_id"],
        expected_revision_id=detail["revisions"][0]["revision_id"],
        evidence_request_id=workspace["evidence_request_id"],
        reason="Recheck the claim.",
    )
    assert post(lead, url, payload).status_code == 403
    assert post(client, url, payload).status_code == 409
    assert app.state.findings_provider.generate_calls == 1
    decision = post(
        client,
        decision_url(root, detail),
        command(
            detail,
            action="request_further_investigation",
            reason="Check again.",
            follow_up_mode="ai",
        ),
    )
    assert decision.status_code == 200
    assert app.state.findings_provider.generate_calls == 1
    assert post(client, url, payload).status_code == 409
    evidence = retrieve(
        client, workspace | {"draft_version": decision.json()["draft_version"]}, THREAD, CASE
    )
    assert evidence.status_code == 200, evidence.text
    payload.update(
        expected_draft_version=evidence.json()["draft_version"],
        evidence_request_id=evidence.json()["evidence_request_id"],
    )
    completed = post(client, url, payload)
    assert completed.status_code == 201, completed.text
    assert post(client, url, payload).json() == completed.json()
    assert post(client, url, payload | {"reason": "Different input."}).status_code == 409
    assert app.state.findings_provider.generate_calls == 2
    fresh = get_detail(client, root, detail)
    old, current = fresh["revisions"]
    assert old["is_superseded"] and old["review_status"] == "needs_further_investigation"
    assert current["source"] == "ai_followup"
    assert current["parent_revision_id"] == old["revision_id"]
    assert current["origin_evidence_request_id"] == payload["evidence_request_id"]
    assert current["review_status"] == "awaiting_engineer_review"
    assert [item["event_type"] for item in fresh["audit_events"]] == [
        "request_further_investigation",
        "publish_followup",
    ]
    with Session(engine) as db:
        generation = db.get(
            AIGenerationRequest,
            (
                UUID(detail["state_id"]),
                UUID(current["origin_generation_id"]),
            ),
        )
        assert generation.generation_kind == "followup"
        assert generation.status == "completed"
        assert generation.follow_up_of_logical_finding_id == UUID(payload["logical_finding_id"])
        assert generation.input_bundle["context"]["prior_claim"] == old["claim"]
        assert generation.input_bundle["context"]["investigation_question"] == "Check again."
        assert payload["idempotency_key"] not in str(generation.input_bundle)
    assert len(read(client, workspace, THREAD, CASE).json()["generation_history"]) == 1


def test_failed_followup_replay_and_shared_attempt_limit(review_api):
    _, app, client, _, _, _, workspace, root, detail = review_api
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    result = post(
        client,
        decision_url(root, detail),
        command(
            detail,
            action="request_further_investigation",
            reason="Check again.",
            follow_up_mode="ai",
        ),
    ).json()
    payload = command(
        result,
        logical_finding_id=detail["finding"]["logical_finding_id"],
        expected_revision_id=detail["revisions"][0]["revision_id"],
        evidence_request_id=workspace["evidence_request_id"],
        reason="New pass.",
    )
    provider = ControlledProvider(
        lambda *_: ProviderResult(
            '{"schema_version":"task5.v1","findings":[],"no_findings_reason":"no_assessable_claims"}'
        )
    )
    app.state.findings_provider = provider
    app.state.settings = app.state.settings.model_copy(
        update={"ai_findings_max_attempts_per_case": 2}
    )
    failure = post(client, url, payload)
    assert failure.status_code == 422, failure.text
    assert failure.json()["error"]["code"] == "AI_FOLLOWUP_NO_FINDING"
    assert post(client, url, payload).json()["error"]["code"] == "AI_FOLLOWUP_NO_FINDING"
    latest = get_detail(client, root, detail)
    assert len(latest["revisions"]) == len(latest["audit_events"]) == 1
    blocked = post(
        client,
        url,
        payload
        | {
            "expected_draft_version": latest["draft_version"],
            "idempotency_key": str(uuid4()),
        },
    )
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "AI_ATTEMPT_LIMIT"
    assert provider.generate_calls == 1


@pytest.mark.parametrize("same_key", [True, False])
@pytest.mark.parametrize("action,success", [("validate", 200), ("propose_correction", 201)])
def test_concurrent_api_commands_create_one_attributable_event(
    review_api, same_key, action, success
):
    engine, app, client, _, _, owner, _, root, detail = review_api
    recommendation = {"classification": "routine", "reason": "Review a narrower scope."}
    if action == "validate":
        url = decision_url(root, detail)
        first = command(detail, action=action)
    else:
        url = detail_url(root, detail) + "/corrections"
        first = correction(detail, claim="A narrower claim.", impact_recommendation=recommendation)
    second = first if same_key else first | {"idempotency_key": str(uuid4())}
    barrier = Barrier(2)

    def send(payload):
        with TestClient(app, base_url="https://localhost:3000", cookies=client.cookies) as peer:
            barrier.wait(timeout=5)
            return post(peer, url, payload)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(send, [first, second]))
    assert sorted(r.status_code for r in results) == (
        [success, success] if same_key else [success, 409]
    )
    if same_key:
        assert results[0].json() == results[1].json()
    with Session(engine) as db:
        events = db.scalars(
            select(FindingReviewEvent).where(
                FindingReviewEvent.state_id == UUID(detail["state_id"])
            )
        ).all()
        assert len(events) == 1
        assert events[0].actor_id == UUID(owner["current_session"]["actor_id"])
        if action == "propose_correction":
            assert events[0].successor_impact_recommendation == recommendation
            assessments = db.scalars(
                select(FindingImpactAssessment).where(
                    FindingImpactAssessment.state_id == events[0].state_id,
                    FindingImpactAssessment.engineer_recommended_classification.is_not(None),
                )
            ).all()
            assert len(assessments) == 1
            assert assessments[0].revision_id == events[0].new_revision_id
        draft = db.get(WorkingDraft, UUID(detail["investigation_id"]))
        assert draft.draft_version == detail["draft_version"] + 1


def test_persistence_failure_rolls_back_assessment_revision_event_and_version(
    review_api, monkeypatch
):
    engine, _, client, _, _, _, _, root, detail = review_api
    original = finding_review.persist_correction

    def fail_after_insert(*args, **kwargs):
        original(*args, **kwargs)
        raise IntegrityError("injected failure after successor writes", {}, RuntimeError())

    url = detail_url(root, detail) + "/corrections"
    payload = correction(detail, claim="A more narrowly scoped conclusion.")
    with monkeypatch.context() as patch:
        patch.setattr(finding_review, "persist_correction", fail_after_insert)
        assert post(client, url, payload).status_code == 503
    assert get_detail(client, root, detail) == detail
    with Session(engine) as db:
        state = UUID(detail["state_id"])
        for model, expected in ((FindingRevision, 4), (FindingImpactAssessment, 0)):
            count = db.scalar(
                select(func.count()).select_from(model).where(model.state_id == state)
            )
            assert count == expected
    assert post(client, url, payload).status_code == 201


def test_high_impact_origin_survives_removal_of_supporting_citations(review_api):
    _, _, client, _, _, _, _, root, detail = review_api
    url = detail_url(root, detail) + "/corrections"
    payload = correction(detail, claim="The retained sources raise a duplicate capture concern.")
    for source, record, pointer in (
        ("zendesk", "SYN-ZD-TICKET-002", "/payload/Reported issue"),
        ("internal_payments", "SYN-PO-ATT-002-B", "/payload/Capture reference"),
        ("stripe", "SYN-STRIPE-DUP-001", "/payload/Returned lifecycle events"),
    ):
        payload["citations"].append(
            {
                "source_key": source,
                "evidence_record_id": record,
                "pointer": pointer,
                "role": "context",
                "explanation": "Retained synthetic case evidence.",
            }
        )
    response = post(client, url, payload)
    assert response.status_code == 201, response.text
    assessed = get_detail(client, root, detail)
    impact = assessed["revisions"][-1]["impact_assessment"]
    assert impact["system_classification"] == "high_impact"
    assert impact["trigger_hits"] == ["duplicate_charge_or_capture"]
    assert impact["threshold_results"]["critical_risks"]["duplicate_charge_or_capture"]["evidence"]

    revised = post(
        client,
        url,
        correction(
            assessed,
            kind="hypothesis",
            proposed_status="inconclusive",
            citations=[],
            rationale=[{"text": "The scope is unknown.", "kind": "unverified_hypothesis"}],
            limitations=[],
            impact_recommendation={"classification": "routine", "reason": "Narrowed scope."},
        ),
    )
    assert revised.status_code == 201, revised.text
    updated = get_detail(client, root, detail)
    previous, current = updated["revisions"][-2:]
    impact = current["impact_assessment"]
    assert impact["system_classification"] == "needs_assessment"
    assert impact["engineer_recommended_classification"] == "routine"
    assert impact["high_impact_origin"]
    assert impact["threshold_results"]["high_impact_origin_revision_id"] == previous["revision_id"]
    assert updated["audit_events"][-1]["impact_snapshot"]["system_classification"] == "high_impact"


def test_conflicting_authoritative_case_counts_remain_unresolved(review_api):
    engine, _, client, _, _, _, _, root, detail = review_api
    payload = correction(detail, claim="The sources disagree on the affected customer count.")
    with Session(engine) as db, db.begin():
        state_id = UUID(detail["state_id"])
        for count in (1, 100):
            record_id = f"test-impact-{uuid4()}"
            source = "internal_payments"
            record = {
                "impact_evidence_v1": {
                    "case_id": CASE,
                    "subject": "same-operation",
                    "coverage": "case",
                    "kind": "affected_customer_ids",
                    "customer_ids": [f"customer-{i}" for i in range(count)],
                }
            }
            db.add(
                EvidenceRecord(
                    state_id=state_id,
                    evidence_record_id=record_id,
                    source_key=source,
                    source_name=source,
                    record_type="test_impact_observation",
                    fixture_provenance={},
                    source_digest=canonical_digest(record),
                    payload=record,
                    raw_markdown="",
                    timestamps=[],
                    field_provenance={},
                )
            )
            db.flush()
            db.add(
                CaseEvidenceLink(
                    state_id=state_id,
                    case_id=CASE,
                    evidence_record_id=record_id,
                    category="direct_ref_match",
                    matched_fields={},
                    explanation="Synthetic case evidence.",
                )
            )
            payload["citations"].append(
                {
                    "source_key": source,
                    "evidence_record_id": record_id,
                    "pointer": "/payload/impact_evidence_v1",
                    "role": "supports",
                    "explanation": "This text is an Engineer assertion, not an impact input.",
                }
            )
    response = post(client, detail_url(root, detail) + "/corrections", payload)
    assert response.status_code == 201, response.text
    updated = get_detail(client, root, detail)
    assessment = updated["revisions"][-1]["impact_assessment"]
    assert assessment["system_classification"] == "needs_assessment"
    rule = assessment["threshold_results"]["affected_customers"]
    assert rule["status"] == "insufficient_data"
    assert rule["reason"] == "conflicting"
    assert len(rule["evidence"]) == 2


def test_correction_top_level_result_refs_bind_to_statements(review_api):
    _, _, client, _, _, _, workspace, root, detail = review_api
    url = detail_url(root, detail) + "/corrections"
    payload = correction(
        detail,
        rationale=[{"text": "Review the retained source outcome.", "kind": "evidence_statement"}],
        result_refs=[
            {
                "statement_kind": "rationale",
                "statement_index": 0,
                "request_id": workspace["evidence_request_id"],
                "source_key": "internal_payments",
            }
        ],
    )
    response = post(client, url, payload)
    assert response.status_code == 201, response.text
    revision = get_detail(client, root, detail)["revisions"][-1]
    assert revision["rationale"][0]["result_ref_ids"] == [
        revision["result_refs"][0]["result_ref_id"]
    ]
    assert revision["result_refs"][0]["request_id"] == workspace["evidence_request_id"]


def followup_payload(detail, workspace, **fields):
    return command(
        detail,
        **(
            {
                "logical_finding_id": detail["finding"]["logical_finding_id"],
                "expected_revision_id": detail["revisions"][-1]["revision_id"],
                "evidence_request_id": workspace["evidence_request_id"],
                "reason": "Run the selected evidence again.",
            }
            | fields
        ),
    )


def further(client, root, detail, **fields):
    return post(
        client,
        decision_url(root, detail),
        command(
            detail,
            action="request_further_investigation",
            **({"reason": "What does the retained payment trace establish?"} | fields),
        ),
    )


def test_review_regression_node_parses_actual_post_review_case_list(review_api):
    _, _, client, _, _, _, _, root, detail = review_api
    assert (
        post(client, decision_url(root, detail), command(detail, action="validate")).status_code
        == 200
    )
    response = client.get(
        root.removesuffix("/findings") + f"/threads/{THREAD}/cases",
        params={"state_id": detail["state_id"]},
    )
    assert response.status_code == 200
    assert any(c["investigation_progress"] == "in_progress" for c in response.json()["cases"])
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            """
            import assert from 'node:assert/strict';
            import { readFileSync } from 'node:fs';
            import { parseCaseList } from './lib/investigations.ts';
            const payload = JSON.parse(readFileSync(0, 'utf-8'));
            const response = parseCaseList(payload, {
              investigation_id: payload.investigation_id,
              state_id: payload.state_id,
              thread_kind: payload.thread_kind,
            });
            assert.deepEqual(response.cases, payload.cases);
        """,
        ],
        input=response.text,
        text=True,
        capture_output=True,
        cwd=Path(__file__).resolve().parents[2] / "frontend",
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_review_regression_pre_review_impact_is_read_only(review_api):
    engine, _, client, lead, _, _, _, root, detail = review_api
    preview = detail["revisions"][0]["impact_assessment"]
    assert preview is not None
    assert preview["assessment_id"] is None
    assert preview["system_classification"] == "needs_assessment"
    assert preview["threshold_results"]["unresolved_rules"]
    assert get_detail(client, root, detail) == get_detail(lead, root, detail) == detail
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(FindingImpactAssessment)) == 0
        assert db.scalar(select(func.count()).select_from(FindingReviewEvent)) == 0
        assert (
            db.get(WorkingDraft, UUID(detail["investigation_id"])).draft_version
            == detail["draft_version"]
        )
    event = post(client, decision_url(root, detail), command(detail, action="validate"))
    assert event.status_code == 200
    impact = get_detail(client, root, detail)["revisions"][0]["impact_assessment"]
    assert impact["assessment_id"] is not None
    assert impact["threshold_results"] == preview["threshold_results"]


@pytest.mark.parametrize("extra,expected", [(-1, 201), (0, 201), (1, 413)])
def test_review_regression_correction_utf8_bound(review_api, extra, expected):
    _, _, client, _, _, _, _, root, detail = review_api
    payload = correction(
        detail,
        claim="A narrower finding.",
        change_reason="é" * 1900,
        impact_recommendation={"classification": "routine", "reason": "Verify the revised scope."},
    )
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(encoded) > 4096
    size = 32 * 1024 + extra
    response = client.post(
        detail_url(root, detail) + "/corrections",
        content=encoded.ljust(size),
        headers=HEADERS | {"Content-Type": "application/json"},
    )
    assert response.status_code == expected, response.text
    if expected == 413:
        assert get_detail(client, root, detail) == detail
    raw = b"{}" + b" " * 4095
    denied = client.post(
        decision_url(root, detail),
        content=raw,
        headers=HEADERS | {"Content-Type": "application/json"},
    )
    assert denied.status_code == 413


@pytest.mark.parametrize(
    "provider_result,status,error_code",
    [
        (ProviderResult("{"), 502, "AI_OUTPUT_INVALID"),
        (ProviderResult("", status="failed"), 503, "AI_PROVIDER_UNAVAILABLE"),
    ],
)
def test_review_regression_failed_followup_owns_key(
    review_api, provider_result, status, error_code
):
    _, app, client, _, _, _, workspace, root, detail = review_api
    started = further(client, root, detail, follow_up_mode="ai")
    assert started.status_code == 200
    current = get_detail(client, root, detail)
    payload = followup_payload(current, workspace)
    app.state.findings_provider = ControlledProvider(lambda *_: provider_result)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    failed = post(client, url, payload)
    assert failed.status_code == status
    operation = app.openapi()["paths"][FOLLOWUP_OPENAPI_PATH]["post"]
    media = operation["responses"][str(status)]["content"]["application/json"]
    assert media["schema"] == {"$ref": "#/components/schemas/ReviewError"}
    error = ReviewError.model_validate(failed.json()).error
    assert error.code == error_code and error.retryable
    assert str(error.request_id) == failed.headers["x-request-id"]
    assert {"generation_id", "state_id", "draft_version"} <= error.details.keys()
    current = get_detail(client, root, detail)
    assert len(current["revisions"]) == len(current["audit_events"]) == 1
    response = post(
        client,
        detail_url(root, detail) + "/corrections",
        correction(
            current,
            claim="A different command.",
            idempotency_key=payload["idempotency_key"],
        ),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert post(client, url, payload).json()["error"]["code"] == error_code


def test_review_regression_manual_intent_survives_reload(review_api):
    _, _, client, _, _, _, workspace, root, detail = review_api
    requested = further(client, root, detail, follow_up_mode="manual")
    assert requested.status_code == 200
    current = get_detail(client, root, detail)
    event = current["audit_events"][-1]
    assert event.get("follow_up_mode") == "manual"
    assert event["reason"] == "What does the retained payment trace establish?"
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    assert post(client, url, followup_payload(current, workspace)).json()["error"]["code"] == (
        "FOLLOWUP_MODE_REQUIRES_AI"
    )


def test_review_regression_unknown_case_filters_are_empty(review_api):
    _, _, client, _, _, _, _, root, detail = review_api
    for scope in ({}, {"thread_kind": THREAD}):
        response = client.get(
            root,
            params={
                "state_id": detail["state_id"],
                "case_id": "unknown-case",
            }
            | scope,
        )
        assert response.status_code == 200
        assert response.json()["findings"] == []
        assert response.json()["counts_by_status"] == {}


def test_review_regression_openapi_documents_security_and_conflicts():
    schema = create_app().openapi()
    decide = next(
        path["post"]
        for name, path in schema["paths"].items()
        if name.endswith("/engineer-decision")
    )
    assert decide.get("security")
    assert {"401", "403", "404", "409"} <= set(decide["responses"])
    assert {"Origin", "X-OpsPilot-Request"} <= {
        param["name"] for param in decide["parameters"] if param["in"] == "header"
    }


def test_legitimate_mode_change_is_audited_and_passes_question_to_provider(review_api):
    engine, app, client, _, _, owner, workspace, root, detail = review_api
    implicit_manual = further(client, root, detail)
    assert implicit_manual.status_code == 200
    assert implicit_manual.json()["event"]["follow_up_mode"] == "manual"
    current = get_detail(client, root, detail)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    assert post(client, url, followup_payload(current, workspace)).status_code == 409
    assert further(client, root, current, follow_up_mode="manual").status_code == 409
    change = command(
        current,
        action="request_further_investigation",
        follow_up_mode="ai",
        reason="Which of these references identify a separate capture?",
    )
    mode_change = post(client, decision_url(root, current), change)
    assert mode_change.status_code == 200, mode_change.text
    assert post(client, decision_url(root, current), change).json() == mode_change.json()
    event = mode_change.json()["event"]
    assert event["follow_up_mode"] == "ai"
    assert event["actor_id"] == owner["current_session"]["actor_id"]
    assert (
        event["prior_review_status"] == event["new_review_status"] == "needs_further_investigation"
    )
    reloaded = get_detail(client, root, detail)
    assert len(reloaded["revisions"]) == 1
    assert [e["follow_up_mode"] for e in reloaded["audit_events"]] == ["manual", "ai"]
    with Session(engine) as db:
        row = db.get(FindingReviewEvent, (UUID(detail["state_id"]), UUID(event["event_id"])))
        assert (row.follow_up_mode, row.reason) == ("ai", change["reason"])

    captured = []

    def inspect_provider(result, bundle):
        captured.append(bundle["context"]["investigation_question"])
        return result

    app.state.findings_provider.transform = inspect_provider
    evidence = retrieve(
        client, workspace | {"draft_version": reloaded["draft_version"]}, THREAD, CASE
    )
    assert evidence.status_code == 200
    payload = followup_payload(
        reloaded,
        workspace,
        evidence_request_id=evidence.json()["evidence_request_id"],
        expected_draft_version=evidence.json()["draft_version"],
    )
    response = post(client, url, payload)
    assert response.status_code == 201, response.text
    assert captured == [change["reason"]]
    assert response.json()["event"]["follow_up_mode"] == "ai"


def test_correction_key_prevents_followup_on_another_finding(review_api):
    _, app, client, _, _, _, workspace, root, detail = review_api
    corrected = post(
        client,
        detail_url(root, detail) + "/corrections",
        payload := correction(detail, claim="Limit the conclusion to the cited event."),
    )
    assert corrected.status_code == 201
    overview = client.get(root, params={"state_id": detail["state_id"]}).json()
    other = next(
        item
        for item in overview["findings"]
        if item["logical_finding_id"] != detail["finding"]["logical_finding_id"]
    )
    sibling = client.get(
        f"{root}/{other['logical_finding_id']}", params={"state_id": detail["state_id"]}
    ).json()
    assert further(client, root, sibling, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, sibling)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    reused = post(
        client,
        url,
        followup_payload(
            current,
            workspace,
            idempotency_key=payload["idempotency_key"],
        ),
    )
    assert reused.status_code == 409
    assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert app.state.findings_provider.generate_calls == 1
    assert (
        post(client, detail_url(root, detail) + "/corrections", payload).json() == corrected.json()
    )


def test_pending_followup_owns_key_during_provider_call(review_api):
    _, app, client, _, _, _, workspace, root, detail = review_api
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)
    payload = followup_payload(current, workspace)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    entered, release = Event(), Event()

    class PausedProvider(ControlledProvider):
        async def generate(self, bundle, *, timeout):
            entered.set()
            assert await asyncio.to_thread(release.wait, 8)
            return ProviderResult("", status="failed")

    app.state.findings_provider = PausedProvider()
    with ThreadPoolExecutor() as pool:
        future = pool.submit(post, client, url, payload)
        try:
            assert entered.wait(5)
            active = get_detail(client, root, detail)
            other = post(
                client,
                detail_url(root, detail) + "/corrections",
                correction(
                    active,
                    claim="Same key while provider runs.",
                    idempotency_key=payload["idempotency_key"],
                ),
            )
            assert other.status_code == 409
            assert other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
            retry = post(client, url, payload)
            assert retry.json()["error"]["code"] == "OPERATION_IN_PROGRESS"
        finally:
            release.set()
        assert future.result().status_code == 503
    latest = get_detail(client, root, detail)
    assert len(latest["audit_events"]) == len(latest["revisions"]) == 1


def test_correction_schema_collection_limit_is_atomic(review_api):
    _, _, client, _, _, _, _, root, detail = review_api
    payload = correction(detail, next_questions=["Which transaction?"] * 9)
    response = post(client, detail_url(root, detail) + "/corrections", payload)
    assert response.status_code == 422
    assert get_detail(client, root, detail) == detail


@pytest.mark.parametrize("classification", [None, "routine", "high_impact", "needs_assessment"])
def test_correction_successor_impact_recommendation(review_api, classification):
    _, _, client, lead, foreign, owner, _, root, detail = review_api
    url = detail_url(root, detail) + "/corrections"
    recommendation = (
        {"classification": classification, "reason": "Review the narrower evidence."}
        if classification is not None
        else None
    )
    payload = correction(detail, claim="A narrower conclusion for review.")
    if recommendation:
        payload["impact_recommendation"] = recommendation
    assert bootstrap_workspace(foreign).status_code == 201
    assert post(foreign, url, payload).status_code == 404
    assert post(lead, url, payload).status_code == 403
    result = post(client, url, payload)
    assert result.status_code == 201, result.text
    receipt = result.json()
    assert receipt["event"]["successor_impact_recommendation"] == recommendation
    assert receipt["event"]["actor_id"] == owner["current_session"]["actor_id"]
    assert receipt["event"]["impact_snapshot"]["engineer_recommended_classification"] is None
    assert post(client, url, payload).json() == receipt
    conflict = post(
        client,
        url,
        payload
        | {
            "impact_recommendation": {"classification": "routine", "reason": "Different rationale."}
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    current = get_detail(client, root, detail)
    before, successor = current["revisions"]
    assert successor["revision_id"] == receipt["event"]["new_revision_id"]
    assert successor["review_status"] == "awaiting_engineer_review"
    assert before["impact_assessment"]["engineer_recommended_classification"] is None
    impact = successor["impact_assessment"]
    assert impact["engineer_recommended_classification"] == classification
    assert impact["engineer_reason"] == (recommendation["reason"] if recommendation else None)
    assert impact["system_classification"] == before["impact_assessment"]["system_classification"]
    assert impact["ruleset_version"] == before["impact_assessment"]["ruleset_version"]
    assert impact["lead_confirmed_classification"] is None
    stale = post(
        client,
        url,
        payload
        | {
            "idempotency_key": str(uuid4()),
            "expected_draft_version": current["draft_version"],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "STALE_FINDING_REVISION"

    validated = post(client, decision_url(root, current), command(current, action="validate"))
    assert validated.status_code == 200
    snapshot = validated.json()["event"]["impact_snapshot"]
    assert snapshot["engineer_recommended_classification"] == classification
    assert snapshot["engineer_reason"] == impact["engineer_reason"]
    assert get_detail(lead, root, detail)["revisions"][-1]["impact_assessment"] == impact


@pytest.mark.parametrize(
    "recommendation",
    [
        {"classification": "critical", "reason": "Review the scope."},
        {"classification": "routine"},
        {"classification": "routine", "reason": "  "},
        {"classification": "routine", "reason": "x" * 2001},
        {"classification": "routine", "reason": "Review scope.", "ruleset_version": "client"},
    ],
)
def test_correction_rejects_invalid_impact_recommendation(review_api, recommendation):
    _, _, client, _, _, _, _, root, detail = review_api
    payload = correction(
        detail, claim="A narrower conclusion.", impact_recommendation=recommendation
    )
    response = post(client, detail_url(root, detail) + "/corrections", payload)
    assert response.status_code == 422
    assert get_detail(client, root, detail) == detail


def test_correction_recommendation_failure_rolls_back_entire_command(review_api, monkeypatch):
    engine, _, client, _, _, _, _, root, detail = review_api
    original = finding_review.apply_impact_decision

    def fail_after_recommendation(db, revision, case_id, actor, command):
        original(db, revision, case_id, actor, command)
        assert revision.parent_revision_id is not None
        assert finding_review.revision_assessment(db, revision).engineer_reason == "Review scope."
        raise IntegrityError("injected successor assessment write failure", {}, RuntimeError())

    url = detail_url(root, detail) + "/corrections"
    payload = correction(
        detail,
        claim="A narrower claim.",
        impact_recommendation={"classification": "routine", "reason": "Review scope."},
    )
    with monkeypatch.context() as patch:
        patch.setattr(finding_review, "apply_impact_decision", fail_after_recommendation)
        assert post(client, url, payload).status_code == 503
    assert get_detail(client, root, detail) == detail
    with Session(engine) as db:
        state_id = UUID(detail["state_id"])
        for model in (FindingReviewEvent, FindingImpactAssessment):
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(
                        model.state_id == state_id,
                    )
                )
                == 0
            )
        assert (
            db.get(WorkingDraft, UUID(detail["investigation_id"])).draft_version
            == detail["draft_version"]
        )
    assert post(client, url, payload).status_code == 201


def test_correction_recommendation_and_followup_failures_are_documented():
    schema = create_app().openapi()
    models = schema["components"]["schemas"]
    correction_properties = models["EngineerCorrection"]["properties"]
    assert correction_properties["impact_recommendation"]["anyOf"][0] == (
        {"$ref": "#/components/schemas/EngineerRecommendation"}
    )
    assert set(models["EngineerRecommendation"]["required"]) == {"classification", "reason"}
    assert "successor_impact_recommendation" in models["ReviewEventView"]["properties"]
    responses = schema["paths"][FOLLOWUP_OPENAPI_PATH]["post"]["responses"]
    for status, code in (("502", "AI_OUTPUT_INVALID"), ("503", "AI_PROVIDER_UNAVAILABLE")):
        assert code in responses[status]["description"]
        assert responses[status]["content"]["application/json"]["schema"] == (
            {"$ref": "#/components/schemas/ReviewError"}
        )


@pytest.mark.parametrize("reuse_target_citations", [False, True])
def test_followup_rejects_neighboring_same_case_claim(review_api, reuse_target_citations):
    engine, app, client, _, _, _, workspace, root, detail = review_api
    overview = client.get(root, params={"state_id": detail["state_id"]}).json()
    neighbor = next(
        item
        for item in overview["findings"]
        if item["current_revision"]["claim"] == "The customer was charged only once."
    )
    neighbor_detail = client.get(
        f"{root}/{neighbor['logical_finding_id']}", params={"state_id": detail["state_id"]}
    ).json()
    assert detail["revisions"][0]["claim"].startswith("Two distinct internal attempt records")
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)

    def neighboring_output(result, _bundle):
        result_data = json.loads(result.output_json)
        item = result_data["findings"][0]
        item.update(
            kind="hypothesis",
            claim="The customer was charged only once.",
            proposed_status="inconclusive",
        )
        if not reuse_target_citations:
            item["citations"] = [
                {
                    key: citation[key]
                    for key in ("evidence_record_id", "pointer", "role", "explanation")
                }
                for citation in neighbor_detail["revisions"][0]["citations"]
            ]
            item["rationale"] = [
                {
                    "text": "Issuer posting cannot be established from the returned extract.",
                    "kind": "unverified_hypothesis",
                    "citation_indexes": list(range(len(item["citations"]))),
                    "result_source_keys": [],
                }
            ]
        return ProviderResult(json.dumps(result_data))

    app.state.findings_provider = ControlledProvider(neighboring_output)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    payload = followup_payload(current, workspace)
    response = post(client, url, payload)
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "AI_OUTPUT_INVALID" and error["retryable"]
    replay = post(client, url, payload)
    assert replay.status_code == 502
    assert replay.json()["error"]["code"] == error["code"]
    assert replay.json()["error"]["details"]["generation_id"] == error["details"]["generation_id"]
    assert app.state.findings_provider.generate_calls == 1
    after = get_detail(client, root, detail)
    assert after["revisions"] == current["revisions"]
    assert after["audit_events"] == current["audit_events"]
    with Session(engine) as db:
        operation = db.get(
            AIGenerationRequest, (UUID(detail["state_id"]), UUID(error["details"]["generation_id"]))
        )
        assert operation.status == "failed"
        assert operation.normalized_output is None


@pytest.mark.parametrize("refute", [False, True], ids=["refined-claim", "refutation"])
def test_followup_publishes_target_bound_investigation_result(review_api, refute):
    _, app, client, _, _, _, workspace, root, detail = review_api
    same_transaction = "The two distinct internal attempts identify the same transaction."
    different_transactions = "The two internal attempts identify different transactions."
    if refute:
        response = post(
            client,
            detail_url(root, detail) + "/corrections",
            correction(detail, claim=different_transactions, proposed_status="confirmed"),
        )
        assert response.status_code == 201, response.text
        detail = get_detail(client, root, detail)
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)
    claim = different_transactions if refute else same_transaction
    status = "not_confirmed" if refute else "confirmed"

    def target_output(_result, bundle):
        assert {"claim": claim, "proposed_status": status} in bundle["context"][
            "allowed_followup_outcomes"
        ]
        citations = [
            {
                "evidence_record_id": record,
                "pointer": pointer,
                "role": "contradicts" if refute else "supports",
                "explanation": "Both rows identify the same transaction.",
            }
            for record in ("SYN-PO-ATT-002-A", "SYN-PO-ATT-002-B")
            for pointer in (
                "/payload/Transaction ~1 attempt",
                "/payload/Customer ~1 order",
                "/payload/Amount~1currency",
            )
        ]
        return ProviderResult(
            json.dumps(
                {
                    "schema_version": "task5.v1",
                    "no_findings_reason": None,
                    "findings": [
                        {
                            "claim": claim,
                            "kind": "observation",
                            "proposed_status": status,
                            "citations": citations,
                            "rationale": [
                                {
                                    "text": "Distinct attempt IDs share one transaction ID.",
                                    "kind": "evidence_statement",
                                    "citation_indexes": list(range(len(citations))),
                                    "result_source_keys": [],
                                }
                            ],
                            "limitations": [],
                            "next_questions": [],
                        }
                    ],
                }
            )
        )

    app.state.findings_provider = ControlledProvider(target_output)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    result = post(client, url, followup_payload(current, workspace))
    assert result.status_code == 201, result.text
    after = get_detail(client, root, detail)
    parent, successor = after["revisions"][-2:]
    assert parent["is_superseded"] and parent["review_status"] == "needs_further_investigation"
    assert successor["parent_revision_id"] == parent["revision_id"]
    assert successor["proposed_status"] == status
    assert (successor["claim"], successor["proposed_status"]) != (
        parent["claim"],
        parent["proposed_status"],
    )
    assert successor["review_status"] == "awaiting_engineer_review"
    assert "SYN-TXN-002" in successor["rationale"][0]["text"]
    assert (
        "contradicts the different-transaction claim" in successor["rationale"][0]["text"]
    ) == refute
    assert [row["role"] for row in successor["citations"]] == (
        ["contradicts", "context", "context"] * 2 if refute else ["supports"] * 6
    )
    assert after["audit_events"][-1]["event_type"] == "publish_followup"


@pytest.mark.parametrize("invalid", ["missing-basis", "mixed-scope"])
def test_followup_rejects_unsubstantiated_supported_claim(review_api, invalid):
    _, app, client, _, _, _, workspace, root, detail = review_api
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)

    def invalid_basis(result, _bundle):
        output = json.loads(result.output_json)
        item = output["findings"][0]
        if invalid == "missing-basis":
            item["rationale"][0]["citation_indexes"] = [0]
        else:
            item["citations"][-1] = {
                "evidence_record_id": "SYN-STRIPE-DUP-001",
                "pointer": "/payload/Returned lifecycle events",
                "role": "context",
                "explanation": "A different payment lifecycle assertion.",
            }
        return ProviderResult(json.dumps(output))

    app.state.findings_provider = ControlledProvider(invalid_basis)
    response = post(
        client,
        endpoint(workspace, THREAD, CASE, "finding-followups"),
        followup_payload(current, workspace),
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "AI_OUTPUT_INVALID"
    after = get_detail(client, root, detail)
    assert after["revisions"] == current["revisions"]
    assert after["audit_events"] == current["audit_events"]


def test_followup_fails_closed_for_an_untyped_current_claim(review_api):
    engine, app, client, _, _, _, workspace, root, detail = review_api
    original = detail["revisions"][0]
    with Session(engine) as db:
        generation = db.get(
            AIGenerationRequest,
            (
                UUID(detail["state_id"]),
                UUID(original["origin_generation_id"]),
            ),
        )
        output = generation.normalized_output
    output["findings"] = output["findings"][:1]

    def retained_output(_result, bundle):
        assert bundle["context"]["allowed_followup_outcomes"] == []
        return ProviderResult(json.dumps(output))

    response = post(
        client,
        detail_url(root, detail) + "/corrections",
        correction(detail, claim="The shared idempotency key needs an independent interpretation."),
    )
    assert response.status_code == 201
    revised = get_detail(client, root, detail)
    assert further(client, root, revised, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)
    app.state.findings_provider = ControlledProvider(retained_output)
    response = post(
        client,
        endpoint(workspace, THREAD, CASE, "finding-followups"),
        followup_payload(current, workspace),
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "AI_OUTPUT_INVALID"
    after = get_detail(client, root, detail)
    assert after["revisions"] == current["revisions"]
    assert after["audit_events"] == current["audit_events"]


@pytest.mark.parametrize(
    "affected",
    ["both", "rationale", "citations", "multiple"],
)
def test_followup_publishes_only_server_evidence_narrative(review_api, affected):
    engine, app, client, _, _, _, workspace, root, detail = review_api
    legacy = read(client, workspace, THREAD, CASE).json()["findings"]
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)
    assertion = "The customer was charged only once."
    other_assertions = (
        "Two captures succeeded.",
        "A refund was issued.",
        "The customer lost SGD 120.",
    )

    def unsupported_narrative(result, _bundle):
        output = json.loads(result.output_json)
        candidate = output["findings"][0]
        candidate["claim"] = "The two distinct internal attempts identify the same transaction."
        candidate["citations"] = candidate["citations"][:6]
        candidate["rationale"][0]["citation_indexes"] = list(range(6))
        if affected in {"both", "rationale", "multiple"}:
            candidate["rationale"][0]["text"] = assertion
        if affected in {"both", "citations", "multiple"}:
            for citation in candidate["citations"]:
                citation["explanation"] = assertion
        if affected == "multiple":
            candidate["rationale"][0]["text"] += " " + other_assertions[0]
            candidate["limitations"] = [
                {
                    "text": other_assertions[1],
                    "kind": "evidence_statement",
                    "citation_indexes": [0],
                    "result_source_keys": ["internal_payments"],
                }
            ]
            candidate["next_questions"] = [other_assertions[2]]
        return ProviderResult(json.dumps(output))

    app.state.findings_provider = ControlledProvider(unsupported_narrative)
    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    payload = followup_payload(current, workspace)
    response = post(client, url, payload)
    assert response.status_code == 201, response.text
    audit = response.json()["event"]
    updated = get_detail(client, root, detail)
    prior, successor = updated["revisions"]
    assert prior["is_superseded"]
    assert successor["parent_revision_id"] == prior["revision_id"]
    assert successor["review_status"] == "awaiting_engineer_review"
    assert successor["claim"] == "The two distinct internal attempts identify the same transaction."
    assert successor["revision_id"] == audit["new_revision_id"]
    for claim in (assertion, *other_assertions):
        assert claim not in json.dumps(successor)
    (statement,) = successor["rationale"]
    assert statement["kind"] == "evidence_statement"
    assert all(
        value in statement["text"]
        for value in (
            "SYN-PO-ATT-002-A",
            "SYN-PO-ATT-002-B",
            "SYN-TXN-002",
            "SYN-CUST-002",
            "SYN-ORD-002",
            "SGD 120.00",
        )
    )
    assert len(successor["citations"]) == 6
    assert statement["citation_ids"] == [row["citation_id"] for row in successor["citations"]]
    assert all(row["value"] in row["explanation"] for row in successor["citations"])
    assert successor["limitations"] == successor["next_questions"] == successor["result_refs"] == []
    with Session(engine) as db:
        operation = db.get(
            AIGenerationRequest,
            (UUID(detail["state_id"]), UUID(successor["origin_generation_id"])),
        )
        (normalized,) = operation.normalized_output["findings"]
        assert normalized["rationale"][0]["text"] == statement["text"]
        for claim in (assertion, *other_assertions):
            assert claim not in json.dumps(normalized)
    assert post(client, url, payload).json() == response.json()
    assert get_detail(client, root, detail) == updated
    assert app.state.findings_provider.generate_calls == 1
    assert read(client, workspace, THREAD, CASE).json()["findings"] == legacy


def test_server_rendered_followup_rolls_back_with_its_audit_event(review_api, monkeypatch):
    engine, app, client, _, _, _, workspace, root, detail = review_api
    assert further(client, root, detail, follow_up_mode="ai").status_code == 200
    current = get_detail(client, root, detail)
    persist = finding_review.persist_correction

    def fail_after_successor(*args, **kwargs):
        successor = persist(*args, **kwargs)
        assert "SYN-TXN-002" in successor.rationale[0]["text"]
        raise IntegrityError("Injected follow-up persistence failure", {}, RuntimeError())

    url = endpoint(workspace, THREAD, CASE, "finding-followups")
    payload = followup_payload(current, workspace)
    with monkeypatch.context() as patch:
        patch.setattr(finding_review, "persist_correction", fail_after_successor)
        failed = post(client, url, payload)
        assert failed.status_code == 503
        assert failed.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    after = get_detail(client, root, detail)
    assert after["revisions"] == current["revisions"]
    assert after["audit_events"] == current["audit_events"]
    with Session(engine) as db:
        attempt = db.scalars(
            select(AIGenerationRequest).where(
                AIGenerationRequest.state_id == UUID(detail["state_id"]),
                AIGenerationRequest.generation_kind == "followup",
            )
        ).one()
        assert attempt.status == "pending" and attempt.normalized_output is None
    retry = post(client, url, payload)
    assert retry.status_code == 409
    assert retry.json()["error"]["code"] == "OPERATION_IN_PROGRESS"
    assert app.state.findings_provider.generate_calls == 2  # Initial generation and one follow-up.
