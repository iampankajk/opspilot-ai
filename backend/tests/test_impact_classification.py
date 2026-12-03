import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.impact_classification import (
    QUALIFYING_FACTS,
    CriticalSignal,
    CriticalSignals,
    CustomerImpact,
    EvidenceRef,
    FinancialImpact,
    ImpactInputs,
    ImpactRuleset,
    PaymentWindow,
    assess_impact,
)

METRICS = EvidenceRef(citation_id=UUID(int=1), source_key="metrics")
STRIPE = EvidenceRef(citation_id=UUID(int=2), source_key="stripe")
ZENDESK = EvidenceRef(citation_id=UUID(int=3), source_key="zendesk")
AS_OF = datetime(2026, 3, 18, 14, 7, tzinfo=UTC)


def window(failed=8, attempts=100, **changes):
    return PaymentWindow.model_validate(
        {
            "start": AS_OF - timedelta(minutes=15),
            "end": AS_OF,
            "eligible_attempts": attempts,
            "failed_attempts": failed,
            "provider": "stripe",
            "region": "NA",
            "eligibility_definition": "terminal-payment-attempt-v1",
            "quality": "reliable",
            "known_incident": False,
            "rationale": "Deterministic aggregate fixture",
            "evidence": (METRICS,),
        }
        | changes
    )


def history_window(week, failed=2, attempts=100, **changes):
    shift = timedelta(weeks=week)
    return window(
        failed,
        attempts,
        **({"start": AS_OF - shift - timedelta(minutes=15), "end": AS_OF - shift} | changes),
    )


def evaluate_baseline(current=None, history=None, timezone="UTC", rules=None):
    inputs = ImpactInputs(
        current=current or window(),
        historical=history if history is not None else tuple(history_window(i) for i in (1, 2, 3)),
        reporting_timezone=timezone,
    )
    return assess_impact(inputs, **({"rules": rules} if rules else {})).threshold_results[
        "historical_deterioration"
    ]


@pytest.mark.parametrize(
    ("count", "status"), [(0, "not_matched"), (99, "not_matched"), (100, "matched")]
)
def test_distinct_customer_boundary(count, status):
    inputs = ImpactInputs(
        customer=CustomerImpact(
            distinct_affected_customers=count,
            quality="reliable",
            evidence=(ZENDESK,),
            rationale="Distinct identifier count",
        )
    )
    assert assess_impact(inputs).threshold_results["affected_customers"]["status"] == status


@pytest.mark.parametrize(("exposure", "status"), [("9999.99", "not_matched"), ("10000", "matched")])
def test_estimated_exposure_boundary_and_separate_confirmed_loss(exposure, status):
    financial = FinancialImpact(
        estimated_exposure_usd=exposure,
        confirmed_loss_usd="12.25",
        quality="reliable",
        evidence=(STRIPE,),
        rationale="USD total from deduplicated ledger entries",
    )
    result = assess_impact(ImpactInputs(financial=financial)).threshold_results[
        "financial_exposure"
    ]
    assert result["status"] == status
    assert result["confirmed_loss_usd"] == "12.25"


@pytest.mark.parametrize(
    ("failed", "attempts", "status"),
    [
        (0, 0, "insufficient_data"),
        (20, 99, "insufficient_data"),
        (199, 1000, "not_matched"),
        (20, 100, "matched"),
    ],
)
def test_absolute_failure_boundary(failed, attempts, status):
    assessment = assess_impact(ImpactInputs(current=window(failed, attempts, known_incident=True)))
    assert assessment.threshold_results["absolute_failure_rate"]["status"] == status
    assert (assessment.system_classification == "high_impact") == (status == "matched")


@pytest.mark.parametrize(
    ("key", "fact"), [(key, f) for key, facts in QUALIFYING_FACTS.items() for f in sorted(facts)]
)
def test_qualified_critical_triggers_override_missing_data(key, fact):
    signal = CriticalSignal(
        status="corroborated",
        rationale="Independent structured evidence supports the risk",
        supporting_fact=fact,
        evidence=(METRICS, STRIPE),
    )
    assessment = assess_impact(ImpactInputs(critical=CriticalSignals(**{key: signal})))
    assert assessment.trigger_hits == [key]
    assert assessment.system_classification == "high_impact"
    assert assessment.high_impact_origin
    assert assessment.threshold_results["input_quality"] == "insufficient_data"


