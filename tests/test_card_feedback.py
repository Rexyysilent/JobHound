"""Lightweight operator labels; no mailbox, production store or registry writes."""
from datetime import date
import io
from pathlib import Path
import sqlite3

import pytest

from jobhound import cli
from jobhound.config import CONFIG
from jobhound.store import Store


DAY = date(2026, 2, 8)
OLD = Path(__file__).parent / "fixtures" / "digest_20260208.md"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "measure.sqlite"
    monkeypatch.setattr("jobhound.store._DEFAULT_DB", path)
    store = Store(path)
    yield store
    store.close()


def test_legacy_label_lists_then_accepts_cli_or_stdin_and_is_url_keyed(db, monkeypatch, capsys):
    args = ["feedback", "label", "--digest", str(OLD)]
    cli.main([*args, "A1,n2:pay", "d3", "oops"])
    output = capsys.readouterr().out
    assert "1. VERIFY | Text reviewer | Example Studio" in output
    assert "2. VERIFY | Automation analyst | Example Labs" in output
    assert "3." not in output and "unknown=2" in output
    monkeypatch.setattr("sys.stdin", io.StringIO("a1 s2\nr1, i1\n"))
    cli.main(args)
    assert "duplicates=1" in capsys.readouterr().out
    rows = db.conn.execute(
        "SELECT digest_date,job_key,action,reason,origin FROM card_feedback "
        "WHERE action != 'display' ORDER BY action"
    ).fetchall()
    first, second = ("https://jobs.example.org/" + name for name in ("first", "second"))
    assert [tuple(row) for row in rows] == [
        (DAY.isoformat(), key, action, reason, "cli")
        for key, action, reason in [(first, "a", ""), (first, "i", ""), (second, "n", "pay"),
                                    (first, "r", ""), (second, "s", "")]
    ]
    assert db.conn.execute("SELECT count(*) FROM card_feedback WHERE action='display'").fetchone()[0] == 2


def test_no_mistaken_status_coverage_or_overflow_cards():
    from jobhound.card_feedback import parse_markdown
    text = OLD.read_text(encoding="utf-8") + """
Status updates

• CLOSED | Retired | Studio
  https://jobs.example.org/closed

Other matches (not full cards)

• VERIFY | Listed | Studio · example.org (ashby) https://jobs.example.org/overflow
"""
    assert [card.url for _, card in parse_markdown(text)] == [
        "https://jobs.example.org/first", "https://jobs.example.org/second"
    ]


def test_token_grammar_is_strict_and_recovers_after_errors():
    from jobhound.card_feedback import Label, parse_labels
    labels, unknown = parse_labels(
        "A1 S2,n3 D4,r5 I6  p7:72.50 N8:Location,P9\n"
        "a0 n1:else a1:3 p0:-1 p3:NaN p2:1e3 p4:0 a-2 J1 ! s7x p2:0.001"
    )
    assert labels == [
        Label(1, "a"), Label(2, "s"), Label(3, "n", "other"), Label(4, "d"),
        Label(5, "r"), Label(6, "i"), Label(7, "p", amount=72.5),
        Label(8, "n", "location"), Label(9, "p"),
    ]
    assert unknown == 12
    reasons = "location pay skill seniority language scam dupe other".split()
    assert parse_labels(" ".join("N4:" + reason for reason in reasons)) == (
        [Label(4, "n", reason) for reason in reasons], 0
    )
    assert parse_labels("a" + "1" * 9000) == ([], 1)


