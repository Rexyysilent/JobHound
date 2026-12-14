"""Only earlier *displayed* cards or exact configured join pages are routed."""
from datetime import timedelta

import pytest
from pydantic import ValidationError

from jobhound import cli, join
from jobhound.config import CONFIG, Config
from jobhound.delivery_transport import DigestTransport
from jobhound.v41 import digest, engine
from test_v6_continuity import NOW, raw
from test_v6_delivery_recovery import store, release, EMAIL, TELEGRAM, stage, start, finish

TITLE = "Bengali AI Response Evaluator"
PAGE = "https://example.invalid/signup/prolific"
OLD = "https://jobs.ashbyhq.com/example/old"


def enable(monkeypatch, threshold=2):
    value = Config(evergreen_routing={"enabled": True, "min_prior_digests": threshold})
    monkeypatch.setattr(CONFIG._default, "evergreen_routing", value.evergreen_routing)


def posting(url=OLD, title=TITLE, company="Prolific", pay=10):
    row = raw(f"Pay USD {pay} per hour.", title=title, url=url)
    row["raw"]["_company"] = company
    return row


def batch(day, *rows):
    return engine.evaluate_raw(list(rows) or [posting()], as_of=NOW + timedelta(days=day))


def present(store, result, **kwargs):
    items = store.annotate_transitions(result, **kwargs)
    output = digest.build_digest(result, items=items)
    assert result.accounting_ok and output.accounting_ok
    return output


def delivered(store, day, *, success=True, channels=("email",), **kwargs):
    result = batch(day, posting(pay=10 + day, **kwargs))
    shown = present(store, result)
    assert len(shown.displayed) == 1
    store.record_run(result)
    for channel in channels:
        store.mark_notified(result.metadata.run_id, shown.displayed, channel, success)
    return result


def test_off_by_default_and_threshold_cannot_be_zero(store):
    delivered(store, 0)
    delivered(store, 1)
    for page in (OLD, PAGE):
        shown = present(store, batch(2, posting(page, pay=20)))
        assert len(shown.displayed) == 1 and "routed_to_join" not in shown.display_counts
    with pytest.raises(ValidationError):
        Config(evergreen_routing={"enabled": True, "min_prior_digests": 0})


@pytest.mark.parametrize("release_enabled", [False, True])
def test_exact_join_link_routes_without_history_but_not_a_shared_host(store, monkeypatch, release_enabled):
    monkeypatch.setattr(CONFIG.v55, "enabled", release_enabled)
    enable(monkeypatch)
    for url in (PAGE, PAGE + "/?utm_medium=fixture"):
        result = batch(1, posting(url))
        shown = present(store, result)
        assert not shown.displayed and shown.display_counts["routed_to_join"] == 1
        assert "run.py join show" in shown.text and PAGE not in shown.text
        assert result.evaluated[0].decision.notification_transition == "join:prolific"
        assert not digest.build_digest(result, include_all=True).displayed
    assert present(store, batch(1, posting(PAGE + "?project=42"))).displayed
    assert present(store, batch(1, posting(PAGE + "/project"))).displayed
    assert present(store, batch(1, posting(PAGE, company="Mercor"))).displayed
    assert not present(store, batch(1, posting(PAGE, company="Example"))).displayed


@pytest.mark.parametrize("page,title,company,route", [
    (OLD, TITLE, "Prolific", True),
    (OLD + "?utm_campaign=daily", "Hindi AI Response Evaluator", "Prolific", True),
    (OLD + "-rotated", "BENGALI AI - Response Evaluator!", "Prolific", True),
    (OLD + "-rotated", "New: Bengali AI Response Evaluator (Remote)", "Prolific", True),
    (OLD + "-rotated", "Hiring now: Bengali AI Response Evaluator [Updated posting]", "Prolific", True),
    (OLD + "-rotated", "Hindi AI Response Evaluator", "Prolific", False),
    (OLD + "-rotated", "Project Atlas Bengali AI Response Evaluator", "Prolific", False),
    (OLD, TITLE, "Mercor", False),
])
def test_repeated_card_needs_a_distinct_link_and_a_distinct_project_or_language(
    store, monkeypatch, page, title, company, route
):
    delivered(store, 0)
    delivered(store, 1)
    enable(monkeypatch)
    result = batch(2, posting(page, title, company, 20))
    before = engine.decision_fingerprint(result)
    shown = present(store, result)
    assert shown.display_counts.get("routed_to_join", 0) == int(route)
    assert len(shown.displayed) == int(not route)
    assert engine.decision_fingerprint(result) == before