@pytest.mark.parametrize(
    ("status", "fact", "reason"),
    [
        ("weak", None, "weak"),
        ("conflicting", None, "conflicting"),
        ("confirmed", "core_payment_function_materially_disrupted", "qualifying_evidence_missing"),
        ("corroborated", "distinct_captures_or_posted_charges", "independent_sources_required"),
        (
            "confirmed",
            "correlated_duplicate_report_and_capture_activity",
            "independent_sources_required",
        ),
    ],
)
def test_duplicate_attempts_and_weak_or_conflicting_signals_do_not_escalate(status, fact, reason):
    signal = CriticalSignal(
        status=status,
        supporting_fact=fact,
        rationale="Repeated attempts and a single source",
        evidence=(STRIPE, STRIPE.model_copy(update={"citation_id": UUID(int=4)})),
    )
    critical = CriticalSignals(duplicate_charge_or_capture=signal)
    result = assess_impact(ImpactInputs(critical=critical))
    assert result.system_classification == "needs_assessment"
    assert (
        result.threshold_results["critical_risks"]["duplicate_charge_or_capture"]["reason"]
        == reason
    )


def test_unknown_missing_and_conflicting_inputs_are_explicit():
    financial = FinancialImpact(
        confirmed_loss_usd="20000",
        quality="reliable",
        evidence=(STRIPE,),
        rationale="Recorded loss with no estimate of total exposure",
    )
    result = assess_impact(ImpactInputs(financial=financial))
    assert result.system_classification == "needs_assessment"
    assert result.trigger_hits == []
    assert result.threshold_results["affected_customers"]["distinct_affected_customers"] is None
    assert result.threshold_results["financial_exposure"]["estimated_exposure_usd"] is None
    assert result.threshold_results["financial_exposure"]["status"] == "unknown"
    assert (
        result.threshold_results["historical_deterioration"]["reason"] == "current_window_missing"
    )
    customer = CustomerImpact(
        distinct_affected_customers=100,
        quality="conflicting",
        evidence=(ZENDESK,),
        rationale="Sources disagree about the count",
    )
    assert not assess_impact(ImpactInputs(customer=customer)).trigger_hits


def test_all_rules_evaluated_below_threshold_give_routine():
    negative = CriticalSignal(status="ruled_out", rationale="Scoped review", evidence=(STRIPE,))
    result = assess_impact(
        ImpactInputs(
            critical=CriticalSignals(**dict.fromkeys(QUALIFYING_FACTS, negative)),
            customer=CustomerImpact(
                distinct_affected_customers=0,
                quality="reliable",
                rationale="Distinct customer audit",
                evidence=(ZENDESK,),
            ),
            financial=FinancialImpact(
                estimated_exposure_usd=0, quality="reliable", rationale="Ledger", evidence=(STRIPE,)
            ),
            current=window(2),
            historical=tuple(history_window(i) for i in (1, 2, 3)),
            reporting_timezone="UTC",
        )
    )
    assert result.system_classification == "routine"
    assert result.threshold_results["input_quality"] == "sufficient"


@pytest.mark.parametrize(
    ("failed", "historical_failed", "historical_attempts", "relative", "increase"),
    [
        (8, 2, 100, True, True),
        (5, 0, 100, True, True),
        (4, 0, 100, True, False),
        (0, 0, 100, False, False),
        (9, 3, 100, True, True),
        (8, 3, 100, False, True),
        (6, 2, 100, True, False),
        (8, 3, 120, True, True),  # Exact +5pp is asserted separately below.
    ],
)
def test_baseline_requires_both_relative_and_percentage_point_rules(
    failed, historical_failed, historical_attempts, relative, increase
):
    history = tuple(history_window(i, historical_failed, historical_attempts) for i in (1, 2, 3))
    result = evaluate_baseline(window(failed), history)
    assert result["relative_threshold_met"] is relative
    assert result["percentage_point_threshold_met"] is increase
    assert (result["status"] == "matched") is (relative and increase)


