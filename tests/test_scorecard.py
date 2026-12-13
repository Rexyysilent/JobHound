"""Measured funnels from synthetic discovery, not inferred operator outcomes."""
from datetime import date, timedelta
import json

import pytest

from jobhound import cli
from jobhound.config import CONFIG
from jobhound.store import Store
from jobhound.v41.engine import evaluate_raw, recount_result
from jobhound.v41.models import ActionBand
from test_v6_continuity import NOW, raw
from test_v6_delivery_recovery import release


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "score.sqlite")
    legacy = Store()
    yield legacy
    legacy.close()


def jobs():
    records = [raw("Pay USD 20 per hour.", identity=str(i)) for i in range(3)]
    for index, row in enumerate(records):
        row["raw"]["_company"] = f"Example Team {index}"
        row["raw"]["jobUrl"] = f"https://jobs.ashbyhq.com/team{index}/opening"
    result = evaluate_raw(records, as_of=NOW)
    assert len(result.evaluated) == 3
    for index, row in enumerate(result.evaluated):
        band = ActionBand.PRIMARY if index == 1 else ActionBand.VERIFY
        row.decision.action_band = band
        row.decision.next_action = "apply" if index == 1 else "verify"
        row.decision.terminal_reason = "surface_" + band.value
        row.decision.lifecycle = "active"
    recount_result(result)
    return result


def synthetic():
    result = jobs()
    a, b, c = result.evaluated
    a.assessment.role_families = ["review", "writing", "review"]
    b.assessment.role_families = ["writing"]
    c.assessment.role_families = ["review"]
    c.decision.action_band = ActionBand.REJECT
    c.decision.terminal_reason = "reject_location"
    # One more raw observation, merged with a; an enrichment is not a fresh lead.
    extra = a.canonical.observations[0].model_copy(update={"observation_id": "copy"})
    enriched = extra.model_copy(update={"observation_id": "detail", "origin": "hydration",
                                       "source": "detail", "parent_observation_ids": ["copy"]})
    a.canonical.observations.extend([extra, enriched])
    a.canonical.field_sources["url"] = "detail"
    broken = extra.model_copy(update={"observation_id": "broken", "source": "other",
                                     "job": None, "normalization_error": "missing title"})
    result.observations.extend([extra, enriched, broken])
    result.normalization_failures.append(broken)
    result.counts["raw_observations"] = 5
    recount_result(result)
    assert result.accounting_ok
    return result


def test_run_persists_source_reasons_and_subsequent_labels_do_not_inflate_rates(db):
    from jobhound.card_feedback import Card, CardFeedback
    from jobhound.scorecard import account_run, summarize, render
    result = synthetic()
    run_id = result.metadata.run_id
    a, b = result.evaluated[:2]
    day = date(2026, 2, 8)
    cards = [Card.from_item(row) for row in (a, b)]
    feedback = CardFeedback(db)
    file_id = feedback.show(run_id, day, cards)
    account_run(db, result, cards, day)
    meta = json.loads(db.get_meta(f"scorecard:{day}:{run_id}"))
    row = meta["sources"]["ashby"]
    assert (row["raw"], row["canonical"], row["surface_primary"], row["surface_verify"],
            row["reject_location"], row["displayed"]) == (4, 3, 1, 1, 1, 2)
    assert meta["sources"]["other"]["normalization_failures"] == 1
    assert "detail" not in meta["sources"]
    assert all("reject_" + reason in row for reason in (
        "scam source_quality location language credentials seniority pay trust role low_evidence".split()
    ))
    feedback.label(file_id, "a1 a1 s2 n2:pay r1 i1 p1:50")
    # Frozen email has a different card order. No second display or application.
    mail = feedback.show(run_id, day, cards[::-1], envelope_id="env", channel="email",
                         message_id="<fold@example.org>")
    feedback.label(mail, "a2", origin="reply")
    summary = summarize(db, days=7, end=day)
    assert [summary["total"][key] for key in
            ("raw", "surfaced", "displayed", "acted", "reply", "paid")] == [5, 2, 2, 1, 1, 1]
    assert summary["sources"]["ashby"]["acted"] == 1
    assert [summary["lanes"]["review"][key] for key in ("raw", "surfaced", "displayed", "acted")] == [3, 1, 1, 1]
    assert summary["lanes"]["writing"]["displayed"] == 2
    assert summary["lanes"]["writing"]["acted"] == 1
    report = render(db, days=7, end=day)
    assert "50.0%" in report and "25.00" in report and "location=1" in report
    assert "review" in report and "writing" in report and "pay=1" in report
    assert "https:" not in report and "Example Team" not in report


def test_calendar_cutoffs_and_no_fake_denominators_for_backfill_or_empty_rows(db, capsys):
    from jobhound.card_feedback import Card, CardFeedback
    from jobhound.scorecard import summarize
    end = date.today()
    feedback = CardFeedback(db)
    for offset in [-7, -6, 0, 1]:
        key = feedback.show(f"old{offset}", end + timedelta(days=offset),
                            [Card(str(offset), "https://example.org/o")], channel="backfill")
        feedback.label(key, "s1" if offset == 0 else "a1")
    summary = summarize(db, days=7, end=end)
    assert summary["total"]["displayed"] == 2 and summary["total"]["acted"] == 1
    cli.main(["report", "scorecard", "--days", "7"])
    text = capsys.readouterr().out
    assert "50.0%" in text and "n/a" in text and "unknown" in text
    with pytest.raises(SystemExit):
        cli.main(["report", "scorecard", "--days", "0"])


def test_late_conversion_is_visible_this_week_without_borrowing_old_displays(db):
    from jobhound.card_feedback import Card, CardFeedback
    from jobhound.scorecard import render, summarize
    feedback = CardFeedback(db)
    end = date.today()
    key = feedback.show("earlier", end - timedelta(days=20),
                        [Card("one", "https://example.org/one", "board", ("writing",))])
    feedback.label(key, "a1 r1 i1 p1:40")
    assert summarize(db, days=7, end=end)["total"]["displayed"] == 0
    text = render(db, days=7, end=end)
    assert "Recorded in window (any digest): acted=1 reply=1 paid=1" in text
    assert "board" in text and "writing" in text
    assert "100.0%" not in text


def test_incomplete_history_and_non_application_signals_do_not_invent_a_rate(db):
    from jobhound.card_feedback import Card, CardFeedback
    from jobhound.scorecard import render, summarize
    day = date(2026, 2, 8)
    assert "No measured digests" in render(db, end=day)
    feedback = CardFeedback(db)
    digest_id = feedback.show("outside-history", day, [Card("one", "https://example.org/o")])
    feedback.label(digest_id, "s1 d1 n1 r1 i1 p1")
    counts = summarize(db, days=7, end=day)["total"]
    assert (counts["acted"], counts["reply"], counts["paid"]) == (0, 1, 1)
    assert "act 0.0% | per 100 raw n/a" in render(db, end=day)


def test_sunday_appendix_is_opt_in_and_uses_completed_days(db, monkeypatch):
    from jobhound.scorecard import weekly
    sunday = date(2026, 2, 8)
    assert not weekly(db, sunday)
    monkeypatch.setattr(CONFIG.scorecard, "weekly_in_digest", True)
    assert not weekly(db, sunday + timedelta(days=1))
    text = weekly(db, sunday)
    assert "Scorecard" in text and "2026-02-01" in text and "2026-02-07" in text
    assert "n/a" in text and "100.0%" not in text
