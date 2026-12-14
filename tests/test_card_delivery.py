"""Codes follow the actual visible order, not fetch order or queued intent IDs."""
import asyncio
import hashlib

import pytest

from jobhound import cli
from jobhound.config import CONFIG
from jobhound.delivery_transport import DigestTransport
from jobhound.notify.email import EmailNotifier
from jobhound.notify.receipt import DeliveryReceipt
from jobhound.store import Store
from jobhound.v41 import digest
from test_scorecard import jobs
from test_v6_delivery_recovery import EMAIL, release, stage, store
from test_v6_transport import Sender, send, smtp


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "labels.sqlite")
    legacy = Store()
    yield legacy
    legacy.close()


@pytest.mark.parametrize("release_enabled", [True, False])
def test_file_records_exact_visible_selection_not_health_or_capped_rows(db, monkeypatch, tmp_path, release_enabled):
    from jobhound.card_feedback import parse_markdown
    monkeypatch.setattr(CONFIG.v55, "enabled", release_enabled)
    monkeypatch.setattr(CONFIG.v55, "production_approved", release_enabled)
    monkeypatch.setattr(CONFIG.scorecard, "enabled", True)
    monkeypatch.setattr(CONFIG.engine, "capture_snapshots", False)
    monkeypatch.setattr(CONFIG.digest, "channels", [])
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(tmp_path / "sidecar.sqlite"))
    monkeypatch.setattr(CONFIG.v41, "min_display_priority", 0)
    monkeypatch.setattr(CONFIG.v41, "top_n_per_band", 1)
    monkeypatch.setattr(CONFIG.v55, "max_verify_actions", 1)
    monkeypatch.setattr(digest, "_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))
    result = jobs()
    result.source_health = [{"source": "board", "status": "failed", "item_count": 0}]

    async def offline(args):
        return [], result

    monkeypatch.setattr(cli, "_fetch_and_evaluate", offline)
    cli.main(["run"])
    path = next((tmp_path / "data").glob("digest_*.md"))
    text = path.read_text(encoding="utf-8")
    assert text.count("• J") == 2 and "• J1 " in text and "• J2 " in text
    assert "• J3 " not in text and "aN" in text
    cards = list(db.conn.execute("SELECT * FROM card_feedback WHERE action='display' ORDER BY code"))
    assert [card["code"] for card in cards] == ["J1", "J2"]
    assert [card["url"] for card in cards] == [card.url for _, card in parse_markdown(text)]
    assert cards[0]["band"] == "primary" and cards[1]["band"] == "verify"
    assert all(card["source"] == "ashby" and card["run_id"] == result.metadata.run_id
               and card["envelope_id"] is None for card in cards)
    cli.main(["feedback", "label", "--digest", str(path), "a2"])
    assert db.conn.execute("SELECT job_key FROM card_feedback WHERE action='a'").fetchone()[0] == cards[1]["job_key"]
    assert db.conn.execute("SELECT count(*) FROM card_feedback WHERE action='display'").fetchone()[0] == 2


def test_durable_email_frozen_order_message_id_backoff_and_overflow(store, db):
    from jobhound.card_feedback import CardFeedback, parse_markdown
    result = jobs()
    run_id = result.metadata.run_id
    report = stage(store, result, card_cap=2)
    ids = report["destinations"][0]["card_intent_ids"]
    assert len(ids) == 2
    recording = CardFeedback(db)
    transport = DigestTransport(store.delivery, feedback=recording, weekly="Weekly fixture")
    envelope = transport.prepare(EMAIL, ids[::-1], now=101, summary_run_id=run_id)
    body = transport.inspect(envelope)["body"]
    assert "• J1 APPLY" in body and "• J2 VERIFY" in body
    assert "Other matches (not full cards)" in body and "• J3 " not in body
    assert "Weekly fixture" in body and "aN" in body
    rows = db.conn.execute("SELECT * FROM card_feedback ORDER BY code").fetchall()
    assert len(rows) == 2 and not any(row["visible"] for row in rows)
    expected = hashlib.sha256(f"{envelope}:0".encode()).hexdigest()
    assert all(row["message_id"] == f"<jobhound.{expected}@jobhound.local>" for row in rows)
    assert all(row["envelope_id"] == envelope for row in rows)
    assert [row["url"] for row in rows] == [card.url for _, card in parse_markdown(body)]
    sender = Sender(receipts=[DeliveryReceipt("not_sent", "retry"), DeliveryReceipt("accepted", "ok")])
    assert send(transport, envelope, sender) == "pending"
    assert not db.conn.execute("SELECT 1 FROM card_feedback WHERE visible").fetchone()
    assert send(transport, envelope, sender, now=401) == "accepted"
    assert sender.calls[0] == sender.calls[1]
    assert db.conn.execute("SELECT count(*) FROM card_feedback WHERE visible").fetchone()[0] == 2
    assert recording.label(rows[0]["digest_id"], "a1").added == 1


def test_old_envelope_and_legacy_rendering_are_unchanged_by_default(store, db):
    from jobhound.notify.digest import build_digest
    result = jobs()
    assert "• J1 " not in digest.build_digest(result, include_all=True).text
    assert "• J1 " not in build_digest([result.evaluated[0].job])
    report = stage(store, result)
    transport = DigestTransport(store.delivery)
    envelope = transport.prepare(EMAIL, report["destinations"][0]["card_intent_ids"], now=101)
    assert "• J1 " not in transport.inspect(envelope)["body"]
    assert not db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='card_feedback'").fetchone()


def test_v3_visible_only_and_direct_email_uses_same_id(monkeypatch):
    from jobhound.notify.digest import build_digest
    cards, sent = [], []
    records = [row.job for row in jobs().evaluated]
    body = build_digest(records, top_n=1, cards=cards)
    assert "• J1 " in body and "• J2 " not in body
    assert len(cards) == 1 and cards[0].url in body
    notifier = EmailNotifier("sender@example.org", "test", "owner@example.org")
    monkeypatch.setattr(notifier, "_send_sync", sent.append)
    assert asyncio.run(notifier.send(body, message_id="<digest@example.org>"))
    assert len(sent) == 1 and sent[0]["Message-ID"] == "<digest@example.org>"


def test_reopen_recovers_bindings_for_already_accepted_frozen_email(store, db):
    """An interruption after the provider receipt must never cause a resend."""
    from jobhound.card_feedback import CardFeedback
    recording = CardFeedback(db)
    report = stage(store)
    transport = DigestTransport(store.delivery, feedback=recording)
    envelope = transport.prepare(EMAIL, report["destinations"][0]["card_intent_ids"],
                                 now=101, summary_run_id=report["run_id"])
    # Receipt committed in the outbox while the optional measurement store
    # was disconnected, e.g. during a separate manual reconciliation.
    sender = Sender()
    assert send(DigestTransport(store.delivery), envelope, sender) == "accepted"
    assert not db.conn.execute("SELECT 1 FROM card_feedback WHERE visible").fetchone()
    DigestTransport(store.delivery, feedback=recording)
    assert db.conn.execute("SELECT count(*) FROM card_feedback WHERE visible").fetchone()[0] == 1
    assert len(sender.calls) == 1


@pytest.mark.parametrize("durable", [False, True])
def test_entrypoint_digest_to_reply_to_report_without_providers(
    durable, db, tmp_path, monkeypatch, capsys, smtp
):
    from datetime import datetime, timezone
    import run as entrypoint
    from jobhound.settings import settings
    from jobhound.sources import email_offers
    from test_feedback_replies import FakeIMAP, REPLY

    monkeypatch.setattr(CONFIG.v55, "production_approved", True)
    monkeypatch.setattr(CONFIG.delivery, "enabled", durable)
    monkeypatch.setattr(CONFIG.delivery, "production_approved", durable)
    monkeypatch.setattr(CONFIG.delivery, "workspace_id", "fixture")
    monkeypatch.setattr(CONFIG.delivery, "profile_id", "example")
    monkeypatch.setattr(CONFIG.delivery, "card_cap", 2)
    monkeypatch.setattr(CONFIG.feedback_reply, "enabled", True)
    monkeypatch.setattr(CONFIG.engine, "capture_snapshots", False)
    monkeypatch.setattr(CONFIG.digest, "channels", ["email"])
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(tmp_path / "sidecar.sqlite"))
    monkeypatch.setattr(digest, "_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))
    monkeypatch.setattr(settings, "email_to", "owner@example.org")
    monkeypatch.setattr(settings, "email_smtp_user", "digest@example.org")
    monkeypatch.setattr(settings, "email_app_password", "fake")
    sent = []
    monkeypatch.setattr(EmailNotifier, "_send_sync", lambda self, message: sent.append(message))
    smtp.send_message = lambda message, **kwargs: sent.append(message) or {}

    class Mail(FakeIMAP):
        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"9" if sent else b""]
            parent = str(sent[0]["Message-ID"]).encode()
            return "OK", [(b"reply", REPLY.replace(b"<short@example.org>", parent))]

    monkeypatch.setattr(email_offers.imaplib, "IMAP4_SSL", Mail)
    result = jobs()
    result.metadata.as_of = datetime.now(timezone.utc)

    async def offline(args):
        return [], result

    monkeypatch.setattr(cli, "_fetch_and_evaluate", offline)
    entrypoint.main(["run"])
    assert len(sent) == 1
    content = sent[0].get_content()
    assert "• J1 APPLY" in content and "• J2 VERIFY" in content
    assert ("• J3 " in content) is (not durable)
    assert "Reply: aN" in content
    assert "https://jobs.ashbyhq.com/" in content
    capsys.readouterr()
    entrypoint.main(["feedback", "ingest-replies"])
    entrypoint.main(["feedback", "ingest-replies"])
    entrypoint.main(["report", "scorecard", "--days", "7"])
    output = "".join(capsys.readouterr())
    assert "added=4" in output and "seen=1" in output
    assert "Total: 3 -> 3 -> 3 -> 1 -> 1 -> 1" in output
    assert "ashby: 3 -> 3 -> 3 -> 1 -> 1 -> 1 | act 33.3% | per 100 raw 33.33" in output
    assert "unexpected-private-text" not in output
    assert len(sent) == 1