def test_baseline_volume_weighting_exact_boundaries_and_history_order_independence():
    history = (history_window(1, 3), history_window(2, 3), history_window(3, 4, 200))
    inputs = ImpactInputs(current=window(75, 1000), historical=history, reporting_timezone="UTC")
    assessment = assess_impact(inputs)
    result = assessment.threshold_results["historical_deterioration"]
    assert assessment.trigger_hits == ["historical_deterioration"]
    assert result["baseline_failed_attempts"] == 10
    assert result["baseline_eligible_attempts"] == 400
    assert result["relative_threshold_met"] and result["percentage_point_threshold_met"]
    assert assessment == assess_impact(inputs.model_copy(update={"historical": history[::-1]}))


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"known_incident": True}, "known_incident"),
        ({"quality": "incomplete"}, "incomplete"),
        ({"quality": "delayed"}, "delayed"),
        ({"quality": "misattributed"}, "misattributed"),
        ({"quality": "unreliable"}, "unreliable"),
        ({"provider": "other"}, "incomparable_scope_or_eligibility"),
        ({"region": "other"}, "incomparable_scope_or_eligibility"),
        ({"eligibility_definition": "other"}, "incomparable_scope_or_eligibility"),
        ({"start": AS_OF - timedelta(weeks=1, minutes=16)}, "unmatched_local_period"),
        ({"eligible_attempts": 99}, "insufficient_eligible_attempts"),
    ],
)
def test_excluded_history_does_not_block_independent_absolute_rule(changes, reason):
    history = (history_window(1, **changes), history_window(2), history_window(3))
    inputs = ImpactInputs(current=window(20), historical=history, reporting_timezone="UTC")
    assessment = assess_impact(inputs)
    result = assessment.threshold_results["historical_deterioration"]
    assert result["status"] == "insufficient_data"
    assert result["qualifying_windows"] == 2
    assert reason in {row["excluded_because"] for row in result["windows"]}
    assert assessment.trigger_hits == ["absolute_failure_rate"]


def test_duplicate_and_overlapping_history_cannot_inflate_qualifying_weeks():
    one = history_window(1)
    two = history_window(2)
    overlap = history_window(
        2, start=two.start + timedelta(minutes=1), end=two.end + timedelta(minutes=1)
    )
    result = evaluate_baseline(
        history=(one, one, two, overlap, history_window(3), history_window(5))
    )
    assert result["qualifying_windows"] == 1
    reasons = [row["excluded_because"] for row in result["windows"]]
    assert reasons.count("duplicate_or_overlapping_window") == 3
    assert reasons.count("unmatched_local_period") == 2


def test_history_uses_provider_region_local_time_across_dst():
    history = [history_window(week) for week in (1, 2, 3)]
    # March 4 and February 25 use EST. The current period is in EDT.
    for index in (1, 2):
        row = history[index]
        history[index] = row.model_copy(
            update={"start": row.start + timedelta(hours=1), "end": row.end + timedelta(hours=1)}
        )
    assert evaluate_baseline(history=history, timezone="America/New_York")["status"] == "matched"
    assert evaluate_baseline(history=history, timezone="UTC")["qualifying_windows"] == 1


def test_configuration_and_scope_are_explicit():
    inputs = ImpactInputs(current=window(20, provider=None))
    default = assess_impact(inputs)
    custom = assess_impact(inputs, ImpactRuleset(failure_rate=Decimal("0.21")))
    assert default.trigger_hits == ["absolute_failure_rate"]
    assert custom.trigger_hits == []
    assert default.ruleset_version != custom.ruleset_version
    assert custom.threshold_results["ruleset"]["failure_rate"] == "0.21"
    assert (
        default.threshold_results["historical_deterioration"]["reason"]
        == "provider_or_region_missing"
    )
    assert evaluate_baseline(timezone="Invalid/Zone")["reason"] == "reporting_timezone_unavailable"
    assert (
        evaluate_baseline(current=window(attempts=99))["reason"] == "insufficient_eligible_attempts"
    )
    inputs = ImpactInputs(current=window(20, 99))
    changed_absolute_minimum = assess_impact(inputs, ImpactRuleset(minimum_attempts=99))
    assert changed_absolute_minimum.trigger_hits == ["absolute_failure_rate"]
    assert (
        changed_absolute_minimum.threshold_results["historical_deterioration"]["reason"]
        == "insufficient_eligible_attempts"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"eligible_attempts": True},
        {"failed_attempts": -1},
        {"failed_attempts": 101},
        {"end": AS_OF.replace(tzinfo=None)},
        {"start": AS_OF},
    ],
)
def test_malformed_window_inputs_are_rejected(changes):
    with pytest.raises(ValidationError):
        window(**changes)


