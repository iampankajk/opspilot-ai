"""Evidence-backed continuity for the frozen internal-attempt comparison.

Task 5A retained locators identify fields, not the meaning of arbitrary claims.
This contract recognizes a bounded proposition and checks its evidence at publication.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.catalog import canonical_digest
from app.finding_review import revision_citations
from app.findings_schemas import BasisStatement, CitationDraft, FindingDraft
from app.findings_validation import resolve_pointer, returned_records
from app.models import FindingRevision

ORIGIN_CLAIM = (
    "Two distinct internal attempt records share candidate customer/order and amount context."
)
SAME_TRANSACTION = "The two distinct internal attempts identify the same transaction."
DIFFERENT_TRANSACTIONS = "The two internal attempts identify different transactions."
OUTCOMES = {
    ORIGIN_CLAIM: "confirmed",
    SAME_TRANSACTION: "confirmed",
    DIFFERENT_TRANSACTIONS: "not_confirmed",
}
# These retained payloads identify two distinct attempts, the same transaction,
# and matching customer, order and amount. They establish no charge or posting outcome.
ATTEMPT_PAYLOADS = {
    "SYN-PO-ATT-002-A": "6e7ce1751a6daf7cb523e9c9ae478604293667d654f4cf48179c478f34c55d69",
    "SYN-PO-ATT-002-B": "be5949232238a0fb4ed9da5faad60ac088745222f400bd90c123caf0effb1847",
}
IDENTITY_PATH = "/payload/Transaction ~1 attempt"
CUSTOMER_ORDER_PATH = "/payload/Customer ~1 order"
AMOUNT_PATH = "/payload/Amount~1currency"
ATTEMPT_FIELDS = {
    IDENTITY_PATH: "transaction and attempt identifiers",
    CUSTOMER_ORDER_PATH: "customer and order identifiers",
    AMOUNT_PATH: "amount and currency",
}
IDENTITY_ANCHORS = {(record_id, IDENTITY_PATH) for record_id in ATTEMPT_PAYLOADS}
ATTEMPT_ANCHORS = {(record_id, path) for record_id in ATTEMPT_PAYLOADS for path in ATTEMPT_FIELDS}
LOOKUP_ANCHORS = {
    ("SYN-ZD-HANDOFF-001", "/payload/Candidate records returned"),
    ("SYN-ZD-HANDOFF-001", "/payload/Search result"),
}


def retained_attempt_basis(db: Session, revision: FindingRevision) -> bool:
    basis_ids = {
        citation_id
        for statement in revision.rationale
        if statement["kind"] == "evidence_statement"
        for citation_id in statement["citation_ids"]
    }
    return ATTEMPT_ANCHORS <= {
        (citation.evidence_record_id, citation.pointer)
        for citation in revision_citations(db, revision)
        if str(citation.citation_id) in basis_ids and citation.source_key == "internal_payments"
    }


def attempt_comparison_scope(db: Session, parent: FindingRevision, case: str, bundle: dict) -> bool:
    if (
        case != "case-duplicate-001"
        or bundle["evidence"]["dataset_version"] != "synthetic-payments-v0.1"
        or parent.claim not in OUTCOMES
    ):
        return False
    origin = (
        parent
        if parent.revision_no == 1
        else db.scalar(
            select(FindingRevision).where(
                FindingRevision.state_id == parent.state_id,
                FindingRevision.logical_finding_id == parent.logical_finding_id,
                FindingRevision.revision_no == 1,
            )
        )
    )
    if (
        origin is None
        or origin.source != "ai"
        or origin.claim != ORIGIN_CLAIM
        or not retained_attempt_basis(db, origin)
        or (parent is not origin and not retained_attempt_basis(db, parent))
    ):
        return False

    records = returned_records(bundle)
    return all(
        (record := records.get(record_id)) is not None
        and record["source_key"] == "internal_payments"
        and canonical_digest(record["payload"]) == digest
        for record_id, digest in ATTEMPT_PAYLOADS.items()
    )


def matches_attempt_comparison(candidate: FindingDraft) -> bool:
    if (
        candidate.kind != "observation"
        or OUTCOMES.get(candidate.claim) != candidate.proposed_status
    ):
        return False
    if any(
        (citation.evidence_record_id, citation.pointer) not in ATTEMPT_ANCHORS | LOOKUP_ANCHORS
        for citation in candidate.citations
    ) or any(
        set(statement.result_source_keys) - {"internal_payments", "support_lookup"}
        for statement in candidate.rationale + candidate.limitations
    ):
        return False
    rationale_indexes = {
        index
        for statement in candidate.rationale
        if statement.kind == "evidence_statement"
        for index in statement.citation_indexes
    }
    evidence = {
        (citation.evidence_record_id, citation.pointer, citation.role)
        for index, citation in enumerate(candidate.citations)
        if index in rationale_indexes
    }
    if not ATTEMPT_ANCHORS <= {(record, pointer) for record, pointer, _ in evidence}:
        return False
    required = IDENTITY_ANCHORS if candidate.claim == DIFFERENT_TRANSACTIONS else ATTEMPT_ANCHORS
    role = "contradicts" if candidate.claim == DIFFERENT_TRANSACTIONS else "supports"
    return {(record, pointer, role) for record, pointer in required} <= evidence


def render_attempt_comparison(claim: str, bundle: dict) -> FindingDraft:
    """Render a validated outcome using only the two pinned payloads."""
    records = returned_records(bundle)
    first_id, second_id = ATTEMPT_PAYLOADS
    first_record = records[first_id]
    transaction = resolve_pointer(first_record, IDENTITY_PATH).split(" / ", 1)[0].strip("`")
    customer_order = resolve_pointer(first_record, CUSTOMER_ORDER_PATH).replace("`", "")
    amount = resolve_pointer(first_record, AMOUNT_PATH)
    refutation = claim == DIFFERENT_TRANSACTIONS
    comparison = (
        f"Internal attempts {first_id} and {second_id} identify the same transaction "
        f"{transaction}, customer/order {customer_order}, and amount {amount}."
    )
    if refutation:
        comparison += (
            " The shared transaction identifier contradicts the different-transaction claim."
        )
    citations = []
    for record_id in ATTEMPT_PAYLOADS:
        for pointer, description in ATTEMPT_FIELDS.items():
            value = resolve_pointer(records[record_id], pointer)
            role = "supports"
            if refutation:
                role = "contradicts" if pointer == IDENTITY_PATH else "context"
            citations.append(
                CitationDraft(
                    evidence_record_id=record_id,
                    pointer=pointer,
                    role=role,
                    explanation=f"Retained {description}: {value}.",
                )
            )
    return FindingDraft(
        kind="observation",
        claim=claim,
        proposed_status=OUTCOMES[claim],
        citations=citations,
        rationale=[
            BasisStatement(
                text=comparison,
                kind="evidence_statement",
                citation_indexes=list(range(len(citations))),
                result_source_keys=[],
            )
        ],
        limitations=[],
        next_questions=[],
    )