class _BrokenFeedback:
    """A measurement store that is locked for every call."""

    def __init__(self, real, *, fail):
        self.real, self.fail, self.conn = real, set(fail), real.conn

    def __getattr__(self, name):
        if name in self.fail:
            def locked(*args, **kwargs):
                import sqlite3
                raise sqlite3.OperationalError("database is locked")
            return locked
        return getattr(self.real, name)


@pytest.mark.parametrize("fail", [{"show"}, {"accept"}, {"show", "accept"}])
def test_measurement_errors_never_block_durable_delivery(store, db, fail, caplog):
    """Review fix: a locked feedback DB must not abort prepare or receipts."""
    from jobhound.card_feedback import CardFeedback
    report = stage(store, jobs(), card_cap=2)
    broken = _BrokenFeedback(CardFeedback(db), fail=fail)
    transport = DigestTransport(store.delivery, feedback=broken)
    envelope = transport.prepare(EMAIL, report["destinations"][0]["card_intent_ids"],
                                 now=101, summary_run_id=report["run_id"])
    body = transport.inspect(envelope)["body"]
    # Codes appear only when their bindings were stored.
    assert ("• J1 " in body and "[digest:" in body) is ("show" not in fail)
    sender = Sender()
    assert send(transport, envelope, sender) == "accepted"
    assert len(sender.calls) == 1
    assert "OperationalError" in caplog.text and "locked" not in caplog.text
    if "show" not in fail:
        # The recovery pass sets visibility once the store is usable again.
        assert not db.conn.execute("SELECT 1 FROM card_feedback WHERE visible").fetchone()
        DigestTransport(store.delivery, feedback=CardFeedback(db))
        assert db.conn.execute("SELECT count(*) FROM card_feedback WHERE visible").fetchone()[0] == 2