def test_threshold_counts_distinct_successful_runs_not_channels_or_inferred_displays(store, monkeypatch):
    delivered(store, 0, channels=("email", "telegram", "email"))
    delivered(store, 1, success=False)
    never_shown = batch(2, posting(OLD + "-never"))
    store.record_run(never_shown)
    delivered(store, 10, url=OLD + "-future")
    enable(monkeypatch)
    assert present(store, batch(3, posting(OLD + "-current"))).displayed
    enable(monkeypatch, 1)
    assert not present(store, batch(3, posting(OLD + "-current"))).displayed


def test_title_history_can_span_two_previously_distinct_links(store, monkeypatch):
    delivered(store, 0, url=OLD + "/1")
    delivered(store, 1, url=OLD + "/2")
    enable(monkeypatch)
    assert not present(store, batch(2, posting(OLD + "/3"))).displayed
    enable(monkeypatch, 3)
    assert present(store, batch(2, posting(OLD + "/3"))).displayed


def test_saved_digest_files_never_count_when_receipts_exist(
    store, monkeypatch, tmp_path
):
    """Review fix: dry-run, full-preview and failed-send files are not deliveries."""
    original = delivered(store, 0)
    text = digest.build_digest(original, include_all=True).text
    files = tmp_path / "saved"
    files.mkdir()

    def write(day, body):
        day_stamp = (NOW + timedelta(days=day)).astimezone().strftime("%Y%m%d")
        (files / f"digest_{day_stamp}.md").write_text(body, encoding="utf-8")

    write(0, text)
    write(1, "JobHound V6 digest\nStatus updates\n\n" + text)
    write(2, "JobHound V6 digest\nOther matches (not full cards)\n\n" + text)
    write(4, text)
    write(5, text)
    enable(monkeypatch)
    assert present(store, batch(4, posting(OLD + "/new")), digest_directory=files).displayed
    write(3, text.replace("• APPLY", "• J1 APPLY"))
    after = present(store, batch(4, posting(OLD + "/new")), digest_directory=files)
    assert after.displayed and not after.display_counts.get("routed_to_join")
    # A second real receipt, not a saved file, reaches the threshold.
    delivered(store, 1)
    routed = present(store, batch(4, posting(OLD + "/new")), digest_directory=files)
    assert not routed.displayed and routed.display_counts["routed_to_join"] == 1


def test_do_not_turn_an_active_work_step_or_a_status_into_a_signup(store, monkeypatch):
    enable(monkeypatch)
    work = batch(1, posting(PAGE))
    work.evaluated[0].decision.next_action = "start_allocated_task"
    assert present(store, work).displayed
    inactive = batch(1, posting(PAGE))
    inactive.evaluated[0].decision.lifecycle = "watch"
    shown = present(store, inactive)
    assert not shown.displayed and shown.display_counts["suppressed_watch"] == 1
    assert "routed_to_join" not in shown.display_counts


def test_only_repeat_moves_to_checklist_before_caps_and_not_to_email_overflow(store, monkeypatch):
    delivered(store, 0)
    delivered(store, 1)
    enable(monkeypatch)
    monkeypatch.setattr(CONFIG.v55, "max_per_employer", 1)
    result = batch(2, posting(OLD + "/pool"), posting(OLD + "/project", "Hindi AI Response Evaluator"))
    output = present(store, result)
    assert [r.job.url for r in output.displayed] == [OLD + "/project"]
    ledger = stage(store, result, card_cap=1)["destinations"][0]
    counts = ledger["counts"]
    assert counts["total"] == 2 and counts["routed_to_join"] == counts["selected_cards"] == 1
    assert ledger["cards"]["eligible"] == 1 and not ledger["overflow"]
    assert sum(n for key, n in counts.items() if key != "total") == counts["total"]
    transport = DigestTransport(store.delivery)
    envelope = transport.prepare(EMAIL, ledger["intent_ids"], now=101, summary_run_id=result.metadata.run_id)
    body = transport.inspect(envelope)["body"]
    assert OLD + "/project" in body and OLD + "/pool" not in body
    assert "run.py join show" in body


