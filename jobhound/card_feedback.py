"""Small, opt-in digest bindings and operator labels; not verified work outcomes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from .config import CONFIG
from .delivery_outbox import transaction
from .store import CARD_LABEL_NOTE, Store
from .v41.provenance import public_url

_REASONS = {"location", "pay", "skill", "seniority", "language", "scam", "dupe", "other"}
_TOKEN = re.compile(r"([asndrip])([1-9][0-9]{0,4})(?::(.+))?")
_AMOUNT = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")
_FOOTER = ("sN save, nN[:location/pay/skill/seniority/language/scam/dupe/other] "
           "not a fit, dN closed, rN reply, iN interview/trial, pN[:amount] paid. Use spaces or commas.")


@dataclass(frozen=True)
class Label:
    number: int
    action: str
    reason: str = ""
    amount: float | None = None


def parse_labels(text: str) -> tuple[list[Label], int]:
    """Unknown words are counted, never echoed (text may come from mail)."""
    labels, unknown = [], 0
    for token in re.split(r"[,\s]+", text.strip().casefold()):
        if not token:
            continue
        match = _TOKEN.fullmatch(token)
        if match:
            action, number, detail = match.groups()
            if action == "n" and (detail or "other") in _REASONS:
                labels.append(Label(int(number), action, detail or "other"))
                continue
            if action == "p" and detail and _AMOUNT.fullmatch(detail) and float(detail) > 0:
                labels.append(Label(int(number), action, amount=float(detail)))
                continue
            if not detail:
                labels.append(Label(int(number), action))
                continue
        unknown += 1
    return labels, unknown


def discovery_source(item) -> str:
    """Credit the original search, not subsequent hydration of its link."""
    best = item.canonical.best_observation
    if best.origin == "discovery":
        return best.source
    original = [obs for obs in item.canonical.observations if obs.origin == "discovery"]
    return next((obs.source for obs in original if obs.observation_id in best.parent_observation_ids),
                original[0].source if original else "unknown")


@dataclass(frozen=True)
class Card:
    key: str
    url: str
    source: str = "unknown"
    lanes: tuple[str, ...] = ("unclassified",)
    band: str = "unknown"
    platform: str | None = None
    run_id: str | None = None  # originating run when it differs from the digest's run

    @classmethod
    def from_item(cls, item, *, key=None, source=None, run_id=None):
        return cls(key or item.canonical.canonical_id, public_url(item.job.url),
                   source or discovery_source(item),
                   tuple(dict.fromkeys(item.assessment.role_families)) or ("unclassified",),
                   item.decision.action_band.value, item.job.platform_key, run_id)


@dataclass
class LabelResult:
    added: int = 0
    duplicates: int = 0
    unknown: int = 0
    unmatched: bool = False  # authenticated reply with no resolvable digest yet


def enabled() -> bool:
    return CONFIG.feedback_reply.enabled or CONFIG.scorecard.enabled or CONFIG.scorecard.weekly_in_digest


def strip_codes(text: str) -> str:
    """Remove card codes whose bindings could not be stored: never show a
    code that a reply or the label command cannot resolve."""
    return re.sub(r"^• J[0-9]+ ", "• ", text, flags=re.M)


def code_entry(entry: str, number: int) -> str:
    return f"• J{number} {entry.removeprefix('• ')}"


def footer(digest_id: str) -> str:
    mode = "Reply" if CONFIG.feedback_reply.enabled else "CLI label"
    return f"{mode}: aN applied (J1 → a1), {_FOOTER} [digest:{digest_id}]"


def digest_key(channel: str, identity: str) -> str:
    return hashlib.sha256(f"{channel}:{identity}".encode()).hexdigest()[:24]


def finish_digest(body: str, *, weekly: str, digest_id: str | None) -> str:
    if weekly:
        body = body.rstrip() + "\n\n" + weekly + "\n"
    if digest_id:
        body = body.rstrip() + "\n\n" + footer(digest_id) + "\n"
    return body


# Display bindings and actions share one table. The same card may have a
# different code in the file and the email. Labels are unique across both.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS card_feedback (
    digest_id TEXT NOT NULL, digest_date TEXT NOT NULL, run_id TEXT NOT NULL,
    code TEXT NOT NULL, job_key TEXT NOT NULL, url TEXT NOT NULL, source TEXT NOT NULL,
    lanes TEXT NOT NULL, band TEXT NOT NULL, platform_key TEXT,
    envelope_id TEXT, message_id TEXT, visible INTEGER NOT NULL,
    ts TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, amount REAL, origin TEXT NOT NULL,
    PRIMARY KEY(digest_id,code,action,reason)
)
"""
_INSERT = """
INSERT OR IGNORE INTO card_feedback
    (digest_id,digest_date,run_id,code,job_key,url,source,lanes,band,platform_key,
     envelope_id,message_id,visible,ts,action,reason,amount,origin)
VALUES
    (:digest_id,:digest_date,:run_id,:code,:job_key,:url,:source,:lanes,:band,:platform_key,
     :envelope_id,:message_id,:visible,:ts,:action,:reason,:amount,:origin)
"""