def test_frozen_fixture_retains_missing_telemetry_and_supports_suspected_duplicate():
    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "synthetic-payments-v0.1.json").read_text()
    )
    records = {record["record_id"]: record["payload"] for record in fixture["records"]}
    metrics = records["SYN-GRAF-METRIC-001"]
    assert metrics["Unique-customer counts"] == "Not constructed"
    assert "62 failures / 500 attempts" in metrics["Aggregate calculation"]
    current = window(
        62,
        500,
        provider=None,
        region=metrics["Region"],
        eligibility_definition=None,
        start="2026-10-20T02:25Z",
        end="2026-10-20T02:30Z",
        rationale=metrics["Aggregate calculation"],
        quality="incomplete",
    )
    result = assess_impact(ImpactInputs(current=current))
    assert result.system_classification == "needs_assessment"
    for key in ("absolute_failure_rate", "historical_deterioration"):
        assert result.threshold_results[key]["reason"] == "window_is_not_15_minutes"

    complaint = records["SYN-ZD-TICKET-002"]
    lifecycle = records["SYN-STRIPE-DUP-001"]
    assert complaint["Reported issue"] == "Customer reports seeing two charges for one purchase"
    assert "one capture reference" in lifecycle["Returned lifecycle events"]
    assert lifecycle["Settlement/bank posting evidence"] == "Not constructed"
    signal = CriticalSignal(
        status="corroborated",
        supporting_fact="correlated_duplicate_report_and_capture_activity",
        rationale="Correlated complaint and provider capture activity support suspicion; "
        "the scoped extract shows one capture and bank posting is unknown.",
        evidence=(ZENDESK, STRIPE),
    )
    result = assess_impact(
        ImpactInputs(critical=CriticalSignals(duplicate_charge_or_capture=signal))
    )
    assert result.trigger_hits == ["duplicate_charge_or_capture"]
    assert (
        result.threshold_results["critical_risks"][result.trigger_hits[0]]["signal_status"]
        == "corroborated"
    )


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("version", "impact-v2"),
        ("customer_threshold", 101),
        ("exposure_threshold_usd", Decimal("10001")),
        ("remediation_materiality_usd", Decimal("101")),
        ("failure_rate", Decimal("0.21")),
        ("minimum_attempts", 101),
        ("baseline_minimum_attempts", 101),
        ("baseline_multiplier", Decimal("4")),
        ("baseline_increase", Decimal("0.06")),
        ("window_minutes", 16),
        ("baseline_lookback_weeks", 5),
        ("baseline_required_windows", 4),
    ],
)
def test_ruleset_identity_changes_for_every_configurable_parameter(parameter, value):
    inputs = ImpactInputs()
    default = assess_impact(inputs, ImpactRuleset())
    assert default.ruleset_version == assess_impact(inputs, ImpactRuleset()).ruleset_version
    assert (
        default.ruleset_version
        != assess_impact(inputs, ImpactRuleset(**{parameter: value})).ruleset_version
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("QUALIFICATION_POLICY_VERSION", "retained-evidence-test-revision"),
        ("EVIDENCE_POINTER", "/payload/impact_evidence_v2"),
        ("MIN_CORROBORATING_SOURCES", 3),
        ("CORROBORATION_REQUIRED", frozenset()),
        ("EVIDENCE_SOURCES", {}),
        ("FROZEN_DUPLICATE_CASE", "other-case"),
        ("FROZEN_DUPLICATE_EVIDENCE", {}),
        ("QUALIFYING_FACTS", {}),
    ],
)
def test_ruleset_identity_changes_with_qualification_policy(monkeypatch, field, value):
    from app import impact_classification

    default = assess_impact(ImpactInputs())
    monkeypatch.setattr(impact_classification, field, value)
    changed = assess_impact(ImpactInputs())
    assert changed.ruleset_version != default.ruleset_version
    assert changed.ruleset_version == assess_impact(ImpactInputs()).ruleset_version


def test_ruleset_identity_ignores_decimal_representation():
    default = assess_impact(ImpactInputs())
    equivalent = assess_impact(
        ImpactInputs(),
        ImpactRuleset(failure_rate=Decimal("0.2"), exposure_threshold_usd=Decimal("1e4")),
    )
    assert default.ruleset_version == equivalent.ruleset_version