def test_direct_staging_filters_a_preannotated_page_and_preserves_receipt_idempotency(store, monkeypatch):
    enable(monkeypatch)
    result = batch(0, posting(PAGE), posting(OLD, "Hindi AI Response Evaluator"))
    for item in result.evaluated:
        item.decision.notification_transition = "new"
    first = stage(store, result)
    counts = first["destinations"][0]["counts"]
    assert counts.get("routed_to_join") == counts["selected_cards"] == 1
    assert stage(store, result) == first
    assert len(store.delivery.inspect()) == 1


def test_staged_acceptances_count_not_drafts_and_unsent_old_page_is_not_resurrected(store, monkeypatch):
    for day in (0, 1):
        result = batch(day, posting(pay=15 + day))
        stage(store, result)
        finish(store, start(store))
    pending = batch(2, posting(pay=20))
    ledger = stage(store, pending)["destinations"][0]
    transport = DigestTransport(store.delivery)
    envelope = transport.prepare(EMAIL, ledger["intent_ids"], now=101)
    enable(monkeypatch, 3)
    assert present(store, batch(3, posting(OLD + "/new"))).displayed
    enable(monkeypatch)
    current = batch(3, posting(pay=20))
    assert not present(store, current).displayed
    staged = stage(store, current, targets=(EMAIL, TELEGRAM))
    assert all(not row["intent_ids"] and not row["overflow"] for row in staged["destinations"])
    assert transport.claim(envelope, EMAIL, now=102) is None
    assert transport.inspect(envelope)["status"] == "cancelled"
    assert [r["status"] for r in store.delivery.inspect()] == ["accepted", "accepted", "superseded"]


def test_cli_routes_to_existing_join_checklist_without_writing_or_assuming_membership(
    tmp_path, monkeypatch, capsys
):
    import run
    enable(monkeypatch)
    monkeypatch.setattr(CONFIG.v55, "production_approved", True)
    monkeypatch.setattr(CONFIG.engine, "capture_snapshots", False)
    monkeypatch.setattr(CONFIG.digest, "channels", [])
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(tmp_path / "example.sqlite"))
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "scratch.sqlite")
    monkeypatch.setattr(digest, "_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))
    checklist = tmp_path / "checklist.yaml"
    checklist.write_text(f"platforms:\n  prolific:\n    status: joined\n    signup_url: {PAGE}\n", encoding="utf-8")
    original = checklist.read_bytes()
    monkeypatch.setattr(join, "_DEFAULT_PATH", checklist)

    async def offline(_):
        return [], batch(3, posting(PAGE))

    monkeypatch.setattr(cli, "_fetch_and_evaluate", offline)
    run.main(["run"])
    out = capsys.readouterr().out
    assert "run.py join show" in out and "• APPLY" not in out
    assert "• APPLY" not in next((tmp_path / "data").glob("digest_*.md")).read_text(encoding="utf-8")
    run.main(["join", "show"])
    report = capsys.readouterr().out
    # Review fix: a routed page for a platform already in the checklist is
    # still visible in `join show`, never silently dropped.
    assert "prolific" in report and "joined" in report
    assert f"latest routed page (already in checklist): {PAGE}" in report
    assert checklist.read_bytes() == original


def test_unlisted_platform_is_review_only_in_join_show_not_an_automatic_signup(
    store, tmp_path, monkeypatch, capsys
):
    delivered(store, 0)
    delivered(store, 1)
    enable(monkeypatch)
    monkeypatch.setattr(join, "_DEFAULT_PATH", tmp_path / "none.yaml")
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(store.path))
    result = batch(3, posting(OLD + "/current"))
    assert not present(store, result).displayed
    store.record_run(result)
    cli.main(["join", "show"])
    output = capsys.readouterr().out
    assert "review" in output.lower() and "prolific" in output and OLD + "/current" in output
    assert not join.pending()
    assert not join._DEFAULT_PATH.exists()

    low = join.default_registry()["prolific"].model_copy(update={"trust": 0.0})
    monkeypatch.setattr(join, "default_registry", lambda: {"prolific": low})
    cli.main(["join", "show"])
    output = capsys.readouterr().out
    assert "low trust" in output.lower() and OLD + "/current" not in output


