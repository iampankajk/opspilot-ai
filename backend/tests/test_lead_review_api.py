# ruff: noqa: F811 -- pytest fixtures are imported and injected by name.
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from test_actor_auth import bootstrap_workspace, login_actor
from test_engineer_review_api import (
    CASE,
    THREAD,
    command,
    correction,
    decision_url,
    detail_url,
    get_detail,
    post,
    review_api,  # noqa: F401 -- fixture injection
)
from test_finding_review_persistence import (
    create_review_lead,
    migration_schema,  # noqa: F401 -- fixture injection
    migration_sql,
    review_command,
    seed_impact,
)
from test_findings import prepare, read

from app.catalog import canonical_digest
from app.finding_review import ImpactDecision, record_review
from app.finding_review_api import (
    BulkApproval,
    BulkApproved,
    BulkBlocked,
    BulkReceipt,
    ReviewEventView,
)
from app.models import (
    FindingApprovalBatch,
    FindingImpactAssessment,
    FindingReviewEvent,
    LogicalFinding,
)
from app.visitor_sessions import AuthSession, get_clock


def lead_url(root, detail):
    return decision_url(root, detail).replace("/engineer-decision", "/lead-decision")


def bulk_url(root):
    return root.removesuffix("/findings") + "/lead/bulk-approve"


def item(detail):
    return {
        "logical_finding_id": detail["finding"]["logical_finding_id"],
        "expected_revision_id": detail["finding"]["current_revision"]["revision_id"],
    }


def validate(client, root, detail, **fields):
    response = post(
        client, decision_url(root, detail), command(detail, action="validate", **fields)
    )
    assert response.status_code == 200, response.text
    return get_detail(client, root, detail)


def validate_existing(review_api, system_classification=None, *, target=None, recommendation=None):
    """Model a finding validated before Task 6D, with or without an existing Task 6C assessment."""
    engine, _, engineer, _, _, _, _, root, detail = review_api
    detail = target or detail
    actor = AuthSession.model_validate(engineer.get("/api/v1/auth/session").json())
    with Session(engine) as db, db.begin():
        logical = db.get(
            LogicalFinding,
            (UUID(detail["state_id"]), UUID(item(detail)["logical_finding_id"])),
        )
        if system_classification is not None:
            seed_impact(db, logical, system_classification)
        record_review(
            db,
            actor,
            logical.investigation_id,
            review_command(db, logical, "validate", impact_recommendation=recommendation),
            get_clock(),
        )
    return get_detail(engineer, root, detail)


def test_lead_queue_classification_approval_and_audit(review_api):
    engine, app, engineer, lead, _, _, workspace, root, detail = review_api
    investigation = root.removesuffix("/findings")
    query = {"state_id": detail["state_id"]}
    assert lead.get(investigation + "/lead-queue", params=query).json()["findings"] == []
    legacy = read(lead, workspace, THREAD, CASE).json()["findings"]
    detail = validate(
        engineer,
        root,
        detail,
        impact_recommendation={"classification": "routine", "reason": "Engineer recommendation."},
    )
    queue = lead.get(investigation + "/lead-queue", params=query).json()
    assert [f["logical_finding_id"] for f in queue["findings"]] == [
        item(detail)["logical_finding_id"]
    ]
    assert queue["counts_by_status"] == {"awaiting_lead_review": 1}
    revision = get_detail(lead, root, detail)["revisions"][-1]
    assert revision["citations"][0]["value"] is not None
    assert revision["impact_assessment"]["threshold_results"]["critical_risks"]
    url = lead_url(root, detail)
    assert post(lead, url, command(detail, action="approve")).json()["error"]["code"] == (
        "IMPACT_CONFIRMATION_REQUIRED"
    )
    payload = command(
        detail, action="confirm_impact", impact_confirmation={"classification": "routine"}
    )
    assert post(lead, url, payload).status_code == 422
    payload["impact_confirmation"]["reason"] = "Lead narrowed the incident scope."
    confirmed = post(lead, url, payload)
    assert confirmed.status_code == 200, confirmed.text
    event = confirmed.json()["event"]
    assert event["prior_review_status"] == event["new_review_status"] == "awaiting_lead_review"
    assert event["impact_snapshot"]["system_classification"] == "needs_assessment"
    assert event["impact_snapshot"]["engineer_reason"] == "Engineer recommendation."
    assert event["lead_decision_classification"] == "routine"
    assert event["lead_decision_reason"] == "Lead narrowed the incident scope."
    assert event["reason"] is None

    approval = command(confirmed.json(), action="approve")
    approved = post(lead, url, approval)
    assert approved.status_code == 200, approved.text
    assert approved.json()["event"]["new_review_status"] == "approved"
    with Session(engine) as db:
        audit_row = db.get(
            FindingReviewEvent,
            (UUID(detail["state_id"]), UUID(approved.json()["event"]["event_id"])),
        )
        assert audit_row.reused_impact_event_id == UUID(event["event_id"])
    assert (
        approved.json()["event"]["actor_id"] == lead.get("/api/v1/auth/session").json()["actor_id"]
    )
    assert post(lead, url, approval).json() == approved.json()
    assert post(lead, url, payload).json() == confirmed.json()
    assert post(lead, url, approval | {"rationale": "Edited."}).status_code == 409
    assert lead.get(investigation + "/lead-queue", params=query).json()["findings"] == []
    audit = engineer.get(
        investigation + "/audit-events",
        params=query | {"logical_finding_id": item(detail)["logical_finding_id"]},
    ).json()["audit_events"]
    assert audit == get_detail(lead, root, detail)["audit_events"]
    assert [e["event_type"] for e in audit] == ["validate", "confirm_impact", "approve"]
    assert read(lead, workspace, THREAD, CASE).json()["findings"] == legacy
    assert app.state.findings_provider.generate_calls == 1
    ddl = migration_sql("downgrade", "0016_bulk_engineer_provenance:0013_lead_approval_batches")
    with pytest.raises(DBAPIError, match="Cannot downgrade with retained Lead confirmation reuse"):
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
    assert get_detail(lead, root, detail)["audit_events"] == audit


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("return_for_correction", "returned_for_correction"),
        ("permanently_reject", "permanently_rejected"),
    ],
)
def test_reasoned_disagreement_and_engineer_correction_boundary(review_api, action, status):
    _, _, engineer, lead, _, _, _, root, detail = review_api
    detail = validate(engineer, root, detail)
    url = lead_url(root, detail)
    payload = command(detail, action=action)
    assert post(lead, url, payload).status_code == 422
    assert post(lead, url, payload | {"rationale": " \t "}).status_code == 422
    decided = post(lead, url, payload | {"rationale": "The cited evidence needs correction."})
    assert decided.status_code == 200, decided.text
    assert decided.json()["event"]["new_review_status"] == status
    assert post(lead, url, command(decided.json(), action="approve")).status_code == 409
    current = get_detail(engineer, root, detail)
    revised = post(
        engineer,
        detail_url(root, detail) + "/corrections",
        correction(current, claim="Updated claim."),
    )
    assert revised.status_code == (201 if action == "return_for_correction" else 409), revised.text
    if revised.status_code == 201:
        current = get_detail(lead, root, detail)
        assert current["revisions"][0]["review_status"] == status
        assert current["revisions"][0]["is_superseded"]
        assert current["revisions"][-1]["review_status"] == "awaiting_engineer_review"
        stale = post(lead, url, command(current, action="approve"))
        assert stale.json()["error"]["code"] == "STALE_FINDING_REVISION"