class CardFeedback:
    def __init__(self, store: Store):
        self.store = store
        self.conn = store.conn
        self.conn.execute(_SCHEMA)
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS card_action ON card_feedback "
                          "(run_id,job_key,action,reason) WHERE action!='display'")
        self.conn.execute("CREATE INDEX IF NOT EXISTS card_date ON card_feedback(digest_date)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS card_message ON card_feedback(message_id)")

    def show(self, run_id: str, day: date, cards: list[Card], *, channel="file",
             envelope_id=None, message_id=None, visible=True) -> str:
        """Freeze bindings in rendered order, never by searching the job text."""
        identity = envelope_id or run_id
        if channel == "backfill":
            # An old digest has no run identifier. Preserve URL identity even
            # if a copy of the same day's file was subsequently rearranged.
            identity += json.dumps([card.url for card in cards])
        digest_id = digest_key(channel, identity)
        with transaction(self.conn):
            for index, card in enumerate(cards, 1):
                code = f"J{index}"
                self.conn.execute(_INSERT, dict(
                    digest_id=digest_id, digest_date=day.isoformat(), run_id=card.run_id or run_id,
                    code=code, job_key=card.key, url=public_url(card.url),
                    source=card.source, lanes=json.dumps(card.lanes), band=card.band,
                    platform_key=card.platform, envelope_id=envelope_id, message_id=message_id,
                    visible=int(visible), ts=datetime.now(timezone.utc).isoformat(),
                    action="display", reason="", amount=None, origin=channel,
                ))
            if self.bindings(digest_id) != [(card.key, public_url(card.url)) for card in cards]:
                raise ValueError("Conflicting card bindings for one digest")
        return digest_id

    def bindings(self, digest_id: str) -> list[tuple[str, str]]:
        return [tuple(row) for row in self.conn.execute(
            "SELECT job_key,url FROM card_feedback WHERE digest_id=? AND action='display' "
            "ORDER BY CAST(substr(code,2) AS INTEGER)", (digest_id,)
        )]

    def accept(self, envelope_id: str) -> None:
        """Drafts are resolvable only after the frozen envelope is accepted."""
        with transaction(self.conn):
            self.conn.execute("UPDATE card_feedback SET visible=1 WHERE envelope_id=?", (envelope_id,))

    def email_sent(self, digest_id: str, message_id: str) -> None:
        """A direct, non-outbox send used exactly the file digest."""
        with transaction(self.conn):
            self.conn.execute("UPDATE card_feedback SET message_id=? WHERE digest_id=?",
                              (message_id, digest_id))

    def label(self, digest_id: str, text: str, *, origin="cli", uid=None) -> LabelResult:
        labels, unknown = parse_labels(text)
        result = LabelResult(unknown=unknown)
        with transaction(self.conn):
            if uid and self.store.email_uid_seen(uid):
                return LabelResult()
            cards = {row["code"]: row for row in self.conn.execute(
                "SELECT * FROM card_feedback WHERE digest_id=? AND action='display' AND visible",
                (digest_id,),
            )}
            for label in labels:
                card = cards.get(f"J{label.number}")
                if card is None:
                    result.unknown += 1
                    continue
                row = dict(card)
                row.update(ts=datetime.now(timezone.utc).isoformat(), action=label.action,
                           reason=label.reason, amount=label.amount, origin=origin)
                if not self.conn.execute(_INSERT, row).rowcount:
                    result.duplicates += 1
                    continue
                result.added += 1
                token = f"n:{label.reason}" if label.action == "n" else label.action
                event = CONFIG.feedback.card_events.get(token)
                if event and event in CONFIG.feedback.events:
                    # A configured event is logged, not applied as verified
                    # evidence or a mutation of the operator's trust registry.
                    self.store.add_feedback(event, platform_key=card["platform_key"],
                                            job_id=card["job_key"], amount=label.amount,
                                            note=CARD_LABEL_NOTE, commit=False)
            if uid:
                self.store.mark_email_uid(uid, commit=False)
        return result