def test_once_identified_a_pool_does_not_reappear_on_a_cosmetic_url_change(store, monkeypatch):
    enable(monkeypatch)
    pool = batch(0, posting(PAGE))
    assert not present(store, pool).displayed
    store.record_run(pool)
    assert not present(store, batch(1, posting(OLD, TITLE + " (Apply now!)"))).displayed
    assert present(store, batch(1, posting(OLD, TITLE + " - Project 22"))).displayed


def test_actions_for_an_existing_account_are_not_pool_history(store, monkeypatch):
    for day in (0, 1):
        work = batch(day, posting(pay=10 + day))
        work.evaluated[0].decision.next_action = "complete_known_step"
        shown = present(store, work)
        store.record_run(work)
        store.mark_notified(work.metadata.run_id, shown.displayed, "email", True)
    enable(monkeypatch)
    assert present(store, batch(3, posting(OLD + "/opening"))).displayed


def test_empty_sidecar_does_not_break_the_existing_checklist(tmp_path, monkeypatch, capsys):
    enable(monkeypatch)
    empty = tmp_path / "uninitialized.sqlite"
    empty.touch()
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(empty))
    cli.main(["join", "show"])
    assert "prolific" in capsys.readouterr().out and not empty.read_bytes()


def test_two_file_only_digests_and_a_new_project_through_the_v3_entrypoint(tmp_path, monkeypatch, capsys):
    import run
    from datetime import date
    from jobhound.models import Job, VERDICT_SURFACED
    from jobhound.notify import digest as legacy
    from jobhound.pipeline import account_ledger

    enable(monkeypatch)
    monkeypatch.setattr(CONFIG.v55, "enabled", False)
    monkeypatch.setattr(CONFIG.digest, "channels", [])
    monkeypatch.setattr(CONFIG.digest, "join_nudges", 0)
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "legacy.sqlite")
    monkeypatch.setattr(legacy, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))

    def listing(name, title):
        return Job(id=name, source="fixture", company="Prolific", platform_key="prolific", title=title,
                   url=OLD + "/" + name, verdict=VERDICT_SURFACED, fit_score=85)

    saved_files = []
    for i in (1, 2):
        body = legacy.build_digest([listing("old" + str(i), TITLE)])
        label = (date.today() - timedelta(days=i)).strftime("%Y%m%d")
        saved_files.append(tmp_path / f"digest_{label}.md")
        saved_files[-1].write_text(body, encoding="utf-8")

    async def fake(**_):
        jobs = [listing("same", TITLE), listing("pool", "Signup").model_copy(update={"url": PAGE}),
                listing("new", "Project Orion " + TITLE)]
        counts, _ = account_ledger(jobs, len(jobs))
        return jobs, {"raw": 3, "deduped": 3, **counts}

    monkeypatch.setattr(cli, "run_pipeline", fake)
    # Review fix: unsent files (dry run, preview, failed push) never count.
    run.main(["run", "--engine", "v3", "--dry-run"])
    today = tmp_path / f"digest_{date.today():%Y%m%d}.md"
    assert OLD + "/same" in today.read_text(encoding="utf-8")
    capsys.readouterr()
    from jobhound.evergreen import sent_marker
    for path in saved_files:
        sent_marker(path).touch()
    # A V3 dry run still marks jobs seen; start the real run from a fresh store.
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "legacy-real.sqlite")
    run.main(["run", "--engine", "v3"])
    saved = today.read_text(encoding="utf-8")
    assert "join show" in saved and OLD + "/new" in saved
    assert OLD + "/same" not in saved and PAGE not in saved
    assert "skipping push" not in capsys.readouterr().out


def test_visible_before_and_after_on_same_cohort_and_config_toggle(store, monkeypatch):
    delivered(store, 0)
    delivered(store, 1)
    monkeypatch.setattr(CONFIG.v55, "max_per_employer", 5)
    rows = [posting(PAGE, "Signup - " + TITLE), posting(OLD + "/new"),
            posting(OLD + "/distinct", "Hindi AI Response Evaluator")]
    before = present(store, batch(2, *rows))
    enable(monkeypatch)
    after = present(store, batch(2, *rows))
    assert len(before.displayed) == 3
    assert [item.job.url for item in after.displayed] == [OLD + "/distinct"]
    assert after.display_counts["routed_to_join"] == 2
    assert after.display_counts["suppressed_by_notification_policy"] == 0