def test_lead_role_workspace_origin_and_forged_inputs(review_api):
    _, _, engineer, lead, foreign, _, _, root, detail = review_api
    investigation = root.removesuffix("/findings")
    url = lead_url(root, detail)
    bulk = bulk_url(root)
    payload = command(detail, action="approve")
    batch = command(detail, items=[item(detail)])
    query = {"state_id": detail["state_id"]}
    assert foreign.get(investigation + "/lead-queue", params=query).status_code == 401
    assert post(foreign, url, payload).status_code == 401
    assert post(foreign, bulk, batch).status_code == 401
    assert bootstrap_workspace(foreign).status_code == 201
    assert foreign.get(investigation + "/audit-events", params=query).status_code == 404
    assert foreign.get(investigation + "/lead-queue", params=query).status_code == 404
    assert post(foreign, url, payload).status_code == 404
    assert post(foreign, bulk, batch).status_code == 404
    assert engineer.get(investigation + "/lead-queue", params=query).status_code == 403
    assert post(engineer, url, payload).status_code == 403
    assert post(engineer, bulk, batch).status_code == 403
    assert lead.post(url, json=payload).status_code == 403
    assert lead.post(bulk, json=batch).status_code == 403
    for field in ("actor_id", "actor_role", "impact_snapshot", "assessment_id", "bulk_batch_id"):
        assert post(lead, url, payload | {field: str(uuid4())}).status_code == 422
        assert post(lead, bulk, batch | {field: str(uuid4())}).status_code == 422
    forged = {"classification": "routine", "system_classification": "routine"}
    assert post(lead, url, payload | {"impact_confirmation": forged}).status_code == 422
    assert get_detail(lead, root, detail)["audit_events"] == []


def test_missing_assessment_requires_evidence_backed_classification(review_api):
    _, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api)
    url = lead_url(root, detail)
    fields = {"impact_confirmation": {"classification": "needs_assessment"}}
    result = post(lead, url, command(detail, action="approve", **fields))
    assert result.json()["error"]["code"] == "IMPACT_ASSESSMENT_REQUIRED"
    result = post(lead, url, command(detail, action="confirm_impact", **fields))
    assert result.status_code == 200, result.text
    assert result.json()["event"]["impact_snapshot"]["system_classification"] == "needs_assessment"
    assert post(lead, url, command(result.json(), action="approve")).status_code == 409


def test_inherited_high_impact_requires_distinct_approval_rationale(review_api):
    _, _, engineer, lead, _, _, _, root, detail = review_api
    detail = validate_existing(review_api, "high_impact")
    result = post(
        engineer,
        detail_url(root, detail) + "/corrections",
        correction(detail, claim="Corrected scope."),
    )
    assert result.status_code == 201, result.text
    detail = validate(engineer, root, get_detail(engineer, root, detail))
    assert detail["revisions"][-1]["impact_assessment"]["high_impact_origin"]
    confirmation = {"classification": "routine", "reason": "Classify corrected scope as routine."}
    url = lead_url(root, detail)
    payload = command(detail, action="approve", impact_confirmation=confirmation)
    assert post(lead, url, payload).status_code == 422
    assert post(lead, url, payload | {"rationale": "   "}).status_code == 422
    batch = post(
        lead, bulk_url(root), command(detail, items=[item(detail)], shared_rationale="Reviewed.")
    )
    assert batch.json()["results"][0]["code"] == "INDIVIDUAL_REVIEW_REQUIRED"
    approved = post(lead, url, payload | {"rationale": "Approved after reviewing original risk."})
    assert approved.status_code == 200, approved.text
    assert approved.json()["event"]["lead_decision_reason"] == confirmation["reason"]
    assert approved.json()["event"]["reason"] == "Approved after reviewing original risk."


def test_bulk_mixed_results_replay_and_idempotency_scope(review_api):
    engine, _, engineer, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    overview = engineer.get(root, params={"state_id": detail["state_id"]}).json()
    other = next(
        f
        for f in overview["findings"]
        if f != detail["finding"] and f["logical_finding_id"] != item(detail)["logical_finding_id"]
    )
    stale = {
        "logical_finding_id": other["logical_finding_id"],
        "expected_revision_id": str(uuid4()),
    }
    unknown = {"logical_finding_id": str(uuid4()), "expected_revision_id": str(uuid4())}
    url = bulk_url(root)
    payload = command(
        detail,
        items=[stale, item(detail) | {"rationale": "Item rationale."}, unknown],
        shared_rationale="Shared rationale.",
    )
    duplicate = [item(detail), item(detail)]
    assert post(lead, url, payload | {"items": duplicate}).status_code == 422
    assert post(lead, url, payload | {"expected_draft_version": 0}).status_code == 409
    response = post(lead, url, payload)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["draft_version"] == detail["draft_version"] + 1
    first, second, third = receipt["results"]
    assert (first["outcome"], first["code"]) == ("blocked", "STALE_FINDING_REVISION")
    assert (third["outcome"], third["code"]) == ("blocked", "NOT_FOUND")
    assert second["outcome"] == "approved"
    assert second["event"]["bulk_batch_id"] == receipt["batch_id"]
    assert second["event"]["reason"] == "Item rationale."
    assert second["event"]["lead_decision_classification"] == "routine"
    assert post(lead, url, payload).json() == receipt
    assert post(lead, url, payload | {"shared_rationale": "Edited."}).status_code == 409
    same_key = command(receipt, action="approve", idempotency_key=payload["idempotency_key"])
    assert post(lead, lead_url(root, detail), same_key).json()["error"]["code"] == (
        "IDEMPOTENCY_KEY_REUSED"
    )
    all_blocked = command(receipt, items=[unknown])
    blocked = post(lead, url, all_blocked).json()
    assert blocked["draft_version"] == receipt["draft_version"]
    assert post(lead, url, all_blocked).json() == blocked
    assert post(lead, url, all_blocked | {"items": [item(detail)]}).status_code == 409
    with Session(engine) as db:
        event = db.get(
            FindingReviewEvent, (UUID(detail["state_id"]), UUID(second["event"]["event_id"]))
        )
        assert event.bulk_batch_id == UUID(receipt["batch_id"])
        assert event.lead_decision_session_id is not None
        with pytest.raises(IntegrityError, match="are retained"), db.begin_nested():
            db.execute(
                update(FindingReviewEvent)
                .where(FindingReviewEvent.event_id == event.event_id)
                .values(reason="Tampered.")
            )
        with pytest.raises(IntegrityError, match="are retained"), db.begin_nested():
            db.execute(
                update(FindingApprovalBatch)
                .where(FindingApprovalBatch.batch_id == event.bulk_batch_id)
                .values(receipt={})
            )


