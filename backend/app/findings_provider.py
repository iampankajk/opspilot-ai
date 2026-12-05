"""Findings adapter contract and the deterministic offline implementation."""

import json
from dataclasses import dataclass
from typing import Literal, Never, Protocol

from app.findings_schemas import ProviderName
from app.findings_validation import returned_records

TokenCountKind = Literal["mock_estimate", "openai_input_tokens", "gemini_count_tokens"]
ProviderStatus = Literal["completed", "refused", "incomplete", "invalid", "failed", "configuration"]


@dataclass(frozen=True)
class InputCount:
    input_tokens: int
    kind: TokenCountKind


@dataclass(frozen=True)
class ProviderResult:
    output_json: str
    status: ProviderStatus = "completed"
    model: str | None = "mock-findings-v1"
    response_id: str | None = None
    usage: dict[str, int] | None = None
    standard_tier: bool = False


class ProviderFailure(Exception):
    """Adapters translate provider exceptions to one of these safe categories."""

    def __init__(
        self, kind: Literal["configuration", "rate_limit", "connection", "unavailable", "invalid"]
    ):
        super().__init__(kind)
        self.kind = kind


class FindingsProvider(Protocol):
    @property
    def name(self) -> ProviderName: ...

    async def count_input(self, bundle: dict, *, timeout: float) -> InputCount: ...

    async def generate(self, bundle: dict, *, timeout: float) -> ProviderResult: ...


_DUPLICATE_JSON_FIELD = object()


def _collect_pointers(node: object, prefix: str, pointers: list[str]) -> None:
    if isinstance(node, dict):
        if not node:
            if prefix not in {"/payload", "/timestamps"} and len(prefix) <= 256:
                pointers.append(prefix)
            return
        for key in sorted(node):
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            _collect_pointers(node[key], f"{prefix}/{escaped}", pointers)
    elif isinstance(node, list):
        if not node:
            if prefix not in {"/payload", "/timestamps"} and len(prefix) <= 256:
                pointers.append(prefix)
            return
        for index, item in enumerate(node):
            _collect_pointers(item, f"{prefix}/{index}", pointers)
    elif prefix not in {"/payload", "/timestamps"} and len(prefix) <= 256:
        pointers.append(prefix)


def valid_citation_pointers(bundle: dict) -> dict[str, list[str]]:
    evidence = bundle.get("evidence")
    if not isinstance(evidence, dict):
        return {}
    outcomes = evidence.get("source_outcomes")
    if not isinstance(outcomes, list):
        return {}
    records: dict[str, dict] = {}
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            continue
        for record in outcome.get("records", ()):
            if isinstance(record, dict) and isinstance(record.get("evidence_record_id"), str):
                records[record["evidence_record_id"]] = record
    catalog: dict[str, list[str]] = {}
    for record_id in sorted(records):
        record = records[record_id]
        pointers: list[str] = []
        for root in ("payload", "timestamps"):
            if isinstance(record.get(root), (dict, list)):
                _collect_pointers(record[root], f"/{root}", pointers)
        catalog[record_id] = pointers
    return catalog


def evidence_message(bundle: dict) -> str:
    data = json.dumps(
        {
            "context": bundle["context"],
            "evidence": bundle["evidence"],
            "valid_citation_pointers": valid_citation_pointers(bundle),
        },
        sort_keys=True,
    )
    return f"Selected synthetic case evidence (JSON):\n{data}"