def test_marketplace_clients_are_not_one_shared_title_pool(store, monkeypatch):
    for day in (0, 1):
        delivered(store, day, company="Upwork", url=f"https://www.upwork.com/freelance-jobs/apply/~8765432100{day}")
    enable(monkeypatch)
    other = posting("https://www.upwork.com/freelance-jobs/apply/~87654321002", company="Upwork")
    assert present(store, batch(2, other)).displayed


def test_routing_on_then_off_never_recards_an_accepted_unchanged_job(store, monkeypatch):
    """Review fix: a presentation-only flip is not a material job change."""
    stage(store, batch(0, posting()))
    finish(store, start(store))
    assert len(store.delivery.inspect()) == 1
    enable(monkeypatch, 1)
    routed = stage(store, batch(1, posting()))["destinations"][0]
    assert routed["counts"].get("routed_to_join") == 1 and not routed["intent_ids"]
    monkeypatch.setattr(CONFIG._default, "evergreen_routing",
                        Config(evergreen_routing={"enabled": False}).evergreen_routing)
    back = stage(store, batch(2, posting()))["destinations"][0]
    assert not back["intent_ids"] and back["counts"]["selected_cards"] == 0
    assert len(store.delivery.inspect()) == 1
    # A real change to the job facts is still delivered.
    changed = stage(store, batch(3, posting(pay=25)))["destinations"][0]
    assert changed["counts"]["selected_cards"] == 1


@pytest.mark.parametrize("transition,routed_now", [
    ("promoted", False), ("pay_resolved", False), ("new", True), ("material_change", True),
])
def test_real_updates_stay_visible_and_unchanged_items_are_not_relabelled(store, monkeypatch, transition, routed_now):
    """Review fix: routing hides repeats, never a promotion or a resolved pay."""
    from jobhound.evergreen import route_cards, routed
    enable(monkeypatch)
    result = batch(0, posting(PAGE))
    item = result.evaluated[0]
    item.decision.notification_transition = transition
    route_cards(result, store.conn, annotated=True)
    assert routed(item) is routed_now
    unchanged = batch(1, posting(PAGE))
    route_cards(unchanged, store.conn, annotated=True)
    assert unchanged.evaluated[0].decision.notification_transition == "none"


def test_unreadable_checklist_skips_signup_routing_instead_of_failing_the_run(store, monkeypatch, caplog):
    from jobhound import evergreen
    from jobhound.evergreen import route_cards

    def broken():
        raise ValueError("bad language_fit")

    monkeypatch.setattr(evergreen, "load_checklist", broken)
    enable(monkeypatch)
    result = batch(0, posting(PAGE))
    result.evaluated[0].decision.notification_transition = "new"
    route_cards(result, store.conn, annotated=True)
    assert result.evaluated[0].decision.notification_transition == "new"
    assert "ValueError" in caplog.text


def test_rewritten_v3_file_loses_an_earlier_sent_marker(tmp_path, monkeypatch):
    """Review fix: a later unsent rewrite of today's file is not a delivery."""
    import run
    from datetime import date
    from jobhound.evergreen import sent_marker
    from jobhound.notify import digest as legacy
    enable(monkeypatch)
    monkeypatch.setattr(CONFIG.v55, "enabled", False)
    monkeypatch.setattr(CONFIG.digest, "channels", [])
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "legacy.sqlite")
    monkeypatch.setattr(legacy, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))

    async def fake(**_):
        return [], {"raw": 0, "deduped": 0, "surfaced": 0, "rejected_scam": 0, "rejected_pay": 0,
                    "rejected_trust": 0, "rejected_ineligible": 0, "rejected_location": 0,
                    "rejected_listing_quality": 0, "rejected_irrelevant": 0, "unaccounted": 0}

    monkeypatch.setattr(cli, "run_pipeline", fake)
    today = tmp_path / f"digest_{date.today():%Y%m%d}.md"
    today.write_text("earlier sent digest", encoding="utf-8")
    sent_marker(today).touch()
    run.main(["run", "--engine", "v3", "--dry-run"])
    assert not sent_marker(today).exists()
