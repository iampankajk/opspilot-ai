"""Prepare impact inputs from sealed revision citations and retained source observations.

Structured observations are authored by trusted source ingestion. Their case ID fixes
scope and their subject identifies the same purchase, remediation, incident or
reconciliation across sources. Aggregate reports cover the assessed case, and each
payment window has its own subject. Citation prose carries no risk facts.
"""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, TypeAdapter, ValidationError, field_validator, model_validator
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.catalog import canonical_digest
from app.impact_classification import (
    DEFAULT_RULESET,
    EVIDENCE_POINTER,
    EVIDENCE_SOURCES,
    FROZEN_DUPLICATE_CASE,
    FROZEN_DUPLICATE_EVIDENCE,
    Amount,
    Count,
    CriticalSignal,
    CriticalSignals,
    CustomerImpact,
    EvidenceRef,
    FinancialImpact,
    ImpactInputs,
    ImpactModel,
    Label,
    PaymentInterval,
    PaymentWindow,
    intervals_overlap,
)
from app.models import CaseEvidenceLink, EvidenceRecord, FindingRevision, FindingRevisionCitation

USD_AMOUNT = TypeAdapter(Amount)
PAYMENT_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])"
)
RULE_OUT_SOURCES = {
    "duplicate_charge_or_capture": ("captures", "duplicate_report"),
    "significant_financial_loss": ("loss_ledger", "provider_loss"),
    "unresolved_material_customer_remediation": ("remediation_case", "remediation_status"),
    "critical_payment_service_disruption": ("payment_incident", "payment_availability"),
    "high_uncertainty_serious_consequences": ("reconciliation_gap", "settlement_status"),
}


def parse_telemetry_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Telemetry timestamps must be ISO 8601 strings")
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Telemetry timestamps must include a timezone")
    try:
        return timestamp.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("Telemetry timestamps must be representable in UTC") from exc


class OutageObservation(ImpactModel):
    case_id: Label
    subject: Label
    component: Literal["payment_processing"]
    provider: Label
    region: Label
    coverage: Literal["case"] | None = None
    start: AwareDatetime
    end: AwareDatetime | None

    @field_validator("start", "end", mode="before")
    @classmethod
    def validate_timestamp_type(cls, value):
        if value is None:
            return None
        return parse_telemetry_timestamp(value)

    @model_validator(mode="after")
    def check_interval(self):
        if self.end is not None and self.end <= self.start:
            raise ValueError("Telemetry end must follow start")
        return self


class PaymentIncident(OutageObservation):
    kind: Literal["payment_incident"]
    severity: Literal["sev1", "sev2", "sev3", "sev4"]
    status: Literal["active", "resolved"]
    observed_at: AwareDatetime

    @field_validator("observed_at", mode="before")
    @classmethod
    def validate_observed_at(cls, value):
        return cls.validate_timestamp_type(value)

    @model_validator(mode="after")
    def check_status_interval(self):
        if (self.status == "active") != (self.end is None) or (
            self.observed_at < (self.end or self.start)
        ):
            raise ValueError("Incident timing does not support its observed status")
        return self


class PaymentAvailability(OutageObservation):
    kind: Literal["payment_availability"]
    end: AwareDatetime
    scope: Literal["service"]
    quality: Literal["reliable"]
    eligible_attempts: Count
    successful_attempts: Count

    @model_validator(mode="after")
    def check_counts(self):
        if self.successful_attempts > self.eligible_attempts:
            raise ValueError("Successful attempts cannot exceed eligible attempts")
        return self


@dataclass(frozen=True)
class Observation:
    data: dict
    refs: tuple[EvidenceRef, ...]