def test_batch_independent_approvals_use_shared_rationale_and_version_each_event(review_api):
    _, _, engineer, lead, _, _, _, root, _ = review_api
    first = validate_existing(review_api, "routine")
    query = {"state_id": first["state_id"]}
    rows = engineer.get(root, params=query).json()["findings"]
    second = next(
        row
        for row in rows
        if row["logical_finding_id"] != item(first)["logical_finding_id"]
        and row["current_revision"]["citation_count"] > 0
    )
    target = engineer.get(root + "/" + second["logical_finding_id"], params=query).json()
    second = validate_existing(review_api, "routine", target=target)
    payload = command(second, items=[item(first), item(second)], shared_rationale="Reviewed both.")
    response = post(lead, bulk_url(root), payload)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["draft_version"] == second["draft_version"] + 2
    assert [result["outcome"] for result in receipt["results"]] == ["approved", "approved"]
    events = [result["event"] for result in receipt["results"]]
    assert [event["reason"] for event in events] == ["Reviewed both."] * 2
    assert [event["bulk_batch_id"] for event in events] == [receipt["batch_id"]] * 2
    assert [event["draft_version"] for event in events] == [
        second["draft_version"] + 1,
        receipt["draft_version"],
    ]


@pytest.mark.parametrize("scenario", ["same-batch", "two-batches", "individual-vs-batch"])
def test_concurrent_lead_commands_cannot_double_approve(review_api, scenario):
    _, app, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    url = bulk_url(root)
    batch = command(detail, items=[item(detail)], shared_rationale="Bulk confirmation.")
    first = (url, batch)
    if scenario == "same-batch":
        second = first
    elif scenario == "two-batches":
        second = (url, batch | {"idempotency_key": str(uuid4())})
    else:
        second = (
            lead_url(root, detail),
            command(detail, action="approve", impact_confirmation={"classification": "routine"}),
        )
    barrier = Barrier(2)

    def send(target):
        with TestClient(app, base_url="https://localhost:3000", cookies=lead.cookies) as client:
            barrier.wait(timeout=5)
            return post(client, *target)

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(send, [first, second]))
    if scenario == "same-batch":
        assert [r.status_code for r in responses] == [200, 200]
        assert responses[0].json() == responses[1].json()
    else:
        assert sorted(r.status_code for r in responses) == [200, 409]
    audit = get_detail(lead, root, detail)["audit_events"]
    assert [event["event_type"] for event in audit] == ["validate", "approve"]


