"""Presentation-only routing for repeated signup pages, not hiring decisions."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from itertools import groupby
import json
import logging
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

from .config import CONFIG
from .join import load_checklist
from .trust.registry import default_matcher
from .v41.provenance import _norm, public_url

log = logging.getLogger(__name__)


def _url(value):
    """Ignore tracking and trailing slashes; never collapse distinct posting IDs."""
    if not isinstance(value, str):
        return ""
    parts = urlsplit(public_url(value))
    if not parts.hostname or parts.username is not None:
        return ""
    return urlunsplit(parts._replace(path=parts.path.rstrip("/")))


def _keys(platform, url, title):
    if not platform or not url:
        return
    yield platform, "url", url
    # One marketplace's unrelated clients can use identical headings.
    if platform == "upwork" and "/freelance-jobs/apply/" in url:
        return
    # Keep language names, project identifiers, digits, and non-ASCII scripts.
    cleaned = _norm(title)
    decoration = (r"(?:(?:new|updated|reposted)(?: posting)?|remote|"
                  r"(?:now )?hiring(?: now)?|apply (?:now|today))")
    cleaned = re.sub(rf"^(?:{decoration} )+", "", cleaned)
    cleaned = re.sub(rf"(?: {decoration})+$", "", cleaned)
    if cleaned:
        yield platform, "title", cleaned


def sent_marker(path: Path) -> Path:
    """Written beside a V3 digest file after at least one channel accepted it."""
    return path.with_suffix(".sent")


def _saved_cards(text):
    """Read full card lines only. Never count checklist, overflow or status links."""
    if not re.match(r"^(?:🐕\s*)?jobhound\b", text, re.I):
        return
    title = company = ""
    for line in text.splitlines():
        if line.startswith(("Status updates", "Coverage updates", "Other matches",
                            "Audit accounting:", "📊 Run accounting", "📋 Join next")):
            break
        if line.startswith("• "):
            title = company = ""
            heading = re.sub(r"^(?:J[0-9]+ )?(?:\[[A-Z_]+\] )?", "", line[2:])
            band, sep, detail = heading.partition(" | ")
            if sep and " — " not in band and " | " in detail:
                if band in {"APPLY", "VERIFY", "PRIMARY"}:
                    title, _, company = detail.rpartition(" | ")
            elif " — " in band:  # coded or uncoded V3/V4.2 entry
                title, _, company = band.rpartition(" — ")
        elif title and company and re.fullmatch(r"\s+https?://\S+", line):
            yield company, title, _url(line.strip())
            title = company = ""


# Resolve the job as it looked in its own run. A current canonical row or a
# successful receipt for a coverage/status update is not a previous full card.
_HISTORY = """
SELECT j.run_id, j.canonical_id, r.as_of, j.canonical_url, j.decision_json,
       o.normalized_url, o.normalized_job_json
  FROM run_jobs j JOIN runs r USING(run_id)
  JOIN job_observations m USING(run_id, canonical_id)
  JOIN observations o ON o.run_id=m.run_id AND o.observation_id=m.observation_id
  LEFT JOIN (SELECT DISTINCT run_id,canonical_id FROM notification_events
              WHERE success=1 AND channel IN ('email','telegram')) n USING(run_id, canonical_id)
 WHERE r.status='complete' AND julianday(r.as_of)<julianday(?)
   AND j.action_band IN ('primary','verify')
   AND (n.run_id IS NOT NULL OR instr(j.decision_json, '"join:')>0)
 ORDER BY j.run_id, j.canonical_id
