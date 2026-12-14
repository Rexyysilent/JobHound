"""Synthetic RFC822 replies; no connections or mailbox content."""
from datetime import date
import email
import email.policy
from pathlib import Path
import ssl

import pytest

from jobhound import cli
from jobhound.config import CONFIG
from jobhound.settings import settings
from jobhound.sources import email_offers
from jobhound.store import Store


REPLY = (Path(__file__).parent / "fixtures" / "feedback_reply.eml").read_bytes()
DAY = date(2026, 2, 8)


@pytest.fixture
def feedback(tmp_path, monkeypatch):
    from jobhound.card_feedback import Card, CardFeedback
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", tmp_path / "measure.sqlite")
    monkeypatch.setattr(CONFIG.feedback_reply, "enabled", True)
    monkeypatch.setattr(settings, "email_to", "owner@example.org")
    monkeypatch.setattr(settings, "email_smtp_user", "digest@example.org")
    monkeypatch.setattr(settings, "email_app_password", "fake")
    store = Store()
    feedback = CardFeedback(store)
    feedback.show("first", DAY, [Card("target", "https://example.org/job")],
                  channel="email", envelope_id="one", message_id="<short@example.org>")
    yield feedback
    store.close()


def reply(*, reference=None, parent=None, subject="Re: JobHound V5 release preview — 2026-02-08"):
    msg = email.message_from_bytes(REPLY, policy=email.policy.default)
    msg.replace_header("Subject", subject)
    del msg["References"], msg["In-Reply-To"]
    if reference:
        msg["References"] = reference
    if parent:
        msg["In-Reply-To"] = parent
    return msg


@pytest.mark.parametrize("subject", [
    "Re: JobHound V5 release preview — 2026-02-08",
    "Re: JobHound — 1 job card, Sun 8 Feb 2026",
    "Re: 🐕 jobhound digest — 2026-02-08",
])
def test_date_fallback_only_for_one_digest_then_nearest_reference_wins(feedback, subject):
    from jobhound.card_feedback import Card
    from jobhound.feedback_replies import match_digest
    first = match_digest(feedback, reply(subject=subject))
    assert first
    second = feedback.show("second", DAY, [Card("other", "https://example.org/two")],
                           channel="email", envelope_id="two", message_id="<two@example.org>")
    assert match_digest(feedback, reply(subject=subject)) is None
    assert match_digest(feedback, reply(parent="<short@example.org>", reference="<two@example.org>")) == first
    assert match_digest(feedback, reply(reference="<short@example.org> <two@example.org>")) == second
    assert match_digest(feedback, reply(parent="<unrelated@example.org>", subject="No date")) is None


def test_unknown_local_parent_and_unrelated_subject_do_not_route_to_an_older_card(feedback):
    from jobhound.feedback_replies import match_digest
    stale = "<jobhound." + "a" * 64 + "@jobhound.local>"
    assert match_digest(feedback, reply(parent=stale, reference="<short@example.org>")) is None
    assert match_digest(feedback, reply(subject="Re: JobHound planning 2026-02-08")) is None
    assert match_digest(feedback, reply(parent="<short@example.org>", subject="New subject"))


def test_reply_while_receipt_is_pending_waits_for_acceptance(feedback):
    from jobhound.feedback_replies import process_reply
    feedback.conn.execute("UPDATE card_feedback SET visible=0")
    feedback.conn.commit()
    assert process_reply(feedback, REPLY, "pending").added == 0
    assert not feedback.store.email_uid_seen("pending")
    feedback.accept("one")
    assert process_reply(feedback, REPLY, "pending").added == 4
    assert feedback.store.email_uid_seen("pending")


def test_sender_auth_quote_boundaries_and_unknown_tokens(feedback):
    from jobhound.feedback_replies import process_reply
    raw = REPLY.replace(b"> n1:scam", b"n1:scam")
    result = process_reply(feedback, raw, "uid-1")
    assert result.added == 4 and result.unknown == 1
    assert process_reply(feedback, raw, "uid-1").added == 0
    assert process_reply(feedback, raw, "uid-2").duplicates == 4
    assert {row[0] for row in feedback.store.conn.execute("SELECT action FROM card_feedback")} == {
        "display", "a", "s", "i", "p"
    }


@pytest.mark.parametrize("old,new", [
    (b"owner@example.org", b"other@example.org"),
    (b"dmarc=pass", b"dmarc=fail"),
    (b"mx.google.com", b"not-trusted.example.org"),
    (b"From: Owner", b"From: other@example.org\nFrom: Owner"),
    (b"Content-Type:", b"Auto-Submitted: auto-replied\nContent-Type:"),
    (b"Subject: Re:", b"Subject: Fwd:"),
    (b"Content-Type: text/plain", b"Content-Type: text/html"),
])
def test_ignore_untrusted_or_unparseable_mail(feedback, old, new):
    from jobhound.feedback_replies import process_reply
    assert process_reply(feedback, REPLY.replace(old, new), "uid").added == 0
    assert feedback.store.conn.execute("SELECT count(*) FROM card_feedback").fetchone()[0] == 1