def test_dedup_across_file_and_email_by_subject_not_code_or_url(db, monkeypatch):
    from jobhound.card_feedback import Card, CardFeedback
    monkeypatch.setattr(CONFIG.feedback, "card_events", {
        "n:scam": "scam_confirmed", "i": "interview_ok", "p": "paid_on_time",
        "s": "unknown_event",
    })
    assert {"scam_confirmed", "interview_ok", "paid_on_time"} <= CONFIG.feedback.events.keys()
    cards = [Card(key, "https://example.org/signup", "board", ("review",), "verify", "example")
             for key in ("alpha", "beta")]
    feedback = CardFeedback(db)
    file_id = feedback.show("run-one", DAY, cards)
    mail_id = feedback.show("run-one", DAY, cards[::-1], channel="email",
                            envelope_id="frozen", message_id="<test@example.org>")
    result = feedback.label(file_id, "n1:scam i2 p2:25 r2 i2,s1 a8")
    assert (result.added, result.duplicates, result.unknown) == (5, 1, 1)
    result = feedback.label(mail_id, "n2:scam i1 p1:25 a1", origin="reply", uid="mail-one")
    assert (result.added, result.duplicates) == (1, 3)
    assert db.email_uid_seen("mail-one")
    assert feedback.label(mail_id, "d2", origin="reply", uid="mail-one").added == 0
    assert db.conn.execute("SELECT job_key FROM card_feedback WHERE action='a'").fetchone()[0] == "beta"
    assert sorted((row["job_id"], row["event"], row["amount"]) for row in db.feedback_log()) == [
        ("alpha", "scam_confirmed", None), ("beta", "interview_ok", None),
        ("beta", "paid_on_time", 25.0),
    ]
    later = feedback.show("another-run", DAY, cards)
    assert feedback.label(later, "i2").added == 1


def test_mapping_is_opt_in_idempotent_and_atomic_with_labels_and_uid(db, monkeypatch):
    from jobhound.card_feedback import Card, CardFeedback
    feedback = CardFeedback(db)
    key = feedback.show("fixture", DAY, [Card("one", "https://example.org/o", platform="example")])
    monkeypatch.setattr(CONFIG.feedback, "card_events", {})
    feedback.label(key, "i1")
    assert db.feedback_log() == []
    monkeypatch.setattr(CONFIG.feedback, "card_events", {"p": "paid_on_time"})
    db.conn.execute("CREATE TRIGGER fail BEFORE INSERT ON feedback_events "
                    "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError):
        feedback.label(key, "a1 p1:12", origin="reply", uid="retry")
    assert not db.email_uid_seen("retry")
    db.conn.execute("DROP TRIGGER fail")
    assert feedback.label(key, "a1 p1:12", origin="reply", uid="retry").added == 2
    assert len(db.feedback_log()) == 1


def test_plain_feedback_cli_remains_compatible_and_table_is_lazy(db):
    assert db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='card_feedback'").fetchone() is None
    cli.main(["feedback", "--event", "paid_on_time", "--amount", "20"])
    assert db.feedback_log()[0]["amount"] == 20
    assert db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='card_feedback'").fetchone() is None
    with pytest.raises(SystemExit):
        cli.main(["feedback"])


def test_no_input_lists_without_recording(db, monkeypatch, capsys):
    class NoInput:
        def isatty(self):
            return False

        def read(self):
            raise OSError("closed stream")

    monkeypatch.setattr("sys.stdin", NoInput())
    cli.main(["feedback", "label", "--digest", str(OLD)])
    assert "1. VERIFY" in capsys.readouterr().out
    assert db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='card_feedback'").fetchone() is None


def test_bad_dates_and_missing_codes_never_shift_numbers(tmp_path, db):
    path = tmp_path / "digest_20260230.md"
    path.write_text(OLD.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["feedback", "label", "--digest", str(path), "a1"])
    path = tmp_path / OLD.name
    path.write_text("• VERIFY | Broken | Co\n• VERIFY | Real | Co\n  https://example.org/ok\n",
                    encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["feedback", "label", "--digest", str(path), "a1"])


def test_card_labels_do_not_damp_later_operator_trust_feedback(db, monkeypatch):
    """Review fix: logged card events must not count as prior trust evidence."""
    from jobhound.card_feedback import Card, CardFeedback
    monkeypatch.setitem(CONFIG.feedback.events, "paid_on_time", {"payment_reliability": 0.05})
    monkeypatch.setattr(CONFIG.feedback, "card_events", {"p": "paid_on_time"})
    recording = CardFeedback(db)
    for run in ("run-1", "run-2"):
        card = Card(f"job-{run}", f"https://jobs.example.org/{run}", platform="platform_x")
        digest_id = recording.show(run, DAY, [card])
        assert recording.label(digest_id, "p1:25").added == 1
    logged = db.conn.execute(
        "SELECT count(*) FROM feedback_events WHERE platform_key='platform_x' AND event='paid_on_time'"
    ).fetchone()[0]
    assert logged == 2
    assert db.count_feedback("platform_x", "paid_on_time") == 0
    db.add_feedback("paid_on_time", platform_key="platform_x", note="operator")
    assert db.count_feedback("platform_x", "paid_on_time") == 1