"""


class Evergreen:
    """Union file and receipt history without a new display database."""

    def __init__(self, *, today: date, directory: Path | None, conn=None, as_of=None):
        self.threshold = CONFIG.evergreen_routing.min_prior_digests
        self.matcher = default_matcher()
        self.signups = defaultdict(set)
        self.checklist = set()
        try:
            entries = load_checklist()
        except Exception as exc:  # noqa: BLE001 - hand-edited YAML must never stop a run
            log.warning("join checklist unreadable (%s); signup-link routing skipped", type(exc).__name__)
            entries = []
        for entry in entries:
            self.checklist.add(entry.key)
            if url := _url(entry.signup_url):
                self.signups[url].add(entry.key)
        self.shown = defaultdict(set)
        self.known = set()
        if conn is not None:
            # Delivery receipts are authoritative. A saved digest file may be a
            # dry run, a full preview or a failed send, so it never counts here.
            self._receipts(conn, as_of)
        elif directory is not None:
            self._files(directory, today)

    def _receipts(self, conn, as_of):
        rows = conn.execute(_HISTORY, (as_of.isoformat(),))
        for (run_id, _), group in groupby(rows, lambda row: (row["run_id"], row["canonical_id"])):
            identities = set()
            try:
                for row in group:
                    job = json.loads(row["normalized_job_json"])
                    url = _url(row["canonical_url"])
                    if not url or url != _url(row["normalized_url"] or job["url"]):
                        continue
                    platform = job.get("platform_key") or self.matcher.match(job.get("company"))
                    identities.add((platform, url, job["title"]))
                if len(identities) != 1:
                    continue
                platform, url, title = identities.pop()
                decision = json.loads(row["decision_json"])
                if (decision.get("lifecycle", "active") != "active"
                        or decision.get("next_action", "verify") not in {"apply", "verify"}):
                    continue
                transition = decision.get("notification_transition", "")
                day = datetime.fromisoformat(row["as_of"]).astimezone().date()
                for key in _keys(platform, url, title):
                    if transition == f"join:{platform}":
                        self.known.add(key)  # routed before; never count this as a display
                    elif not transition.startswith("join:"):
                        self.shown[key].add((day, run_id))
            except (ValueError, TypeError, KeyError, AttributeError):
                continue  # incomplete historical identity cannot justify suppression

    def _files(self, directory, today):
        for path in directory.glob("digest_????????.md"):
            try:
                day = datetime.strptime(path.stem, "digest_%Y%m%d").date()
                if day >= today or path.is_symlink() or not path.is_file():
                    continue
                # V3 keeps no receipts: count a file only once a push succeeded.
                if not sent_marker(path).is_file():
                    continue
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, ValueError):
                continue
            for company, title, url in _saved_cards(text):
                for key in _keys(self.matcher.match(company), url, title):
                    # The saved daily file and the same day's accepted email
                    # may have different card order, but are not two digests.
                    if not any(seen == day for seen, _ in self.shown[key]):
                        self.shown[key].add((day, "file"))

    def route(self, job):
        platform = job.platform_key or self.matcher.match(job.company)
        url = _url(job.url)
        matches = self.signups.get(url, set())
        if platform in matches:
            return platform
        if not platform and len(matches) == 1:
            return next(iter(matches))
        for key in _keys(platform, url, job.title):
            if key in self.known or len(self.shown[key]) >= self.threshold:
                return platform
        return None


# Real improvements to a job the user already saw are never hidden.
_VISIBLE_UPDATES = {"promoted", "pay_resolved"}


def route_cards(result, conn, *, directory=None, annotated=False):
    """Keep decisions and operator work intact; change only presentation.

    ``annotated`` means notification transitions were computed for this run:
    then an unchanged item ("none") is not relabelled, since nothing would be
    shown for it anyway and the routed-page note must not count it.
    """
    if not CONFIG.evergreen_routing.enabled:
        return
    cutoff = result.metadata.as_of
    rules = Evergreen(today=cutoff.astimezone().date(), directory=directory, conn=conn, as_of=cutoff)
    for item in result.evaluated:
        decision = item.decision
        transition = decision.notification_transition
        if transition in _VISIBLE_UPDATES or (annotated and transition == "none"):
            continue
        if (decision.action_band.value == "reject" or decision.lifecycle != "active"
                or decision.next_action not in {"apply", "verify"}
                or (item.canonical.outcome_projection and item.canonical.outcome_projection.has_action_facts())):
            continue
        if platform := rules.route(item.job):
            decision.notification_transition = "join:" + platform


def routed(item):
    return item.decision.notification_transition.startswith("join:")


def checklist_note(count):
    return f"Standing pages routed to the checklist: {count}. Review with python run.py join show."
