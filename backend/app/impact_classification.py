"""Deterministic classification of structured, evidence-backed risk inputs."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.catalog import canonical_digest

Classification = Literal["routine", "high_impact", "needs_assessment"]
Count = Annotated[int, Field(strict=True, ge=0)]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]
Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=20, decimal_places=6)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
WEEK = timedelta(weeks=1)
QUALIFICATION_POLICY_VERSION = "retained-evidence-v5"
MIN_CORROBORATING_SOURCES = 2
EVIDENCE_POINTER = "/payload/impact_evidence_v1"
EVIDENCE_SOURCES = {
    "captures": "stripe",
    "duplicate_report": "zendesk",
    "loss_ledger": "internal_payments",
    "provider_loss": "stripe",
    "remediation_case": "zendesk",
    "remediation_status": "stripe",
    "payment_incident": "incident_alert",
    "payment_availability": "metrics",
    "reconciliation_gap": "internal_payments",
    "settlement_status": "stripe",
    "affected_customer_ids": "internal_payments",
    "financial_exposure": "internal_payments",
    "payment_window": "metrics",
}
# Authored evidence in the frozen fixture predates the structured observations.
# Pin the exact content and require a substantive citation in each source.
FROZEN_DUPLICATE_CASE = "case-duplicate-001"
FROZEN_DUPLICATE_EVIDENCE = {
    "zendesk": (
        "SYN-ZD-TICKET-002",
        "8d3fd5a705dbacfc4ff8674573689566e1db34f997dfe601b0f9e4df29154c36",
        ("/payload/Reported issue",),
    ),
    "internal_payments": (
        "SYN-PO-ATT-002-B",
        "be5949232238a0fb4ed9da5faad60ac088745222f400bd90c123caf0effb1847",
        ("/payload/Customer ~1 order", "/payload/Capture reference"),
    ),
    "stripe": (
        "SYN-STRIPE-DUP-001",
        "838f4c2b998ff14f84de4a086931341556cf7c6edddfa67dd1a054a09daa5a59",
        ("/payload/Returned lifecycle events",),
    ),
}

CRITICAL_RULES = {
    "duplicate_charge_or_capture": "Correlated evidence supports suspected duplicate charging or "
    "captures for one purchase. A retry or repeated reference alone is insufficient.",
    "significant_financial_loss": "Financial evidence supports confirmed or suspected significant "
    "loss, with a credible loss mechanism and material scope.",
    "unresolved_material_customer_remediation": "Evidence identifies material customer financial "
    "harm with unresolved remediation, such as an outstanding refund or reversal.",
    "critical_payment_service_disruption": "Operational evidence supports significant disruption "
    "of a core payment function, beyond isolated failures.",
    "high_uncertainty_serious_consequences": "An identified evidence gap leaves a corroborated, "
    "plausible path to serious consequences. Missing data alone is insufficient.",
}
QUALIFYING_FACTS = {
    "duplicate_charge_or_capture": {
        "distinct_captures_or_posted_charges",
        "correlated_duplicate_report_and_capture_activity",
    },
    "significant_financial_loss": {"material_loss_with_identified_mechanism"},
    "unresolved_material_customer_remediation": {"material_harm_with_outstanding_remediation"},
    "critical_payment_service_disruption": {"core_payment_function_materially_disrupted"},
    "high_uncertainty_serious_consequences": {"material_evidence_gap_with_serious_plausible_harm"},
}
CORROBORATION_REQUIRED = {
    "correlated_duplicate_report_and_capture_activity",
    "material_harm_with_outstanding_remediation",
    "core_payment_function_materially_disrupted",
    "material_evidence_gap_with_serious_plausible_harm",
}


class ImpactModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceRef(ImpactModel):
    citation_id: UUID
    source_key: Label


class EvidenceBasis(ImpactModel):
    rationale: Label
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1)


class CriticalSignal(EvidenceBasis):
    status: Literal["confirmed", "corroborated", "ruled_out", "weak", "conflicting"]
    supporting_fact: (
        Literal[
            "distinct_captures_or_posted_charges",
            "correlated_duplicate_report_and_capture_activity",
            "material_loss_with_identified_mechanism",
            "material_harm_with_outstanding_remediation",
            "core_payment_function_materially_disrupted",
            "material_evidence_gap_with_serious_plausible_harm",
        ]
        | None
    ) = None


class CriticalSignals(ImpactModel):
    duplicate_charge_or_capture: CriticalSignal | None = None
    significant_financial_loss: CriticalSignal | None = None
    unresolved_material_customer_remediation: CriticalSignal | None = None
    critical_payment_service_disruption: CriticalSignal | None = None
    high_uncertainty_serious_consequences: CriticalSignal | None = None


class CustomerImpact(EvidenceBasis):
    distinct_affected_customers: Count | None = None
    quality: Literal["reliable", "conflicting", "unreliable"]


class FinancialImpact(EvidenceBasis):
    # The upstream evidence must exclude double-counted retries and substantiate USD valuation.
    estimated_exposure_usd: Amount | None = None
    confirmed_loss_usd: Amount | None = None
    quality: Literal["reliable", "conflicting", "unreliable"]


class PaymentInterval(EvidenceBasis):
    start: AwareDatetime
    end: AwareDatetime
    provider: Label | None
    region: Label | None
    source_record_id: Label | None = None
    reporting_timezone: Label | None = None

    @model_validator(mode="after")
    def check_interval(self):
        try:
            start, end = self.start.astimezone(UTC), self.end.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("Window timestamps must be representable in UTC") from exc
        if start >= end:
            raise ValueError("Window end must follow its start")
        return self


class PaymentWindow(PaymentInterval):
    eligibility_definition: Label | None
    eligible_attempts: Count
    failed_attempts: Count
    quality: Literal["reliable", "incomplete", "misattributed", "delayed", "unreliable"]
    known_incident: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def check_window(self):
        if self.failed_attempts > self.eligible_attempts:
            raise ValueError("Failed attempts cannot exceed eligible attempts")
        return self


class ImpactInputs(ImpactModel):
    critical: CriticalSignals = Field(default_factory=CriticalSignals)
    customer: CustomerImpact | None = None
    financial: FinancialImpact | None = None
    current: PaymentWindow | None = None
    current_window_ambiguous: bool = False
    historical: tuple[PaymentWindow | PaymentInterval, ...] = ()
    reporting_timezone: Label | None = None


class ImpactRuleset(ImpactModel):
    version: Label = "impact-v1"
    customer_threshold: PositiveCount = 100
    exposure_threshold_usd: Annotated[Amount, Field(gt=0)] = Decimal("10000")
    # Fictional MVP assumption for customer funds still unavailable.
    remediation_materiality_usd: Annotated[Amount, Field(gt=0)] = Decimal("100")
    failure_rate: Annotated[Amount, Field(gt=0, le=1)] = Decimal("0.20")
    minimum_attempts: PositiveCount = 100
    baseline_minimum_attempts: PositiveCount = 100
    baseline_multiplier: Annotated[Amount, Field(ge=1)] = Decimal("3")
    baseline_increase: Annotated[Amount, Field(gt=0, le=1)] = Decimal("0.05")
    window_minutes: PositiveCount = 15
    baseline_lookback_weeks: PositiveCount = 4
    baseline_required_windows: PositiveCount = 3

    @model_validator(mode="after")
    def check_baseline(self):
        if self.baseline_required_windows > self.baseline_lookback_weeks:
            raise ValueError("Required windows cannot exceed baseline lookback")
        return self


DEFAULT_RULESET = ImpactRuleset()


class ImpactResult(ImpactModel):
    ruleset_version: str
    system_classification: Classification
    trigger_hits: list[str]
    threshold_results: dict

    @property
    def high_impact_origin(self) -> bool:
        return self.system_classification == "high_impact"


def canonical_decimal(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def assess_impact(inputs: ImpactInputs, rules: ImpactRuleset = DEFAULT_RULESET) -> ImpactResult:
    """Return a JSON-ready explanation using exact ratios for threshold decisions."""
    critical = {key: critical_result(key, getattr(inputs.critical, key)) for key in CRITICAL_RULES}
    thresholds = {
        "affected_customers": count_customers(inputs.customer, rules),
        "financial_exposure": financial_exposure(inputs.financial, rules),
        "absolute_failure_rate": absolute_failure(inputs, rules),
        "historical_deterioration": historical_deterioration(inputs, rules),
    }
    outcomes = critical | thresholds
    hits = [key for key, result in outcomes.items() if result["status"] == "matched"]
    gaps = [
        key
        for key, result in outcomes.items()
        if result["status"] in {"unknown", "insufficient_data"}
    ]
    if hits:
        classification = "high_impact"
        rationale = f"Matched impact rules: {', '.join(hits)}."
    elif gaps:
        classification = "needs_assessment"
        rationale = f"Impact remains unresolved: {', '.join(gaps)}."
    else:
        classification = "routine"
        rationale = "All impact rules were evaluated and none matched."

    config = {
        key: canonical_decimal(value) if isinstance(value, Decimal) else value
        for key, value in rules.model_dump().items()
    } | {
        "qualification_policy_version": QUALIFICATION_POLICY_VERSION,
        "qualification_policy": {
            "critical_rules": dict(CRITICAL_RULES),
            "qualifying_facts": {key: sorted(facts) for key, facts in QUALIFYING_FACTS.items()},
            "corroboration_required": sorted(CORROBORATION_REQUIRED),
            "minimum_corroborating_sources": MIN_CORROBORATING_SOURCES,
            "evidence_sources": dict(EVIDENCE_SOURCES),
            "evidence_pointer": EVIDENCE_POINTER,
            "frozen_duplicate_case": FROZEN_DUPLICATE_CASE,
            "frozen_duplicate_evidence": {
                key: [record_id, digest, sorted(pointers)]
                for key, (record_id, digest, pointers) in FROZEN_DUPLICATE_EVIDENCE.items()
            },
        },
    }
    return ImpactResult(
        ruleset_version=f"{rules.version}:{canonical_digest(config)}",
        system_classification=classification,
        trigger_hits=hits,
        threshold_results={
            **thresholds,
            "critical_risks": critical,
            "classification_rationale": rationale,
            "input_quality": "insufficient_data" if gaps else "sufficient",
            "unresolved_rules": gaps,
            "ruleset": config,
        },
    )


def evidence_details(value: EvidenceBasis | None) -> dict:
    if value is None:
        return {"evidence": []}
    return value.model_dump(mode="json")


def critical_result(key: str, signal: CriticalSignal | None) -> dict:
    result = {"qualifier": CRITICAL_RULES[key], **evidence_details(signal)}
    if signal is None:
        return result | {"status": "unknown", "reason": "critical_risk_evidence_missing"}
    result["signal_status"] = signal.status
    if signal.status == "ruled_out":
        return result | {"status": "not_matched"}
    if signal.status in {"weak", "conflicting"}:
        return result | {"status": "insufficient_data", "reason": signal.status}
    if signal.supporting_fact not in QUALIFYING_FACTS[key]:
        return result | {"status": "insufficient_data", "reason": "qualifying_evidence_missing"}
    # For uncertainty, the serious consequence itself must be corroborated.
    requires_corroboration = (
        signal.status == "corroborated" or signal.supporting_fact in CORROBORATION_REQUIRED
    )
    if (
        requires_corroboration
        and len({ref.source_key for ref in signal.evidence}) < MIN_CORROBORATING_SOURCES
    ):
        return result | {"status": "insufficient_data", "reason": "independent_sources_required"}
    return result | {"status": "matched"}


def count_customers(customer: CustomerImpact | None, rules: ImpactRuleset) -> dict:
    result = evidence_details(customer) | {"minimum": rules.customer_threshold}
    if customer is not None and customer.quality != "reliable":
        return result | {"status": "insufficient_data", "reason": customer.quality}
    if customer is None or customer.distinct_affected_customers is None:
        return result | {
            "status": "unknown",
            "distinct_affected_customers": None,
            "reason": "distinct_customer_count_missing",
        }
    return result | outcome(customer.distinct_affected_customers >= rules.customer_threshold)


def financial_exposure(financial: FinancialImpact | None, rules: ImpactRuleset) -> dict:
    result = evidence_details(financial) | {"minimum_usd": str(rules.exposure_threshold_usd)}
    if financial is not None and financial.quality != "reliable":
        return result | {"status": "insufficient_data", "reason": financial.quality}
    if financial is None or financial.estimated_exposure_usd is None:
        return result | {
            "status": "unknown",
            "estimated_exposure_usd": None,
            "reason": "usd_exposure_estimate_missing",
        }
    return result | outcome(financial.estimated_exposure_usd >= rules.exposure_threshold_usd)


def outcome(matched: bool) -> dict:
    return {"status": "matched" if matched else "not_matched"}


def window_failure(window: PaymentWindow | None, minimum_attempts: int, minutes: int) -> str | None:
    if window is None:
        return "current_window_missing"
    if window.end.astimezone(UTC) - window.start.astimezone(UTC) != timedelta(minutes=minutes):
        return f"window_is_not_{minutes}_minutes"
    if window.quality != "reliable":
        return window.quality
    if window.eligibility_definition is None:
        return "eligibility_definition_missing"
    if window.eligible_attempts < minimum_attempts:
        return "insufficient_eligible_attempts"
    return None


def window_details(window: PaymentInterval | None) -> dict:
    details = evidence_details(window)
    if window:
        details["start"] = window.start.astimezone(UTC).isoformat()
        details["end"] = window.end.astimezone(UTC).isoformat()
    return details


def absolute_failure(inputs: ImpactInputs, rules: ImpactRuleset) -> dict:
    current = inputs.current
    result = {
        "current": window_details(current),
        "minimum_rate": str(rules.failure_rate),
        "minimum_eligible_attempts": rules.minimum_attempts,
    }
    if inputs.current_window_ambiguous:
        return result | {"status": "insufficient_data", "reason": "ambiguous_current_window"}
    if reason := window_failure(current, rules.minimum_attempts, rules.window_minutes):
        return result | {"status": "insufficient_data", "reason": reason}
    rate = Fraction(current.failed_attempts, current.eligible_attempts)
    return result | outcome(rate >= Fraction(rules.failure_rate))


def reporting_zone(name: str | None) -> ZoneInfo | None:
    if name:
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return None


def local_time(value: datetime, zone: ZoneInfo) -> datetime | None:
    try:
        return value.astimezone(zone).replace(tzinfo=None)
    except OverflowError:
        return None


def intervals_overlap(first: PaymentInterval, second: PaymentInterval) -> bool:
    return first.start.astimezone(UTC) < second.end.astimezone(UTC) and second.start.astimezone(
        UTC
    ) < first.end.astimezone(UTC)


def historical_deterioration(inputs: ImpactInputs, rules: ImpactRuleset) -> dict:
    current = inputs.current
    result = {
        "current": window_details(current),
        "reporting_timezone": inputs.reporting_timezone,
        "minimum_multiplier": str(rules.baseline_multiplier),
        "minimum_rate_increase": str(rules.baseline_increase),
        "minimum_eligible_attempts": rules.baseline_minimum_attempts,
        "minimum_qualifying_windows": rules.baseline_required_windows,
        "lookback_weeks": rules.baseline_lookback_weeks,
    }
    if inputs.current_window_ambiguous:
        return result | {"status": "insufficient_data", "reason": "ambiguous_current_window"}
    if reason := window_failure(current, rules.baseline_minimum_attempts, rules.window_minutes):
        return result | {"status": "insufficient_data", "reason": reason}
    if current.provider is None or current.region is None:
        return result | {"status": "insufficient_data", "reason": "provider_or_region_missing"}
    if (zone := reporting_zone(inputs.reporting_timezone)) is None:
        return result | {"status": "insufficient_data", "reason": "reporting_timezone_unavailable"}

    # Match local clock time across DST shifts while enforcing 15 elapsed minutes in UTC.
    start, end = local_time(current.start, zone), local_time(current.end, zone)
    if start is None or end is None:
        return result | {
            "status": "insufficient_data",
            "reason": "current_local_period_out_of_range",
        }
    slots = {weeks * WEEK: weeks for weeks in range(1, rules.baseline_lookback_weeks + 1)}
    history = sorted(inputs.historical, key=lambda w: canonical_digest(window_details(w)))
    scope = (current.provider, current.region)
    slot_counts = Counter(
        local_time(w.start, zone) for w in history if (w.provider, w.region) == scope
    )
    used, windows = [], []
    for index, window in enumerate(history):
        details = window_details(window)
        local_start = local_time(window.start, zone)
        local_end = local_time(window.end, zone)
        weeks_ago = slots.get(start - local_start) if local_start is not None else None
        has_counts = isinstance(window, PaymentWindow)
        if (window.provider, window.region) != scope or (
            has_counts and window.eligibility_definition != current.eligibility_definition
        ):
            reason = "incomparable_scope_or_eligibility"
        elif weeks_ago is None or local_end is None or end - local_end != weeks_ago * WEEK:
            reason = "unmatched_local_period"
        elif (has_counts and window.known_incident) or intervals_overlap(window, current):
            reason = "known_incident"
        elif slot_counts[local_start] > 1 or any(
            j != index
            and (other.provider, other.region) == scope
            and intervals_overlap(window, other)
            for j, other in enumerate(history)
        ):
            reason = "duplicate_or_overlapping_window"
        # Retained observations must declare the current provider-region's reporting timezone.
        elif window.source_record_id is not None and window.reporting_timezone != zone.key:
            reason = "inconsistent_historical_reporting_timezone"
        elif isinstance(window, PaymentWindow):
            reason = window_failure(window, rules.baseline_minimum_attempts, rules.window_minutes)
            if reason is None:
                used.append(window)
        else:
            reason = "invalid_window_data"
        windows.append(details | {"weeks_ago": weeks_ago, "excluded_because": reason})

    failures = sum(w.failed_attempts for w in used)
    attempts = sum(w.eligible_attempts for w in used)
    result |= {
        "windows": windows,
        "qualifying_windows": len(used),
    }
    if len(used) < rules.baseline_required_windows:
        return result | {"status": "insufficient_data", "reason": "too_few_qualifying_windows"}

    baseline = Fraction(failures, attempts)
    rate = Fraction(current.failed_attempts, current.eligible_attempts)
    relative = rate > 0 and rate >= Fraction(rules.baseline_multiplier) * baseline
    increase = rate - baseline >= Fraction(rules.baseline_increase)
    return result | {
        **outcome(relative and increase),
        "baseline_failed_attempts": failures,
        "baseline_eligible_attempts": attempts,
        "relative_threshold_met": relative,
        "percentage_point_threshold_met": increase,
    }