def parse_markdown(text: str) -> list[tuple[str, Card]]:
    """Pair a release card heading with its standalone URL, not a link in prose."""
    cards = []
    pending = None
    for line in text.splitlines():
        if line in {"Status updates", "Other matches (not full cards)", "Audit accounting:",
                    "📊 Run accounting", "Coverage updates"}:
            break
        if line.startswith("• "):
            if pending:
                raise ValueError("Incomplete card; refusing to shift its number")
            heading = line[2:]
            coded = re.match(r"J([1-9][0-9]*) (.+)", heading)
            if coded:
                if coded.group(1) != str(len(cards) + 1):
                    raise ValueError("Card numbers are not consecutive")
                heading = coded.group(2)
            band, separator, _ = heading.partition(" | ")
            if separator and heading.count(" | ") >= 2 and band.isupper():
                if band in {"WATCH", "CLOSED", "SKIP", "HISTORICAL LEAD"}:
                    continue
                pending = (heading, band.lower())
            elif coded:
                # Coded V3 and V4 cards use another heading format.
                pending = (heading, "unknown")
            continue
        if pending and re.fullmatch(r"\s+https?://\S+", line):
            url = public_url(line.strip())
            parts = urlsplit(url)
            if not parts.hostname or "@" in parts.netloc:
                raise ValueError("Invalid card URL")
            heading, band = pending
            cards.append((heading, Card(url, url, band=band)))
            pending = None
    if pending:
        raise ValueError("Incomplete card; refusing to shift its number")
    return cards


def label_digest(path: Path, tokens: list[str]) -> None:
    from contextlib import closing
    try:
        match = re.fullmatch(r"digest_([0-9]{8})\.md", path.name)
        if not match:
            raise ValueError
        day = datetime.strptime(match.group(1), "%Y%m%d").date()
        text = path.read_text(encoding="utf-8-sig")
        entries = parse_markdown(text)
    except (ValueError, OSError):
        raise SystemExit("Expected a complete digest_YYYYMMDD.md with one URL per card.") from None
    if not entries:
        print("No job cards in this digest.")
        return
    for index, (heading, card) in enumerate(entries, 1):
        print(f"{index}. {heading}\n   {card.url}")
    try:
        if tokens:
            answer = " ".join(tokens)
        elif sys.stdin.isatty():
            answer = input("Labels (e.g. a1 s2 n3:pay), or Enter to cancel: ")
        else:
            answer = sys.stdin.read()
    except (EOFError, OSError):
        return
    if not answer.strip():
        return
    with closing(Store()) as store:
        feedback = CardFeedback(store)
        cards = [card for _, card in entries]
        tag = re.search(r"\[digest:([0-9a-f]{24})\]\s*$", text)
        if tag:
            digest_id = tag.group(1)
            if [url for _, url in feedback.bindings(digest_id)] != [card.url for card in cards]:
                raise SystemExit("Digest no longer matches its stored codes; nothing recorded.")
        elif re.search(r"^• J[0-9]+ ", text, re.M):
            raise SystemExit("Missing digest reference; nothing recorded.")
        else:
            digest_id = feedback.show(f"backfill:{day}", day, cards, channel="backfill")
        result = feedback.label(digest_id, answer)
    print(f"Labels: added={result.added} duplicates={result.duplicates} unknown={result.unknown}")
