"""Read only authenticated replies by the configured digest recipient."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
import email
import email.policy
import email.utils
import hashlib
import re

from .card_feedback import CardFeedback, LabelResult
from .config import CONFIG
from .run_context import deny_review_side_effect
from .settings import settings
from .sources.email_offers import _sender_authenticated, read_mailbox
from .store import Store

_MAX_BYTES = 256 * 1024
_MAX_MESSAGES = 100


def _recipient() -> str:
    return (settings.email_to or settings.email_smtp_user or settings.imap_user_effective).casefold()


def _subject_day(subject: str) -> date | None:
    if not re.match(r"(?i)^\s*(?:re\s*:\s*)+(?:🐕\s*)?jobhound\s+"
                    r"(?:(?:v[0-9.]+\s+)?(?:release preview|digest)\b|[—-]\s*[0-9]+ job cards?,)", subject):
        return None
    iso = re.search(r"\b([0-9]{4}-[0-9]{2}-[0-9]{2})\b", subject)
    try:
        if iso:
            return date.fromisoformat(iso.group(1))
        # The durable notifier uses the host locale, e.g. "Sun 8 Feb 2026".
        return datetime.strptime(subject.rsplit(", ", 1)[-1], "%a %d %b %Y").date()
    except ValueError:
        return None


class _PendingReceipt(Exception):
    """Do not consume an authenticated reply until the receipt is resolved."""


def match_digest(feedback: CardFeedback, msg) -> str | None:
    """Prefer the direct parent, then the nearest ancestor. Never guess on a tie."""
    query = ("SELECT DISTINCT digest_id FROM card_feedback WHERE visible AND "
             "action='display' AND message_id IS NOT NULL AND ")
    for header in ("In-Reply-To", "References"):
        values = " ".join(str(value) for value in msg.get_all(header, []))
        ids = re.findall(r"<[^\s<>]{1,252}>", values)
        for message_id in reversed(ids[-32:]):
            rows = feedback.conn.execute(query + "message_id=?", (message_id,)).fetchall()
            if rows:
                return rows[0][0] if len(rows) == 1 else None
            if feedback.conn.execute(
                "SELECT 1 FROM card_feedback WHERE message_id=? AND NOT visible LIMIT 1", (message_id,)
            ).fetchone():
                raise _PendingReceipt
            if message_id.endswith("@jobhound.local>"):
                # Do not relabel the wrong card from an older thread or date.
                return None
    day = _subject_day(str(msg.get("Subject", "")))
    if day is None:
        return None
    rows = feedback.conn.execute(query + "digest_date=?", (day.isoformat(),)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _top_reply(msg) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is None:
        return ""  # Never flatten quoted HTML, nested forwards or attachments.
    lines = []
    for line in part.get_content().splitlines():
        if re.match(r"(?i)^\s*(?:>|--(?:\s|$|-)|on\b.*wrote:|from:|sent from\b|"
                    r"get outlook for\b|jobhound\b|🐕)", line):
            break
        lines.append(line)
    return "\n".join(lines)


def process_reply(feedback: CardFeedback, raw: bytes, uid: str) -> LabelResult:
    """Never persist or log raw mail, subjects, addresses or unrecognized text."""
    if feedback.store.email_uid_seen(uid):
        return LabelResult()
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = _recipient()
    from_headers = msg.get_all("From", [])
    addresses = email.utils.getaddresses([str(value) for value in from_headers])
    if (len(from_headers) == len(addresses) == 1
            and addresses[0][1].casefold() == sender and "@" in sender
            and str(msg.get("Auto-Submitted", "no")).casefold() == "no"
            and not re.match(r"(?i)^\s*fw(?:d)?\s*:", str(msg.get("Subject", "")))
            and _trusted_sender(msg, sender)):
        try:
            digest_id = match_digest(feedback, msg)
        except _PendingReceipt:
            return LabelResult()
        if digest_id:
            return feedback.label(digest_id, _top_reply(msg), origin="reply", uid=uid)
        # An authenticated reply we cannot place yet (same-day tie, headers
        # dropped by the client) is left unread for a later sweep or the CLI.
        return LabelResult(unmatched=True)
    feedback.store.mark_email_uid(uid)
    return LabelResult()


def _trusted_sender(msg, sender: str) -> bool:
    if _sender_authenticated(msg, sender.rsplit("@", 1)[1], CONFIG.email_ingest.trusted_authserv_ids):
        return True
    # Self-addressed setup (digest sent to the SMTP account itself): a reply
    # written in that same mailbox never crosses an inbound MX, so it carries
    # no Authentication-Results. Spoofed external mail always does (the
    # receiving provider adds it), so an absent header is the own-account case.
    own = (settings.email_smtp_user or "").casefold()
    return bool(own) and sender == own and not msg.get_all("Authentication-Results")


@dataclass
class Sweep:
    read: int = 0
    seen: int = 0
    ignored: int = 0
    unmatched: int = 0
    added: int = 0
    duplicates: int = 0
    unknown: int = 0
    errors: int = 0

    def summary(self) -> str:
        return "Feedback replies: " + " ".join(f"{key}={n}" for key, n in vars(self).items())


def _quote(value: str) -> str:
    if not value or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid IMAP value")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sweep(imap, feedback: CardFeedback, stats: Sweep) -> None:
    folder = CONFIG.feedback_reply.folder
    status, _ = imap.select(_quote(folder), readonly=True)
    if status != "OK":
        raise ValueError("Cannot select feedback mailbox")
    _, values = imap.response("UIDVALIDITY")
    if not values or not values[0] or not values[0].isdigit():
        raise ValueError("Cannot identify feedback UID namespace")
    namespace = "\0".join((CONFIG.email_ingest.host, settings.imap_user_effective,
                           folder, values[0].decode("ascii")))
    prefix = "feedback:" + hashlib.sha256(namespace.encode()).hexdigest() + ":"
    # Restrict retrieval on the server. Do not fetch the whole inbox, even
    # when the SMTP sender, recipient and IMAP mailbox are the same account.
    criteria = ('OR HEADER In-Reply-To "@jobhound.local" '
                'OR HEADER References "@jobhound.local" (SUBJECT "JobHound" SUBJECT "Re:")')
    status, data = imap.uid("search", None, "FROM", _quote(_recipient()),
                            "SMALLER", str(_MAX_BYTES + 1), criteria)
    if status != "OK":
        raise ValueError("Feedback search failed")
    for uid in reversed((data[0] or b"").split()):
        if not uid.isdigit():
            stats.errors += 1
            continue
        key = prefix + uid.decode("ascii")
        if feedback.store.email_uid_seen(key):
            stats.seen += 1
            continue
        if stats.read >= _MAX_MESSAGES:
            break
        stats.read += 1
        status, data = imap.uid("fetch", uid, f"(BODY.PEEK[]<0.{_MAX_BYTES + 1}>)")
        if (status != "OK" or not data or not isinstance(data[0], tuple)
                or len(data[0]) < 2 or not isinstance(data[0][1], bytes)
                or len(data[0][1]) > _MAX_BYTES):
            stats.errors += 1
            continue
        try:
            result = process_reply(feedback, data[0][1], key)
        except (ValueError, LookupError, email.errors.MessageError):
            stats.errors += 1
            continue
        stats.added += result.added
        stats.duplicates += result.duplicates
        stats.unknown += result.unknown
        if result.unmatched:
            stats.unmatched += 1
        elif not (result.added or result.duplicates or result.unknown):
            stats.ignored += 1


def ingest_replies() -> Sweep:
    deny_review_side_effect("feedback reply ingestion")
    stats = Sweep()
    if not CONFIG.feedback_reply.enabled:
        return stats
    if not settings.imap_ready:
        stats.errors += 1
        return stats
    try:
        with closing(Store()) as store, read_mailbox(CONFIG.email_ingest.host, timeout=20) as imap:
            _sweep(imap, CardFeedback(store), stats)
    except Exception:
        # Exceptions from IMAP, decoding and storage can contain private
        # mail or credentials. Do not abort job discovery or echo details.
        stats.errors += 1
    return stats