def test_direct_email_binds_message_id_even_when_send_reports_failure(db):
    """Review fix: SMTP may accept a message whose send() still returned False."""
    import email.message
    from jobhound.card_feedback import Card, CardFeedback, digest_key
    from jobhound.feedback_replies import match_digest
    from jobhound.notify.email import digest_message_id
    from datetime import date
    recording = CardFeedback(db)
    digest_id = recording.show("run-x", date(2026, 2, 8), [Card("job-1", "https://jobs.example.org/1")])
    assert digest_id == digest_key("file", "run-x")

    class Failing:
        async def send(self, text, *, message_id=None):
            return False

    assert cli._send_file(Failing(), "email", "body", recording, "run-x") is False
    reply = email.message.EmailMessage()
    reply["In-Reply-To"] = digest_message_id(digest_id)
    assert match_digest(recording, reply) == digest_id
    assert recording.label(digest_id, "a1").added == 1


def test_email_cards_keep_their_originating_run_not_the_envelope(store, db):
    """Review fix: a backlog card in a later email is the same exposure as in its own run."""
    from jobhound.card_feedback import CardFeedback
    report = stage(store, jobs(), card_cap=2)
    transport = DigestTransport(store.delivery, feedback=CardFeedback(db))
    transport.prepare(EMAIL, report["destinations"][0]["card_intent_ids"], now=101,
                      summary_run_id=None)
    runs = {row[0] for row in db.conn.execute("SELECT run_id FROM card_feedback")}
    assert runs == {report["run_id"]}


@pytest.mark.parametrize("broken", ["show", "weekly"])
def test_cli_digest_survives_measurement_failures_without_unresolvable_codes(
        db, monkeypatch, tmp_path, broken):
    """Review fix: direct-send paths guard measurement like the durable transport."""
    import sqlite3
    from jobhound import scorecard
    from jobhound.card_feedback import CardFeedback

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    if broken == "show":
        monkeypatch.setattr(CardFeedback, "show", locked)
    else:
        monkeypatch.setattr(scorecard, "weekly", locked)
    monkeypatch.setattr(CONFIG.v55, "enabled", True)
    monkeypatch.setattr(CONFIG.v55, "production_approved", True)
    monkeypatch.setattr(CONFIG.scorecard, "enabled", True)
    monkeypatch.setattr(CONFIG.engine, "capture_snapshots", False)
    monkeypatch.setattr(CONFIG.digest, "channels", [])
    monkeypatch.setattr(CONFIG.v41, "sidecar_db", str(tmp_path / "sidecar.sqlite"))
    monkeypatch.setattr(CONFIG.v41, "min_display_priority", 0)
    monkeypatch.setattr(digest, "_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_maintenance", lambda _: ([], None))
    result = jobs()

    async def offline(args):
        return [], result

    monkeypatch.setattr(cli, "_fetch_and_evaluate", offline)
    cli.main(["run"])
    text = next((tmp_path / "data").glob("digest_*.md")).read_text(encoding="utf-8")
    if broken == "show":
        assert "• J" not in text and "[digest:" not in text
    else:
        assert "• J1 " in text and "[digest:" in text