class FakeIMAP:
    validity = b"77"
    fetched = []

    def __init__(self, host, *, ssl_context, timeout):
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert host == CONFIG.email_ingest.host and timeout > 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        assert user == "digest@example.org" and password == "fake"

    def select(self, name, readonly):
        assert name == '"INBOX"' and readonly
        return "OK", [b"1"]

    def response(self, key):
        assert key == "UIDVALIDITY"
        return key, [self.validity]

    def uid(self, command, *args):
        if command == "search":
            criteria = " ".join(str(arg) for arg in args)
            assert "owner@example.org" in criteria and "JobHound" in criteria
            return "OK", [b"7"]
        assert command == "fetch" and "BODY.PEEK" in args[1]
        self.fetched.append(args[0])
        return "OK", [(b"message", REPLY)]


def test_command_reuses_settings_read_only_uid_namespace_and_counts_only(feedback, monkeypatch, capsys):
    monkeypatch.setattr(email_offers.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(FakeIMAP, "fetched", [])
    feedback.store.mark_email_uid("7")  # unrelated offer sweep
    for _ in range(2):
        cli.main(["feedback", "ingest-replies"])
    output = "".join(capsys.readouterr())
    assert "added=4" in output and "unknown=1" in output and "seen=1" in output
    assert "unexpected-private-text" not in output and "owner@" not in output and "fake" not in output
    assert FakeIMAP.fetched == [b"7"]
    monkeypatch.setattr(FakeIMAP, "validity", b"78")
    cli.main(["feedback", "ingest-replies"])
    assert FakeIMAP.fetched == [b"7", b"7"]
    assert "duplicates=4" in capsys.readouterr().out


def test_mail_failure_is_sanitized_and_run_order_respects_dry_run_and_approval(feedback, monkeypatch, capsys):
    events = []

    def fail(*args, **kwargs):
        events.append("imap")
        raise OSError("unexpected-private-text")

    monkeypatch.setattr(email_offers.imaplib, "IMAP4_SSL", fail)
    monkeypatch.setattr(cli, "_run_v41", lambda args: events.append("run"))
    cli.main(["run", "--dry-run"])
    assert events == ["run"]
    monkeypatch.setattr(CONFIG.v55, "enabled", True)
    with pytest.raises(SystemExit):
        cli.main(["run"])
    assert events == ["run"]
    monkeypatch.setattr(CONFIG.v55, "production_approved", True)
    cli.main(["run"])
    report = "".join(capsys.readouterr())
    assert events == ["run", "imap", "run"]
    assert "errors=1" in report and "unexpected-private-text" not in report
    monkeypatch.setattr(CONFIG.feedback_reply, "enabled", False)
    cli.main(["run"])
    assert events == ["run", "imap", "run", "run"]


def test_authenticated_but_unplaceable_reply_is_left_for_a_later_sweep(feedback):
    """Review fix: a same-day tie or stripped headers must not consume the reply."""
    from jobhound.card_feedback import Card
    from jobhound.feedback_replies import process_reply
    feedback.show("second", DAY, [Card("other", "https://example.org/two")],
                  channel="email", envelope_id="two", message_id="<two@example.org>")
    msg = reply()  # no In-Reply-To/References; two digests that day
    result = process_reply(feedback, msg.as_bytes(), "tie")
    assert result.unmatched and result.added == 0
    assert not feedback.store.email_uid_seen("tie")


@pytest.mark.parametrize("auth_header,accepted", [
    (None, True),                                                     # own mailbox, never crossed MX
    ("mx.google.com; dmarc=fail header.from=example.org", False),     # spoofed from outside
])
def test_self_addressed_reply_without_authentication_results(feedback, monkeypatch, auth_header, accepted):
    """Review fix: digest sent to the SMTP account itself (no EMAIL_TO)."""
    from jobhound.feedback_replies import process_reply
    monkeypatch.setattr(settings, "email_to", None)
    monkeypatch.setattr(settings, "email_smtp_user", "owner@example.org")
    msg = email.message_from_bytes(REPLY, policy=email.policy.default)
    del msg["Authentication-Results"]
    if auth_header:
        msg["Authentication-Results"] = auth_header
    assert (process_reply(feedback, msg.as_bytes(), "self").added == 4) is accepted
    # With a separate recipient address, the missing header is never enough.
    monkeypatch.setattr(settings, "email_to", "owner@example.org")
    monkeypatch.setattr(settings, "email_smtp_user", "digest@example.org")
    unauth = email.message_from_bytes(REPLY, policy=email.policy.default)
    del unauth["Authentication-Results"]
    assert process_reply(feedback, unauth.as_bytes(), "other").added == 0
