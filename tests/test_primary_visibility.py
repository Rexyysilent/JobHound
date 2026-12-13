"""A high-scoring decision and a new delivery are different measurements."""
from datetime import timedelta

from jobhound.v41.digest import build_digest
from jobhound.v41.engine import evaluate_observations
from jobhound.v41.models import SourceKind
from test_v55_action_policy import NOW, observation
from test_v6_delivery_recovery import EMAIL, TELEGRAM, finish, release, stage, start, store


def cohort(day, *, pay="USD 10 per working hour"):
    first, second = observation("alpha"), observation("beta")
    first.job.pay_raw = pay
    parked = observation("old", source_kind=SourceKind.AGGREGATOR_UNRESOLVED,
                         content_state="snippet_only", vacancy_state="unknown")
    parked.job.posted_at = NOW - timedelta(days=180)
    return evaluate_observations([first, second, parked], as_of=NOW + timedelta(hours=day))


def present(store, result):
    selected = store.annotate_transitions(result)
    digest = build_digest(result, items=selected)
    assert result.accounting_ok and digest.accounting_ok
    return digest


def test_two_primaries_and_zero_new_ones_after_acceptance_is_expected(store):
    first = cohort(0)
    shown = present(store, first)
    assert first.counts["surface_primary"] == shown.display_counts["displayed_primary"] == 2
    assert shown.display_counts["suppressed_watch"] == 1
    store.record_run(first)
    store.mark_notified(first.metadata.run_id, shown.displayed, "email", True)

    repeated = cohort(1)
    after = present(store, repeated)
    assert repeated.counts["surface_primary"] == 2
    assert after.display_counts["displayed_primary"] == 0
    assert after.display_counts["suppressed_by_notification_policy"] == 2
    assert after.display_counts["suppressed_watch"] == 1
    assert build_digest(repeated, include_all=True).display_counts["displayed_primary"] == 2

    changed = present(store, cohort(2, pay="USD 20 per working hour"))
    assert changed.display_counts["displayed_primary"] == 1
    assert changed.displayed[0].decision.notification_transition == "material_change"
    assert changed.displayed[0].job.url.endswith("/alpha")


def test_failure_and_caps_are_not_delivery_receipts(store):
    first = cohort(0)
    capped = build_digest(first, items=store.annotate_transitions(first), top_n=1)
    assert capped.display_counts["hidden_digest_cap"] == 1
    store.record_run(first)
    store.mark_notified(first.metadata.run_id, capped.displayed, "email", False)
    assert present(store, cohort(1)).display_counts["displayed_primary"] == 2
    store.mark_notified(first.metadata.run_id, capped.displayed, "email", True)
    later = present(store, cohort(2))
    assert len(later.displayed) == 1 and later.displayed[0].job.url != capped.displayed[0].job.url


def test_durable_destination_decisions_are_separate_from_daily_presentation(store):
    first = cohort(0)
    assert stage(store, first)["destinations"][0]["counts"]["selected_cards"] == 2
    for _ in range(2):
        finish(store, start(store))
    repeated = cohort(1)
    assert present(store, repeated).display_counts["displayed_primary"] == 0
    email, telegram = stage(store, repeated, targets=(EMAIL, TELEGRAM))["destinations"]
    assert email["cards"]["already_recorded"] == 2 and not email["cards"]["selected"]
    assert telegram["cards"]["selected"] == 2 and not telegram["cards"]["already_recorded"]