def test_failed_batch_receipt_rolls_back_approval_and_key(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    payload = command(detail, items=[item(detail)])
    with engine.begin() as connection:
        connection.execute(
            text("""
            CREATE TRIGGER fail_test_receipt BEFORE INSERT ON finding_approval_batches
            FOR EACH ROW EXECUTE FUNCTION review_reject_mutation()
        """)
        )
    assert post(lead, bulk_url(root), payload).status_code == 503
    assert get_detail(lead, root, detail) == detail
    with Session(engine) as db:
        assert db.scalar(select(FindingApprovalBatch)) is None
    with engine.begin() as connection:
        connection.execute(text("DROP TRIGGER fail_test_receipt ON finding_approval_batches"))
    retried = post(lead, bulk_url(root), payload)
    assert retried.status_code == 200, retried.text
    assert retried.json()["results"][0]["outcome"] == "approved"


def test_stale_lead_confirmation_with_same_assessment_id(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    url = lead_url(root, detail)
    confirmation = {"classification": "routine"}
    payload = command(detail, action="confirm_impact", impact_confirmation=confirmation)
    confirmed = post(lead, url, payload)
    assert confirmed.status_code == 200, confirmed.text
    original = confirmed.json()["event"]["impact_snapshot"]
    with engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE finding_impact_assessments
                SET ruleset_version = 'changed', threshold_results = '{"evidence": ["new basis"]}'
                WHERE assessment_id = :assessment
            """),
            {"assessment": UUID(original["assessment_id"])},
        )
    approval = command(confirmed.json(), action="approve")
    rejected = post(lead, url, approval)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "IMPACT_CONFIRMATION_REQUIRED"
    assert get_detail(lead, root, detail)["draft_version"] == confirmed.json()["draft_version"]
    assert post(lead, url, payload).json() == confirmed.json()
    result = post(lead, url, approval | {"impact_confirmation": confirmation})
    assert result.status_code == 200, result.text
    snapshot = result.json()["event"]["impact_snapshot"]
    assert (snapshot["assessment_id"], snapshot["ruleset_version"]) == (
        original["assessment_id"],
        "changed",
    )
    assert post(lead, url, approval | {"impact_confirmation": confirmation}).json() == result.json()


def direct_lead_event(connection, detail, actor, action, **fields):
    return (
        connection.execute(
            FindingReviewEvent.__table__.insert()
            .values(
                {
                    "state_id": UUID(detail["state_id"]),
                    "logical_finding_id": UUID(item(detail)["logical_finding_id"]),
                    "revision_id": UUID(item(detail)["expected_revision_id"]),
                    "visitor_context_id": actor.visitor_context_id,
                    "actor_id": actor.actor_id,
                    "actor_role": "lead",
                    "event_type": action,
                    "reason": "Reviewed retained evidence.",
                    "draft_version": detail["draft_version"] + 1,
                    "created_at": get_clock()(),
                }
                | fields
            )
            .returning(FindingReviewEvent.__table__)
        )
        .mappings()
        .one()
    )


def set_direct_confirmation(connection, detail):
    connection.execute(
        text("""
            UPDATE finding_impact_assessments SET lead_confirmed_classification = 'routine'
            WHERE state_id = :state AND revision_id = :revision
        """),
        {"state": detail["state_id"], "revision": item(detail)["expected_revision_id"]},
    )


def test_direct_bulk_event_cannot_commit_without_a_receipt(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with pytest.raises(IntegrityError, match="bulk approval receipt"), engine.begin() as connection:
        set_direct_confirmation(connection, detail)
        direct_lead_event(
            connection,
            detail,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
            bulk_batch_id=uuid4(),
            idempotency_key="orphan",
            request_digest="a" * 64,
        )
    assert get_detail(lead, root, detail) == detail


def test_direct_return_requires_a_lead_session(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with (
        pytest.raises(IntegrityError, match="active matching.*session"),
        engine.begin() as connection,
    ):
        direct_lead_event(connection, detail, actor, "return_for_correction")
    assert get_detail(lead, root, detail) == detail


def test_direct_backdated_approval_cannot_use_expired_session(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    backdated = get_clock()()
    with (
        pytest.raises(IntegrityError, match="active matching.*session"),
        engine.begin() as connection,
    ):
        set_direct_confirmation(connection, detail)
        connection.execute(
            text("""
                UPDATE actor_sessions
                SET created_at = :started, expires_at = :expired
                WHERE session_id = :session
            """),
            {
                "session": actor.session_id,
                "started": backdated - timedelta(days=1),
                "expired": backdated + timedelta(microseconds=1),
            },
        )
        direct_lead_event(
            connection,
            detail,
            actor,
            "approve",
            created_at=backdated,
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
        )
    assert get_detail(lead, root, detail) == detail


@pytest.mark.parametrize(
    "action", ["confirm_impact", "approve", "return_for_correction", "permanently_reject"]
)
@pytest.mark.parametrize("session", ["valid", "missing", "expired", "wrong_role", "foreign_lead"])
def test_direct_lead_session_matrix(review_api, action, session):
    engine, _, engineer, lead, foreign, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    actor_session_id = actor.session_id
    if session == "missing":
        actor_session_id = None
    elif session == "wrong_role":
        actor_session_id = UUID(engineer.get("/api/v1/auth/session").json()["session_id"])
    elif session == "foreign_lead":
        workspace = bootstrap_workspace(foreign).json()
        credential = next(a for a in workspace["actor_credentials"] if a["role"] == "lead")
        login = login_actor(
            foreign,
            workspace["visitor_context_id"],
            credential["actor_ref"],
            credential["access_code"],
        )
        assert login.status_code == 200, login.text
        actor_session_id = UUID(login.json()["session_id"])

    def write(connection):
        classification = None
        if action in {"approve", "confirm_impact"}:
            set_direct_confirmation(connection, detail)
            classification = "routine"
        if session == "expired":
            connection.execute(
                text("""
                    UPDATE actor_sessions
                    SET created_at = clock_timestamp() - interval '1 day',
                        expires_at = clock_timestamp() - interval '1 second'
                    WHERE session_id = :session
                """),
                {"session": actor.session_id},
            )
        return direct_lead_event(
            connection,
            detail,
            actor,
            action,
            lead_decision_session_id=actor_session_id,
            lead_decision_classification=classification,
        )

    if session == "valid":
        with engine.begin() as connection:
            event = write(connection)
        assert event["lead_decision_session_id"] == actor.session_id
        assert get_detail(lead, root, detail)["audit_events"][-1]["event_type"] == action
    else:
        with (
            pytest.raises(IntegrityError, match="active matching.*session"),
            engine.begin() as connection,
        ):
            write(connection)
        assert get_detail(lead, root, detail) == detail


def make_direct_bulk_receipt(detail, event):
    approved = BulkApproved(
        **item(detail),
        event=ReviewEventView.model_validate(
            {name: event[name] for name in ReviewEventView.model_fields}
        ),
    )
    blocked = BulkBlocked(
        logical_finding_id=uuid4(),
        expected_revision_id=uuid4(),
        code="NOT_FOUND",
        message="Finding not found.",
    )
    return BulkReceipt(
        investigation_id=detail["investigation_id"],
        state_id=detail["state_id"],
        draft_version=event["draft_version"],
        batch_id=event["bulk_batch_id"],
        results=[approved, blocked],
    ).model_dump(mode="json")


def direct_all_blocked_row(detail, actor, payload, *, reported_version):
    batch = BulkApproval.model_validate(payload)
    batch_id = uuid4()
    receipt = BulkReceipt(
        investigation_id=detail["investigation_id"],
        state_id=batch.state_id,
        draft_version=reported_version,
        batch_id=batch_id,
        results=[
            BulkBlocked(
                **target.model_dump(exclude={"rationale"}),
                code="NOT_FOUND",
                message="Finding not found.",
            )
            for target in batch.items
        ],
    )
    return {
        "batch_id": batch_id,
        "investigation_id": receipt.investigation_id,
        "actor_id": actor.actor_id,
        "idempotency_key": batch.idempotency_key,
        "request_digest": canonical_digest(batch.model_dump(mode="json")),
        "receipt": receipt.model_dump(mode="json"),
    }


def unknown_target():
    return {"logical_finding_id": str(uuid4()), "expected_revision_id": str(uuid4())}


def test_direct_all_blocked_receipt_cannot_forge_current_draft_version(review_api):
    engine, _, _, lead, _, _, _, root, detail = review_api
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    assert detail["draft_version"] == 4
    payload = command(detail, items=[unknown_target()])
    forged = direct_all_blocked_row(detail, actor, payload, reported_version=5)
    try:
        with engine.begin() as connection:
            connection.execute(FindingApprovalBatch.__table__.insert().values(**forged))
    except IntegrityError as error:
        assert error.orig.sqlstate == "23514"
        assert "all-blocked bulk approval receipt" in str(error)
    else:
        replay = post(lead, bulk_url(root), payload)
        queue = lead.get(
            root.removesuffix("/findings") + "/lead-queue", params={"state_id": detail["state_id"]}
        )
        pytest.fail(
            f"Forged receipt committed: replay HTTP {replay.status_code}, "
            f"receipt version {replay.json()['draft_version']}, "
            f"queue version {queue.json()['draft_version']}"
        )
    with Session(engine) as db:
        assert db.get(FindingApprovalBatch, forged["batch_id"]) is None
    assert get_detail(lead, root, detail) == detail
    retry = post(lead, bulk_url(root), payload)
    assert retry.status_code == 200, retry.text
    assert retry.json()["draft_version"] == 4
    assert retry.json()["batch_id"] != str(forged["batch_id"])


def test_all_blocked_receipt_replays_its_creation_version_after_draft_changes(review_api):
    engine, _, engineer, lead, _, _, _, root, detail = review_api
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    payload = command(detail, items=[unknown_target()])
    row = direct_all_blocked_row(detail, actor, payload, reported_version=detail["draft_version"])
    with engine.begin() as connection:
        connection.execute(FindingApprovalBatch.__table__.insert().values(**row))
    assert validate(engineer, root, detail)["draft_version"] == detail["draft_version"] + 1
    replay = post(lead, bulk_url(root), payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == row["receipt"]
    with Session(engine) as db:
        assert db.get(FindingApprovalBatch, row["batch_id"]).receipt == row["receipt"]


@pytest.mark.parametrize("mismatch", ["state", "actor", "key", "batch"])
def test_direct_all_blocked_receipt_rejects_mismatched_identity(review_api, mismatch):
    engine, _, engineer, lead, _, _, _, _, detail = review_api
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    row = direct_all_blocked_row(
        detail,
        actor,
        command(detail, items=[unknown_target()]),
        reported_version=detail["draft_version"],
    )
    if mismatch == "state":
        row["receipt"]["state_id"] = str(uuid4())
    elif mismatch == "actor":
        row["actor_id"] = UUID(engineer.get("/api/v1/auth/session").json()["actor_id"])
    elif mismatch == "key":
        row["idempotency_key"] = " "
    else:
        row["receipt"]["batch_id"] = str(uuid4())
    with pytest.raises(IntegrityError) as caught, engine.begin() as connection:
        connection.execute(FindingApprovalBatch.__table__.insert().values(**row))
    assert caught.value.orig.sqlstate == "23514"
    with Session(engine) as db:
        assert db.get(FindingApprovalBatch, row["batch_id"]) is None


def test_old_transaction_cannot_insert_all_blocked_receipt_after_draft_advances(review_api):
    engine, _, engineer, lead, _, _, _, root, detail = review_api
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    row = direct_all_blocked_row(
        detail,
        actor,
        command(detail, items=[unknown_target()]),
        reported_version=detail["draft_version"],
    )
    with (
        pytest.raises(DBAPIError) as caught,
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale,
        stale.begin(),
    ):
        assert (
            stale.scalar(
                text("SELECT draft_version FROM working_drafts WHERE investigation_id = :id"),
                {"id": detail["investigation_id"]},
            )
            == detail["draft_version"]
        )
        assert validate(engineer, root, detail)["draft_version"] == detail["draft_version"] + 1
        stale.execute(FindingApprovalBatch.__table__.insert().values(**row))
    assert caught.value.orig.sqlstate == "40001"
    with Session(engine) as db:
        assert db.get(FindingApprovalBatch, row["batch_id"]) is None


@pytest.mark.parametrize("bulk", [False, True], ids=["individual", "bulk"])
def test_direct_approval_cannot_commit_unresolved_impact(review_api, bulk):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "needs_assessment")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    fields = {
        "lead_decision_session_id": actor.session_id,
        "lead_decision_classification": "needs_assessment",
        "bulk_batch_id": uuid4() if bulk else None,
        "idempotency_key": str(uuid4()),
        "request_digest": "a" * 64,
    }
    try:
        with engine.begin() as connection:
            connection.execute(
                update(FindingImpactAssessment)
                .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
                .values(lead_confirmed_classification="needs_assessment")
            )
            event = direct_lead_event(connection, detail, actor, "approve", **fields)
            if bulk:
                connection.execute(
                    FindingApprovalBatch.__table__.insert().values(
                        batch_id=fields["bulk_batch_id"],
                        investigation_id=UUID(detail["investigation_id"]),
                        actor_id=actor.actor_id,
                        idempotency_key=fields["idempotency_key"],
                        request_digest="b" * 64,
                        receipt=make_direct_bulk_receipt(detail, event),
                    )
                )
    except IntegrityError as error:
        assert error.orig.sqlstate == "23514"
        assert "Approval requires resolved Lead impact" in str(error)
    else:
        current = get_detail(lead, root, detail)
        status = current["revisions"][-1]["review_status"]
        pytest.fail(
            f"Unresolved approval committed with status {status} "
            f"and draft version {current['draft_version']}"
        )
    assert get_detail(lead, root, detail) == detail
    with Session(engine) as db:
        assert db.scalar(select(FindingApprovalBatch)) is None


@pytest.mark.parametrize(
    "system, confirmed",
    [("routine", "routine"), ("high_impact", "high_impact"), ("high_impact", "routine")],
)
def test_direct_resolved_individual_approval_preserves_required_reasons(
    review_api, system, confirmed
):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, system)
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    override_reason = (
        "Lead narrowed scope after reviewing the evidence." if confirmed != system else None
    )
    rationale = (
        "Lead reviewed the original high-impact evidence." if system == "high_impact" else None
    )

    def approve(connection, reason):
        connection.execute(
            update(FindingImpactAssessment)
            .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
            .values(lead_confirmed_classification=confirmed, lead_override_reason=override_reason)
        )
        return direct_lead_event(
            connection,
            detail,
            actor,
            "approve",
            reason=reason,
            lead_decision_session_id=actor.session_id,
            lead_decision_classification=confirmed,
            lead_decision_reason=override_reason,
        )

    if rationale:
        with pytest.raises(IntegrityError, match="requires a reason"), engine.begin() as connection:
            approve(connection, None)
        assert get_detail(lead, root, detail) == detail
    with engine.begin() as connection:
        event = approve(connection, rationale)
    assert event["new_review_status"] == "approved"
    assert event["reason"] == rationale
    assert event["lead_decision_reason"] == override_reason


@pytest.mark.parametrize(
    "ineligible",
    [
        "high_impact_origin",
        "system_unresolved",
        "engineer",
        "lead",
        "conflicting_evidence",
        "malformed",
    ],
)
def test_direct_bulk_cannot_forge_eligibility(review_api, ineligible):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    updates = {
        "high_impact_origin": {"high_impact_origin": True},
        "system_unresolved": {"system_classification": "needs_assessment"},
        "engineer": {
            "engineer_recommended_classification": "high_impact",
            "engineer_reason": "Needs individual review.",
        },
        "lead": {
            "lead_confirmed_classification": "high_impact",
            "lead_override_reason": "Lead identified wider impact.",
        },
        "conflicting_evidence": {
            "threshold_results": {"unresolved_rules": ["conflicting observations"]}
        },
        "malformed": {"threshold_results": []},
    }
    with (
        pytest.raises(IntegrityError, match="requires individual review"),
        engine.begin() as connection,
    ):
        connection.execute(
            update(FindingImpactAssessment)
            .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
            .values(**updates[ineligible])
        )
        direct_lead_event(
            connection,
            detail,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
            bulk_batch_id=uuid4(),
            idempotency_key=str(uuid4()),
            request_digest="a" * 64,
            impact_snapshot={
                "system_classification": "routine",
                "lead_confirmed_classification": "routine",
            },
        )
    assert get_detail(lead, root, detail) == detail


def test_bulk_cannot_bypass_audited_nonroutine_confirmation_with_a_projection_edit(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    response = post(
        lead,
        lead_url(root, detail),
        command(
            detail,
            action="confirm_impact",
            impact_confirmation={
                "classification": "high_impact",
                "reason": "Lead identified wider impact.",
            },
        ),
    )
    assert response.status_code == 200, response.text
    with engine.begin() as connection:
        connection.execute(
            update(FindingImpactAssessment)
            .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
            .values(lead_confirmed_classification="routine", lead_override_reason=None)
        )
    current = get_detail(lead, root, detail)
    receipt = post(lead, bulk_url(root), command(current, items=[item(detail)]))
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["results"][0]["code"] == "INDIVIDUAL_REVIEW_REQUIRED"
    with (
        pytest.raises(IntegrityError, match="requires individual review"),
        engine.begin() as connection,
    ):
        direct_lead_event(
            connection,
            current,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
            bulk_batch_id=uuid4(),
            idempotency_key=str(uuid4()),
            request_digest="a" * 64,
        )
    assert get_detail(lead, root, detail) == current


def stage_direct_bulk_event(connection, detail, lead_actor):
    event_fields = {
        "lead_decision_session_id": lead_actor.session_id,
        "lead_decision_classification": "routine",
        "bulk_batch_id": uuid4(),
        "idempotency_key": str(uuid4()),
        "event_id": uuid4(),
        "request_digest": "a" * 64,
        "created_at": get_clock()(),
    }
    # Capture the database projection, then undo it to test either insertion order.
    with connection.begin_nested() as staging:
        event = direct_lead_event(connection, detail, lead_actor, "approve", **event_fields)
        staging.rollback()
    receipt_fields = {
        "batch_id": event["bulk_batch_id"],
        "investigation_id": UUID(detail["investigation_id"]),
        "actor_id": lead_actor.actor_id,
        "idempotency_key": event["idempotency_key"],
        "request_digest": "b" * 64,
        "receipt": make_direct_bulk_receipt(detail, event),
    }
    return event_fields, receipt_fields


def insert_bulk_with_receipt(connection, detail, actor):
    fields, receipt = stage_direct_bulk_event(connection, detail, actor)
    event = direct_lead_event(connection, detail, actor, "approve", **fields)
    connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt))
    return event


@pytest.mark.parametrize("write_path", ["http", "sql"])
@pytest.mark.parametrize("projection", ["cleared", "routine", "unchanged"])
def test_bulk_cannot_ignore_audited_engineer_recommendation(review_api, write_path, projection):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(
        review_api,
        "routine",
        recommendation=ImpactDecision(classification="high_impact", reason="Check wider risk."),
    )
    validation = detail["audit_events"][-1]
    assert validation["event_type"] == "validate"
    assert validation["impact_snapshot"]["engineer_recommended_classification"] == "high_impact"
    payload = command(detail, items=[item(detail)])
    blocked = post(lead, bulk_url(root), payload)
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["results"][0]["code"] == "INDIVIDUAL_REVIEW_REQUIRED"
    if projection != "unchanged":
        label, reason = (None, None) if projection == "cleared" else ("routine", "Reduced scope.")
        with engine.begin() as connection:
            connection.execute(
                update(FindingImpactAssessment)
                .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
                .values(engineer_recommended_classification=label, engineer_reason=reason)
            )
    current = get_detail(lead, root, detail)
    assert current["audit_events"][-1] == validation
    if write_path == "http":
        result = post(lead, bulk_url(root), command(current, items=[item(detail)]))
        assert result.status_code == 200, result.text
        outcome = result.json()["results"][0]
        assert outcome["outcome"] == "blocked", (
            f"HTTP 200 incorrectly returned {outcome['outcome']} "
            f"at draft version {result.json()['draft_version']}"
        )
        assert outcome["code"] == "INDIVIDUAL_REVIEW_REQUIRED"
    else:
        actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
        try:
            with engine.begin() as connection:
                event = insert_bulk_with_receipt(connection, current, actor)
        except IntegrityError as error:
            assert error.orig.sqlstate == "23514"
            assert "audited Engineer recommendation" in str(error)
        else:
            pytest.fail(
                f"Direct bulk approval and receipt committed at draft {event['draft_version']}"
            )
        with Session(engine) as db:
            assert db.scalars(select(FindingApprovalBatch.batch_id)).all() == [
                UUID(blocked.json()["batch_id"])
            ]
    assert get_detail(lead, root, detail) == current


def test_blocked_engineer_recommendation_rejects_direct_bulk_even_with_receipt_first(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(
        review_api,
        "routine",
        recommendation=ImpactDecision(classification="high_impact", reason="Check wider risk."),
    )
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with engine.begin() as connection:
        connection.execute(
            update(FindingImpactAssessment)
            .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
            .values(engineer_recommended_classification=None, engineer_reason=None)
        )
    current = get_detail(lead, root, detail)
    prior = "0015_lead_approval_eligibility"
    head = "0016_bulk_engineer_provenance"
    with (
        pytest.raises(IntegrityError, match="audited Engineer recommendation") as caught,
        engine.begin() as connection,
    ):
        connection.exec_driver_sql(migration_sql("downgrade", f"{head}:{prior}"))
        fields, receipt = stage_direct_bulk_event(connection, current, actor)
        connection.exec_driver_sql(migration_sql("upgrade", f"{prior}:{head}"))
        connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt))
        direct_lead_event(connection, current, actor, "approve", **fields)
    assert caught.value.orig.sqlstate == "23514"
    assert get_detail(lead, root, detail) == current
    with Session(engine) as db:
        assert db.scalar(select(FindingApprovalBatch)) is None


@pytest.mark.parametrize("provenance", ["missing_snapshot", "changed_reason"])
def test_bulk_rejects_missing_or_conflicting_engineer_audit_provenance(review_api, provenance):
    engine, _, _, lead, _, _, _, root, _ = review_api
    if provenance == "missing_snapshot":
        detail = validate_existing(review_api)
        assert detail["audit_events"][-1]["impact_snapshot"] is None
        with Session(engine) as db, db.begin():
            logical = db.get(
                LogicalFinding, (UUID(detail["state_id"]), UUID(item(detail)["logical_finding_id"]))
            )
            seed_impact(db, logical, "routine")
    else:
        detail = validate_existing(
            review_api,
            "routine",
            recommendation=ImpactDecision(classification="routine", reason="Original reason."),
        )
        with engine.begin() as connection:
            connection.execute(
                update(FindingImpactAssessment)
                .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
                .values(engineer_reason="Different undocumented reason.")
            )
    current = get_detail(lead, root, detail)
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    result = post(lead, bulk_url(root), command(current, items=[item(current)]))
    assert result.status_code == 200, result.text
    assert result.json()["results"][0]["code"] == "INDIVIDUAL_REVIEW_REQUIRED"
    with (
        pytest.raises(IntegrityError, match="audited Engineer recommendation"),
        engine.begin() as connection,
    ):
        insert_bulk_with_receipt(connection, current, actor)
    assert get_detail(lead, root, detail) == current
    # A Lead can review the evidence and approve individually when the bulk provenance is missing.
    approved = post(
        lead,
        lead_url(root, current),
        command(current, action="approve", impact_confirmation={"classification": "routine"}),
    )
    assert approved.status_code == 200, approved.text


def test_bulk_uses_successor_validation_recommendation_after_correction(review_api):
    engine, _, engineer, lead, _, _, _, root, _ = review_api
    original = validate_existing(
        review_api,
        "routine",
        recommendation=ImpactDecision(
            classification="high_impact", reason="Review original claim."
        ),
    )
    result = post(
        engineer,
        detail_url(root, original) + "/corrections",
        correction(
            original,
            claim="Corrected scope supported by retained evidence.",
            impact_recommendation={
                "classification": "high_impact",
                "reason": "Review before validating.",
            },
        ),
    )
    assert result.status_code == 201, result.text
    successor = get_detail(lead, root, original)
    # Seed routine system impact independently of the successor's recommendation.
    with engine.begin() as connection:
        connection.execute(
            update(FindingImpactAssessment)
            .where(
                FindingImpactAssessment.state_id == UUID(successor["state_id"]),
                FindingImpactAssessment.revision_id
                == UUID(item(successor)["expected_revision_id"]),
            )
            .values(system_classification="routine", trigger_hits=[], threshold_results={})
        )
    current = validate_existing(
        review_api,
        target=successor,
        recommendation=ImpactDecision(
            classification="routine", reason="Corrected scope is routine."
        ),
    )
    validation = [event for event in current["audit_events"] if event["event_type"] == "validate"]
    assert [
        event["impact_snapshot"]["engineer_recommended_classification"] for event in validation
    ] == ["high_impact", "routine"]
    assert [event["revision_id"] for event in validation] == [
        item(original)["expected_revision_id"],
        item(current)["expected_revision_id"],
    ]
    approval = post(lead, bulk_url(root), command(current, items=[item(current)]))
    assert approval.status_code == 200, approval.text
    assert approval.json()["results"][0]["outcome"] == "approved"


def test_direct_bulk_accepts_agreeing_routine_engineer_recommendation(review_api):
    engine, _, _, lead, _, _, _, _, _ = review_api
    detail = validate_existing(
        review_api,
        "routine",
        recommendation=ImpactDecision(
            classification="routine", reason="Evidence supports routine."
        ),
    )
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with engine.begin() as connection:
        event = insert_bulk_with_receipt(connection, detail, actor)
    assert event["new_review_status"] == "approved"
    assert event["impact_snapshot"]["engineer_recommended_classification"] == "routine"


@pytest.mark.parametrize("receipt_first", [True, False])
def test_direct_bulk_event_and_receipt_can_commit_in_either_order(review_api, receipt_first):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with engine.begin() as connection:
        event_fields, receipt_fields = stage_direct_bulk_event(connection, detail, actor)
        if receipt_first:
            connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt_fields))
        event = direct_lead_event(connection, detail, actor, "approve", **event_fields)
        assert event["impact_snapshot"]["lead_confirmed_classification"] == "routine"
        if not receipt_first:
            connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt_fields))
    current = get_detail(lead, root, detail)
    assert current["audit_events"][-1]["event_type"] == "approve"
    with Session(engine) as db:
        assert (
            db.get(FindingApprovalBatch, event_fields["bulk_batch_id"]).receipt
            == receipt_fields["receipt"]
        )


@pytest.mark.parametrize(
    "mismatch", ["actor", "investigation", "key", "batch_id", "forged_event", "version"]
)
def test_direct_bulk_mismatched_receipt_rejects_commit(review_api, mismatch):
    engine, _, _, lead, foreign, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    if mismatch == "investigation":
        assert bootstrap_workspace(foreign).status_code == 201
        foreign_investigation_id = UUID(prepare(foreign, THREAD, CASE)["investigation_id"])
    if mismatch == "actor":
        with Session(engine) as db, db.begin():
            other_lead = create_review_lead(db, actor, get_clock())
    with (
        pytest.raises(IntegrityError, match="[Bb]ulk approval receipt"),
        engine.begin() as connection,
    ):
        event_fields, receipt_fields = stage_direct_bulk_event(connection, detail, actor)
        set_direct_confirmation(connection, detail)
        direct_lead_event(connection, detail, actor, "approve", **event_fields)
        if mismatch == "actor":
            receipt_fields["actor_id"] = other_lead.actor_id
        elif mismatch == "investigation":
            receipt_fields["investigation_id"] = foreign_investigation_id
        elif mismatch == "key":
            receipt_fields["idempotency_key"] = "different"
        elif mismatch == "batch_id":
            receipt_fields["batch_id"] = uuid4()
        elif mismatch == "version":
            receipt_fields["receipt"]["draft_version"] += 1
        else:
            receipt_fields["receipt"]["results"][0]["event"]["reason"] = "Forged audit detail."
        connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt_fields))
        # Both INSERTs succeeded. The constraint must fail when the transaction commits.
    assert get_detail(lead, root, detail) == detail
    with Session(engine) as db:
        assert db.scalar(select(FindingApprovalBatch)) is None


def test_direct_bulk_receipt_cannot_claim_an_approval_without_event(review_api):
    engine, _, _, lead, _, _, _, _, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    with pytest.raises(IntegrityError, match="unrecorded outcomes"), engine.begin() as connection:
        _, receipt = stage_direct_bulk_event(connection, detail, actor)
        connection.execute(FindingApprovalBatch.__table__.insert().values(**receipt))


def test_eligibility_migration_round_trip_preserves_legacy_events_and_receipts(review_api):
    engine, _, _, lead, _, _, _, _, _ = review_api
    detail = validate_existing(review_api, "needs_assessment")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    downgrade = migration_sql(
        "downgrade", "0016_bulk_engineer_provenance:0014_lead_review_integrity"
    )
    upgrade = migration_sql("upgrade", "0014_lead_review_integrity:0016_bulk_engineer_provenance")
    legacy = direct_all_blocked_row(
        detail,
        actor,
        command(detail, items=[unknown_target()]),
        reported_version=detail["draft_version"] + 2,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(downgrade)
        connection.execute(FindingApprovalBatch.__table__.insert().values(**legacy))
        connection.execute(
            update(FindingImpactAssessment)
            .where(FindingImpactAssessment.state_id == UUID(detail["state_id"]))
            .values(lead_confirmed_classification="needs_assessment")
        )
        event = direct_lead_event(
            connection,
            detail,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="needs_assessment",
        )
    for migration in (upgrade, downgrade, upgrade):
        with engine.begin() as connection:
            connection.exec_driver_sql(migration)
        with Session(engine) as db:
            stored = db.get(FindingReviewEvent, (event["state_id"], event["event_id"]))
            assert stored.impact_snapshot == event["impact_snapshot"]
            assert stored.new_review_status == "approved"
            assert db.get(FindingApprovalBatch, legacy["batch_id"]).receipt == legacy["receipt"]


def test_database_rejects_reuse_of_stale_confirmation_even_with_forged_snapshot(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    response = post(
        lead,
        lead_url(root, detail),
        command(detail, action="confirm_impact", impact_confirmation={"classification": "routine"}),
    )
    assert response.status_code == 200, response.text
    confirmation = response.json()["event"]
    confirmed = get_detail(lead, root, detail)
    with (
        pytest.raises(IntegrityError, match="must match the current assessment"),
        engine.begin() as connection,
    ):
        connection.execute(
            update(FindingImpactAssessment)
            .where(
                FindingImpactAssessment.assessment_id
                == UUID(confirmation["impact_snapshot"]["assessment_id"])
            )
            .values(trigger_hits=["new rule"], threshold_results={"basis": "changed"})
        )
        direct_lead_event(
            connection,
            confirmed,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
            reused_impact_event_id=UUID(confirmation["event_id"]),
            impact_snapshot=confirmation["impact_snapshot"],
        )
    assert get_detail(lead, root, detail) == confirmed


def test_repeatable_read_cannot_reuse_confirmation_after_concurrent_assessment_edit(review_api):
    engine, _, _, lead, _, _, _, root, _ = review_api
    detail = validate_existing(review_api, "routine")
    actor = AuthSession.model_validate(lead.get("/api/v1/auth/session").json())
    confirmation = post(
        lead,
        lead_url(root, detail),
        command(detail, action="confirm_impact", impact_confirmation={"classification": "routine"}),
    )
    assert confirmation.status_code == 200, confirmation.text
    confirmation_id = UUID(confirmation.json()["event"]["event_id"])
    current = get_detail(lead, root, detail)
    with (
        pytest.raises(DBAPIError) as failure,
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale,
        stale.begin(),
    ):
        threshold = FindingImpactAssessment.__table__.c.threshold_results
        assert stale.scalar(select(threshold)) == {}
        with engine.begin() as concurrent:
            concurrent.execute(
                update(FindingImpactAssessment).values(threshold_results={"basis": "new"})
            )
        assert stale.scalar(select(threshold)) == {}
        direct_lead_event(
            stale,
            current,
            actor,
            "approve",
            lead_decision_session_id=actor.session_id,
            lead_decision_classification="routine",
            reused_impact_event_id=confirmation_id,
        )
    assert failure.value.orig.sqlstate == "40001"
    refreshed = get_detail(lead, root, detail)
    assert refreshed["draft_version"] == current["draft_version"]
    assert refreshed["audit_events"] == current["audit_events"]


def test_lead_openapi_and_read_database_errors(review_api, monkeypatch):
    _, app, _, lead, _, _, _, root, detail = review_api
    schema = app.openapi()
    paths = schema["paths"]
    investigation = "/api/v1/investigations/{investigation_id}"
    decision = (
        investigation + "/findings/{logical_finding_id}/revisions/{revision_id}/lead-decision"
    )
    operation = paths[decision]["post"]
    assert "Use confirm_impact with impact_confirmation" in operation["description"]
    components = schema["components"]["schemas"]
    assert components["LeadDecision"]["properties"]["action"]["enum"] == [
        "confirm_impact",
        "approve",
        "return_for_correction",
        "permanently_reject",
    ]
    assert components["LeadDecision"]["required"] == [
        "state_id",
        "expected_draft_version",
        "idempotency_key",
        "action",
    ]
    url = lead_url(root, detail)
    assert post(lead, url, command(detail, action="confirm_impact")).status_code == 422
    forbidden = command(
        detail,
        action="confirm_impact",
        rationale="Decision rationale.",
        impact_confirmation={"classification": "routine"},
    )
    assert post(lead, url, forbidden).status_code == 422

    def database_failure(*args, **kwargs):
        raise SQLAlchemyError("test database unavailable")

    monkeypatch.setattr("app.finding_review_api.owned_draft", database_failure)
    for end in ("/lead-queue", "/audit-events"):
        documented = paths[investigation + end]["get"]["responses"]["503"]
        assert documented["content"]["application/json"]["schema"]["$ref"].endswith("/ReviewError")
        result = lead.get(
            root.removesuffix("/findings") + end, params={"state_id": detail["state_id"]}
        )
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
        assert result.json()["error"]["retryable"] is True