def is_token_count(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2_147_483_647


def mark_duplicate_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Keep each duplicate at its original location without choosing either value.
    fields = {}
    for key, value in pairs:
        fields[key] = _DUPLICATE_JSON_FIELD if key in fields else value
    return fields


def has_duplicate_json_field(value: object) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if item is _DUPLICATE_JSON_FIELD:
            return True
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def reject_non_json_constant(_: str) -> Never:
    raise ValueError("Invalid JSON numeric literal")


def citation(record, field, role="context"):
    return {
        "evidence_record_id": record,
        "pointer": "/payload/" + field.replace("~", "~0").replace("/", "~1"),
        "role": role,
        "explanation": "This retained field provides the stated evidence basis.",
    }


def finding(
    claim, status, citations, rationale, *, limitations=None, sources=None, hypothesis=False
):
    return {
        "kind": "hypothesis" if hypothesis else "observation",
        "claim": claim,
        "proposed_status": status,
        "citations": citations,
        "rationale": [
            {
                "text": rationale,
                "kind": "unverified_hypothesis" if hypothesis else "evidence_statement",
                "citation_indexes": list(range(len(citations))),
                "result_source_keys": sources or [],
            }
        ],
        "limitations": []
        if limitations is None
        else [
            {
                "text": limitations,
                "kind": "evidence_statement",
                "citation_indexes": list(range(len(citations))),
                "result_source_keys": sources or [],
            }
        ],
        "next_questions": [
            "What additional evidence would establish the provider and bank outcomes?"
        ],
    }


class MockFindingsProvider:
    """Fixed synthetic-scenario examples, not AI reasoning or a financial inference engine."""

    name: ProviderName = "mock"

    async def count_input(self, bundle: dict, *, timeout: float) -> InputCount:
        # Deterministic test units only; this is deliberately NOT an OpenAI token counter.
        units = (len(json.dumps(bundle, sort_keys=True).encode()) + 3) // 4
        return InputCount(max(1, units), "mock_estimate")

    async def generate(self, bundle: dict, *, timeout: float) -> ProviderResult:
        records = returned_records(bundle)
        proposals = []
        if "SYN-PO-ATT-001" in records:
            proposals.append(
                finding(
                    "The internal attempt recorded an unknown outcome after timeout.",
                    "confirmed",
                    [
                        citation("SYN-PO-ATT-001", f, "supports")
                        for f in ("Internal status", "Sanitized internal error")
                    ],
                    "The internal status and sanitized error record an unknown outcome "
                    "after a timeout.",
                )
            )
        if "SYN-STRIPE-FAIL-001" in records:
            proposals.append(
                finding(
                    "The available evidence establishes that this payment was never captured.",
                    "inconclusive",
                    [
                        citation("SYN-STRIPE-FAIL-001", f)
                        for f in (
                            "Capture event in this returned extract",
                            "Extract completeness",
                            "Settlement/bank posting evidence",
                        )
                    ],
                    "The incomplete returned extract cannot establish whether a capture occurred.",
                    limitations=(
                        "Provider completeness is unverified and bank/settlement evidence is "
                        "not constructed."
                    ),
                    hypothesis=True,
                )
            )
        if {"SYN-PO-ATT-002-A", "SYN-PO-ATT-002-B", "SYN-ZD-HANDOFF-001"} <= records.keys():
            refs = [
                citation(r, f, "supports")
                for r in ("SYN-PO-ATT-002-A", "SYN-PO-ATT-002-B")
                for f in ("Transaction / attempt", "Customer / order", "Amount/currency")
            ]
            refs += [
                citation("SYN-ZD-HANDOFF-001", f, "supports")
                for f in ("Candidate records returned", "Search result")
            ]
            proposals.append(
                finding(
                    "Two distinct internal attempt records share candidate customer/order "
                    "and amount context.",
                    "confirmed",
                    refs,
                    "The two internal attempts share the candidate context attributed to "
                    "the documented Support lookup.",
                )
            )
        if "SYN-STRIPE-DUP-001" in records:
            refs = [
                citation("SYN-STRIPE-DUP-001", f)
                for f in (
                    "Returned lifecycle events",
                    "Extract scope and completeness",
                    "Settlement/bank posting evidence",
                )
            ]
            proposals.append(
                finding(
                    "The returned provider extract contains two distinct capture references.",
                    "not_confirmed",
                    refs,
                    "The examined extract lists one capture reference; this does not "
                    "prove there was only one capture in reality.",
                )
            )
            bank_refs = list(refs)
            bank_rationale = (
                "The returned provider extract cannot establish the customer's bank "
                "posting outcome."
            )
            if "SYN-ZD-TICKET-002" in records:
                bank_refs.extend(
                    citation("SYN-ZD-TICKET-002", field)
                    for field in ("Reported issue", "Bank/issuer evidence")
                )
                bank_rationale += (
                    " The ticket records customer-reported symptoms; independent bank/issuer "
                    "verification is still missing."
                )
            for claim in (
                "The customer's bank posted two debits.",
                "The customer was charged only once.",
            ):
                proposals.append(
                    finding(
                        claim,
                        "inconclusive",
                        bank_refs,
                        bank_rationale,
                        limitations=(
                            "Provider completeness is unverified and bank/settlement evidence is "
                            "not constructed."
                        ),
                        hypothesis=True,
                    )
                )
        provider = next(
            s for s in bundle["evidence"]["source_outcomes"] if s["source_key"] == "stripe"
        )
        if provider["execution_status"] != "completed":
            proposals.append(
                finding(
                    "The available evidence establishes the customer's final payment outcome.",
                    "inconclusive",
                    [],
                    "The selected provider retrieval failed or was interrupted; its "
                    "outcome remains unknown.",
                    sources=["stripe"],
                    hypothesis=True,
                )
            )
        if "prior_claim" in bundle["context"]:
            proposals = [
                item for item in proposals if item["claim"] == bundle["context"]["prior_claim"]
            ]
        output = {
            "schema_version": "task5.v1",
            "findings": proposals,
            "no_findings_reason": None if proposals else "no_assessable_claims",
        }
        if (len(json.dumps(output).encode()) + 3) // 4 > bundle["response_options"][
            "max_output_tokens"
        ]:
            return ProviderResult(
                "", status="incomplete", usage={"input_tokens": 0, "output_tokens": 0}
            )
        return ProviderResult(json.dumps(output), usage={"input_tokens": 0, "output_tokens": 0})