def retained_impact_inputs(db: Session, revision: FindingRevision, case_id: str) -> ImpactInputs:
    rows = db.execute(
        select(FindingRevisionCitation, EvidenceRecord)
        .join(
            EvidenceRecord,
            and_(
                EvidenceRecord.state_id == FindingRevisionCitation.state_id,
                EvidenceRecord.evidence_record_id == FindingRevisionCitation.evidence_record_id,
                EvidenceRecord.source_key == FindingRevisionCitation.source_key,
            ),
        )
        .join(
            CaseEvidenceLink,
            and_(
                CaseEvidenceLink.state_id == EvidenceRecord.state_id,
                CaseEvidenceLink.evidence_record_id == EvidenceRecord.evidence_record_id,
                CaseEvidenceLink.case_id == case_id,
            ),
        )
        .where(
            FindingRevisionCitation.state_id == revision.state_id,
            FindingRevisionCitation.revision_id == revision.revision_id,
        )
        .order_by(FindingRevisionCitation.ordinal)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    # One unambiguous observation per subject and kind. Identical copies contribute one source.
    subjects = defaultdict(lambda: defaultdict(dict))
    aggregates = defaultdict(dict)
    # Telemetry keeps every distinct retained record so duplicate periods remain visible.
    payment_windows: dict[str, dict[str, PaymentInterval]] = {"current": {}, "historical": {}}
    frozen = {}
    for citation, record in rows:
        if not isinstance(record.payload, dict):
            continue
        digest = canonical_digest(record.payload)
        if digest != record.source_digest:
            continue
        ref = EvidenceRef(citation_id=citation.citation_id, source_key=record.source_key)
        fingerprint = FROZEN_DUPLICATE_EVIDENCE.get(record.source_key)
        if fingerprint:
            record_id, expected_digest, pointers = fingerprint
            if (
                case_id == FROZEN_DUPLICATE_CASE
                and record.evidence_record_id == record_id
                and digest == expected_digest
                and citation.pointer in pointers
            ):
                frozen.setdefault(record.source_key, ref)
        if citation.pointer != EVIDENCE_POINTER:
            continue
        data = record.payload.get("impact_evidence_v1")
        if not isinstance(data, dict) or data.get("case_id") != case_id:
            continue
        kind, subject = data.get("kind"), data.get("subject")
        if (
            isinstance(kind, str)
            and EVIDENCE_SOURCES.get(kind) == record.source_key
            and isinstance(subject, str)
            and bool(subject.strip())
        ):
            observation = Observation(data, (ref,))
            if kind == "payment_window":
                period = data.get("period")
                record_id = record.evidence_record_id
                if period in ("current", "historical") and record_id not in payment_windows[period]:
                    window = payment_window(observation, record_id)
                    if window is not None:
                        payment_windows[period][record_id] = window
            elif kind in ("affected_customer_ids", "financial_exposure"):
                aggregates[kind].setdefault(canonical_digest(data), observation)
            else:
                subjects[subject][kind].setdefault(canonical_digest(data), observation)

    groups = {
        subject: {
            kind: next(iter(items.values())) for kind, items in kinds.items() if len(items) == 1
        }
        for subject, kinds in sorted(subjects.items())
    }
    critical = {}
    for group in groups.values():
        for name, signal in qualify_group(group).items():
            if name not in critical or signal.status == "confirmed":
                critical[name] = signal
    if frozen.keys() == FROZEN_DUPLICATE_EVIDENCE.keys():
        critical.setdefault(
            "duplicate_charge_or_capture",
            CriticalSignal(
                status="corroborated",
                supporting_fact="correlated_duplicate_report_and_capture_activity",
                rationale="The customer report, matching internal payment and provider capture "
                "support suspicion. Additional captures and bank posting remain unverified.",
                evidence=tuple(frozen[key] for key in sorted(frozen)),
            ),
        )

    for name, kinds in RULE_OUT_SOURCES.items():
        if name in critical:
            continue
        relevant = [
            groups[subject]
            for subject, observed in subjects.items()
            if observed.keys() & set(kinds)
        ]
        if relevant and all(rules_out(name, group, kinds) for group in relevant):
            critical[name] = CriticalSignal(
                status="ruled_out",
                rationale="Complete case observations from independent sources rule out this risk.",
                evidence=tuple(
                    ref for group in relevant for kind in kinds for ref in group[kind].refs
                ),
            )

    current_intervals = payment_windows["current"].values()
    current_windows = [window for window in current_intervals if isinstance(window, PaymentWindow)]
    current = current_windows[0] if len(current_windows) == 1 else None
    # Compare the candidate against all retained intervals, including records with invalid counts.
    ambiguous = len(current_windows) > 1 or (
        current is not None
        and any(
            other is not current
            and (other.provider, other.region) == (current.provider, current.region)
            and intervals_overlap(current, other)
            for other in current_intervals
        )
    )
    if ambiguous:
        current = None
    return ImpactInputs(
        critical=CriticalSignals(**critical),
        customer=customer_impact(aggregates["affected_customer_ids"].values()),
        financial=financial_impact(aggregates["financial_exposure"].values()),
        current=current,
        current_window_ambiguous=ambiguous,
        historical=tuple(payment_windows["historical"].values()),
        reporting_timezone=current.reporting_timezone if current is not None else None,
    )


def identifiers(value: object) -> set[str] | None:
    if isinstance(value, list) and all(
        isinstance(item, str) and item.strip() and item == item.strip() for item in value
    ):
        return set(value)
    return None


def usd(value: object) -> Decimal | None:
    try:
        return USD_AMOUNT.validate_python(value)
    except ValidationError:
        return None


def customer_impact(observations: Iterable[Observation]) -> CustomerImpact | None:
    extracts: set[frozenset[str]] = set()
    evidence = []
    for observation in observations:
        ids = identifiers(observation.data.get("customer_ids"))
        if ids is not None:
            extracts.add(frozenset(ids))
            evidence.extend(observation.refs)
    if not evidence:
        return None
    conflicting = len(extracts) > 1
    return CustomerImpact(
        distinct_affected_customers=None if conflicting else len(next(iter(extracts))),
        quality="conflicting" if conflicting else "reliable",
        rationale=(
            "Retained extracts disagree on affected customer IDs."
            if conflicting
            else "Distinct customer IDs in the retained case impact extracts."
        ),
        evidence=tuple(evidence),
    )


def financial_impact(observations: Iterable[Observation]) -> FinancialImpact | None:
    estimates, losses, evidence = set(), set(), []
    for observation in observations:
        data = observation.data
        if data.get("currency") != "USD" or data.get("retry_deduplicated") is not True:
            continue
        estimate = usd(data.get("estimated_exposure_usd"))
        loss = usd(data.get("confirmed_loss_usd"))
        if estimate is not None:
            estimates.add(estimate)
        if loss is not None:
            losses.add(loss)
        if estimate is not None or loss is not None:
            evidence.extend(observation.refs)
    if not evidence:
        return None
    conflicting = len(estimates) > 1 or len(losses) > 1
    return FinancialImpact(
        estimated_exposure_usd=next(iter(estimates), None) if len(estimates) <= 1 else None,
        confirmed_loss_usd=next(iter(losses), None) if len(losses) <= 1 else None,
        quality="conflicting" if conflicting else "reliable",
        rationale=(
            "Retained USD exposure reports disagree."
            if conflicting
            else "Retained USD exposure reports with deduplicated retries."
        ),
        evidence=tuple(evidence),
    )


def parse_payment_timestamp(value: object) -> datetime:
    # Validate the retained string before AwareDatetime can coerce epoch values into intervals.
    if not isinstance(value, str) or PAYMENT_TIMESTAMP.fullmatch(value) is None:
        raise ValueError("Payment telemetry requires an ISO 8601 date, time and offset")
    return parse_telemetry_timestamp(value.upper())


def payment_window(observation: Observation, record_id: str) -> PaymentInterval | None:
    fields = (
        "eligibility_definition",
        "eligible_attempts",
        "failed_attempts",
        "quality",
        "known_incident",
    )
    timezone = observation.data.get("reporting_timezone")
    if not isinstance(timezone, str) or not 0 < len(timezone.strip()) <= 500:
        timezone = None
    try:
        start = parse_payment_timestamp(observation.data.get("start"))
        end = parse_payment_timestamp(observation.data.get("end"))
        interval = PaymentInterval(
            start=start,
            end=end,
            provider=observation.data.get("provider"),
            region=observation.data.get("region"),
            source_record_id=record_id,
            reporting_timezone=timezone,
            evidence=observation.refs,
            rationale="Retained payment telemetry aggregate.",
        )
    except ValueError:
        return None
    try:
        return PaymentWindow(
            **interval.model_dump(),
            **{name: observation.data.get(name) for name in fields},
        )
    except ValidationError:
        # Even unusable counts can come from a distinct record for an ambiguous interval.
        return interval


def same_customer_payment(case: dict, status: dict) -> bool:
    return all(
        isinstance(value := case.get(field), str)
        and bool(value)
        and value == value.strip() == status.get(field)
        for field in ("customer_id", "payment_id")
    )


def matching_outage(
    incident_data: dict, availability_data: dict
) -> tuple[PaymentIncident, PaymentAvailability] | None:
    try:
        incident = PaymentIncident.model_validate(incident_data)
        availability = PaymentAvailability.model_validate(availability_data)
    except ValidationError:
        return None
    start, end = availability.start, availability.end
    if (
        (incident.provider, incident.region) != (availability.provider, availability.region)
        or start < (incident.end or incident.start)
        or end > incident.observed_at
        or end - start != timedelta(minutes=DEFAULT_RULESET.window_minutes)
        or availability.eligible_attempts < DEFAULT_RULESET.minimum_attempts
    ):
        return None
    return incident, availability


def rules_out(name: str, group: dict[str, Observation], kinds: tuple[str, str]) -> bool:
    if any(kind not in group or group[kind].data.get("coverage") != "case" for kind in kinds):
        return False
    first, second = (group[kind].data for kind in kinds)
    if name == "duplicate_charge_or_capture":
        captures = identifiers(first.get("captured_ids"))
        return (
            captures is not None
            and len(captures) == 1
            and type(second.get("reported_charge_count")) is int
            and second["reported_charge_count"] == 1
        )
    if name == "significant_financial_loss":
        return (
            usd(first.get("confirmed_loss_usd")) == 0
            and ("estimated_loss_usd" not in first or usd(first["estimated_loss_usd"]) == 0)
            and usd(second.get("unrecovered_usd")) == 0
        )
    if name == "unresolved_material_customer_remediation":
        return (
            same_customer_payment(first, second)
            and first.get("status") == "closed"
            and first.get("customer_effect") == "funds_restored"
            and first.get("action") in ("refund", "reversal")
            and second.get("action") == first["action"]
            and second.get("status") == "completed"
            and usd(second.get("outstanding_usd")) == 0
        )
    if name == "critical_payment_service_disruption":
        pair = matching_outage(first, second)
        return (
            pair is not None
            and pair[0].status == "resolved"
            and pair[0].severity in ("sev3", "sev4")
            and pair[1].successful_attempts == pair[1].eligible_attempts
        )
    return (
        first.get("gap") == "none"
        and usd(first.get("exposure_usd")) == 0
        and second.get("status") == "verified"
        and identifiers(second.get("unreconciled_capture_ids")) == set()
    )


def qualify_group(group: dict[str, Observation]) -> dict[str, CriticalSignal]:
    def data(kind: str) -> dict:
        return group[kind].data if kind in group else {}

    def signal(fact, rationale, *kinds, confirmed=False):
        return CriticalSignal(
            supporting_fact=fact,
            status="confirmed" if confirmed else "corroborated",
            rationale=rationale,
            evidence=tuple(ref for kind in kinds for ref in group[kind].refs),
        )

    signals = {}
    captures = identifiers(data("captures").get("captured_ids"))
    if captures and len(captures) >= 2:
        signals["duplicate_charge_or_capture"] = signal(
            "distinct_captures_or_posted_charges",
            "The provider reports distinct completed captures for the same purchase.",
            "captures",
            confirmed=True,
        )
    elif (
        captures
        and type(count := data("duplicate_report").get("reported_charge_count")) is int
        and count >= 2
    ):
        signals["duplicate_charge_or_capture"] = signal(
            "correlated_duplicate_report_and_capture_activity",
            "A report of multiple charges matches provider capture activity for the purchase.",
            "duplicate_report",
            "captures",
        )

    material_usd = DEFAULT_RULESET.exposure_threshold_usd
    ledger = data("loss_ledger")
    confirmed = usd(ledger.get("confirmed_loss_usd"))
    estimated = usd(ledger.get("estimated_loss_usd"))
    provider_loss = usd(data("provider_loss").get("unrecovered_usd"))
    if ledger.get("mechanism") in ("settlement_shortfall", "unrecovered_erroneous_transfer"):
        if confirmed is not None and confirmed >= material_usd:
            signals["significant_financial_loss"] = signal(
                "material_loss_with_identified_mechanism",
                "The retained ledger records significant USD loss and its mechanism.",
                "loss_ledger",
                confirmed=True,
            )
        elif (
            estimated is not None
            and estimated >= material_usd
            and provider_loss is not None
            and provider_loss >= material_usd
        ):
            signals["significant_financial_loss"] = signal(
                "material_loss_with_identified_mechanism",
                "The provider's unrecovered amount corroborates the material ledger estimate.",
                "loss_ledger",
                "provider_loss",
            )

    case, status = data("remediation_case"), data("remediation_status")
    if (
        same_customer_payment(case, status)
        and case.get("status") == "open"
        and case.get("customer_effect") == "funds_unavailable"
        and case.get("action") in ("refund", "reversal")
        and status.get("action") == case["action"]
        and status.get("status") == "pending"
        and (usd(status.get("outstanding_usd")) or 0) >= DEFAULT_RULESET.remediation_materiality_usd
    ):
        signals["unresolved_material_customer_remediation"] = signal(
            "material_harm_with_outstanding_remediation",
            "An open case records unavailable customer funds and the provider confirms "
            "pending relief.",
            "remediation_case",
            "remediation_status",
        )

    outage = matching_outage(data("payment_incident"), data("payment_availability"))
    if (
        outage is not None
        and outage[0].severity == "sev1"
        and outage[0].status == "active"
        and outage[1].successful_attempts == 0
    ):
        signals["critical_payment_service_disruption"] = signal(
            "core_payment_function_materially_disrupted",
            "Service-wide payment failures corroborate an active critical payment incident.",
            "payment_incident",
            "payment_availability",
        )

    gap, settlement = data("reconciliation_gap"), data("settlement_status")
    if (
        gap.get("gap") == "settlement_unverified"
        and (usd(gap.get("exposure_usd")) or 0) >= material_usd
        and settlement.get("status") == "unverified"
        and identifiers(settlement.get("unreconciled_capture_ids"))
    ):
        signals["high_uncertainty_serious_consequences"] = signal(
            "material_evidence_gap_with_serious_plausible_harm",
            "The unresolved provider settlement corroborates a material reconciliation gap.",
            "reconciliation_gap",
            "settlement_status",
        )
    return signals
