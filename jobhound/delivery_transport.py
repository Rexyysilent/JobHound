"""Opt-in digest transport, sharing the outbox transaction and frozen payloads.

One email is one envelope; Telegram has individually acknowledged parts.
Provider acceptance is not inbox arrival. Ambiguous sends NEVER auto-retry.
No production migration, scheduler hook, or automatic backlog drain lives here.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime
from types import SimpleNamespace

from .delivery_outbox import Destination, clock, transaction

log = logging.getLogger(__name__)
from .notify.receipt import DeliveryReceipt

_SCHEMA = """
CREATE TABLE delivery_envelopes(
 id TEXT PRIMARY KEY, workspace TEXT NOT NULL, profile TEXT NOT NULL,
 channel TEXT NOT NULL, destination TEXT NOT NULL, body TEXT NOT NULL,
 body_hash TEXT NOT NULL, status TEXT NOT NULL, token TEXT, lease_until REAL,
 created REAL NOT NULL);
CREATE TABLE delivery_envelope_items(
 intent INTEGER PRIMARY KEY REFERENCES delivery_intents(id),
 envelope TEXT NOT NULL REFERENCES delivery_envelopes(id));
CREATE TABLE delivery_parts(
 envelope TEXT NOT NULL REFERENCES delivery_envelopes(id), ordinal INTEGER NOT NULL,
 body TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 available REAL NOT NULL, PRIMARY KEY(envelope,ordinal));
CREATE TABLE delivery_part_events(
 id INTEGER PRIMARY KEY, envelope TEXT NOT NULL, ordinal INTEGER NOT NULL,
 attempt INTEGER NOT NULL, event TEXT NOT NULL, evidence TEXT NOT NULL,
 created REAL NOT NULL, FOREIGN KEY(envelope,ordinal) REFERENCES delivery_parts(envelope,ordinal));
CREATE TRIGGER delivery_parts_evidence_no_update BEFORE UPDATE ON delivery_part_events
 BEGIN SELECT RAISE(ABORT,'part evidence is append-only'); END;
CREATE TRIGGER delivery_parts_evidence_no_delete BEFORE DELETE ON delivery_part_events
 BEGIN SELECT RAISE(ABORT,'part evidence is append-only'); END;
CREATE TRIGGER delivery_envelope_frozen BEFORE UPDATE OF id,workspace,profile,channel,destination,body,body_hash ON delivery_envelopes
 BEGIN SELECT RAISE(ABORT,'envelope is frozen'); END;
CREATE TRIGGER delivery_part_frozen BEFORE UPDATE OF envelope,ordinal,body ON delivery_parts
 BEGIN SELECT RAISE(ABORT,'part is frozen'); END;
CREATE TRIGGER delivery_mapping_frozen BEFORE UPDATE ON delivery_envelope_items
 BEGIN SELECT RAISE(ABORT,'envelope membership is frozen'); END;
CREATE TRIGGER delivery_mapping_no_delete BEFORE DELETE ON delivery_envelope_items
 BEGIN SELECT RAISE(ABORT,'envelope membership is frozen'); END;
"""


def _telegram_parts(body):
    """Telegram message parts, with an (i/n) prefix when the body is split.
    Shared by prepare() and dispatch_envelope()'s frozen-part integrity check."""
    from .notify.telegram import _chunk
    chunks = _chunk(body)
    return [f'({i+1}/{len(chunks)})\n' + chunk for i, chunk in enumerate(chunks)] if len(chunks) > 1 else chunks


def plan_dispatch(ready, current, *, limit):
    """Envelopes to attempt for ONE destination this run, oldest first.

    Retries of provably unsent envelopes come first, but one slot is always
    kept for today's envelope so a destination's backlog can delay only its
    own retries, never today's digest. Callers plan each destination
    separately, so a failing channel cannot starve a healthy one.
    """
    older = [envelope for envelope in ready if envelope != current]
    if current is None:
        return older[:limit]
    return older[:max(0, limit - 1)] + [current]


def _subject_line(card_count, status_count, now):
    """The first line, which becomes the email subject. Gmail silently dropped
    the 2026-10-01 digest twice under the old fixed subject while the same body
    with any other subject arrived, so each day's subject is distinct."""
    # The machine's fixed UTC offset: Windows cannot localise tiny test epochs.
    local = datetime.now().astimezone().tzinfo
    when = datetime.fromtimestamp(now, local) if now is not None else datetime.now(local)
    day = f"{when:%a} {when.day} {when:%b %Y}"
    if card_count:
        return f"JobHound — {card_count} job card{'s' if card_count != 1 else ''}, {day}"
    if status_count:
        return f"JobHound — {status_count} job status update{'s' if status_count != 1 else ''}, {day}"
    return f"JobHound — source updates only, {day}"


def _job_status_entry(item):
    """Present a parked/closed revision without advertising it as a new action."""
    from .v41.provenance import public_url
    decision, assessment = item.decision, item.assessment
    reason = assessment.lifecycle_reason or decision.terminal_reason or decision.lifecycle
    label = ('CLOSED' if decision.lifecycle == 'closed'
             else 'SKIP' if decision.action_band.value == 'reject'
             else 'HISTORICAL LEAD' if reason == 'historical_buyer_request'
             else 'WATCH')
    next_step = decision.next_step
    if decision.next_action in {'apply', 'verify'} or not next_step:
        next_step = ('Await new evidence before reconsidering this lead.' if label in {'WATCH', 'HISTORICAL LEAD'}
                     else 'Do not act on this record unless the blocking evidence changes.')
    return '\n'.join([
        f"• {label} | {item.job.title} | {item.job.company or 'Employer unverified'}",
        f"  Status: {reason.replace('_', ' ')}.",
        f"  Next: {next_step}",
        f"  {public_url(item.job.url)}",
    ])


def render_envelope(rows, *, now=None, cards=None, origins=None):
    """Reuse the release card renderer, not a new scoring/filtering policy."""
    from .models import Job
    from .v41.models import Assessment, Decision
    from .v41.digest import _release_entry, compact_coverage
    from .v41.provenance import sanitize_payload
    sections = {'Apply / act first': [], 'Worth a bounded check': [],
                'Status updates': [], 'Coverage updates': []}
    rendered_cards = {'Apply / act first': [], 'Worth a bounded check': []}
    payloads = [sanitize_payload(json.loads(row['payload'])) for row in rows]
    handoff = any(payload.get('kind') in {'handoff_card', 'handoff_status'} for payload in payloads)
    if handoff:
        from .handoff_signal import SIGNAL_SCHEMA, compact_status
        lanes = Counter()
        for payload in payloads:
            if payload.get('kind') == 'coverage':
                continue
            if payload.get('signal_schema') != SIGNAL_SCHEMA or payload.get('kind') not in {'handoff_card', 'handoff_status'}:
                raise ValueError('handoff envelope cannot mix legacy opportunity payloads')
            lane = payload.get('signal_lane')
            if lane not in {'action', 'verify', 'status'} or (payload['kind'] == 'handoff_status') != (lane == 'status'):
                raise ValueError('invalid handoff presentation lane')
            lanes[lane] += 1
        if lanes['action'] > 5 or lanes['verify'] > 2 or lanes['status'] > 3:
            raise ValueError('handoff envelope exceeds bounded action/status limits')
    for row, payload in zip(rows, payloads):
        if payload.get('kind') == 'coverage':
            health = payload['health']
            scope = health.get('stage') or 'discovery'
            if health.get('transport_host'):
                scope += ' / ' + health['transport_host']
            sections['Coverage updates'].append(
                f"{health.get('source', 'source')} [{scope}]: {health.get('status', 'unknown')} "
                f"({health.get('error_type') or 'no error type'}). Not a claim that jobs closed.")
            continue
        if payload.get('kind') == 'handoff_status':
            sections['Status updates'].append(compact_status(payload))
            continue
        item = SimpleNamespace(job=Job.model_validate(payload['job']),
            assessment=Assessment.model_validate(payload['assessment']),
            decision=Decision.model_validate(payload['decision']))
        decision = item.decision
        section = ('Apply / act first' if payload.get('kind') == 'handoff_card' and payload.get('signal_lane') == 'action'
                   else 'Status updates' if decision.lifecycle != 'active' or decision.action_band.value == 'reject'
                   else 'Apply / act first' if decision.action_band.value == 'primary'
                   else 'Worth a bounded check')
        entry = _job_status_entry(item) if section == 'Status updates' and not handoff else _release_entry(item)
        if payload.get('kind') == 'handoff_card' and decision.next_action == 'start_allocated_task':
            plan = item.assessment.account_state.get('_reviewed_work_action') or {}
            terms = plan.get('terms')
            if isinstance(terms, dict):
                entry += f"\n  Reviewed allocated-work terms: {terms['currency']} {terms['amount']} per {terms['unit'].replace('_', ' ')}."
        if cards is not None and section in rendered_cards:
            from .card_feedback import Card
            rendered_cards[section].append(Card.from_item(
                item, key=payload["canonical_id"],
                source=payload.get("discovery_source") or item.job.source,
                # A backlog card belongs to the run that produced it, so the
                # same exposure in that run's file and in this email is one.
                run_id=(origins or {}).get(row['revision']),
            ))
        sections[section].append(entry)
    card_count = len(sections['Apply / act first']) + len(sections['Worth a bounded check'])
    lines = [_subject_line(card_count, len(sections['Status updates']), now),
             'JobHound V6 digest. Frozen queue selection; provider acceptance does not establish inbox arrival.', '']
    for name, entries in sections.items():
        if entries:
            if name == 'Coverage updates':
                entries = compact_coverage(entries)
            if cards is not None and name in rendered_cards:
                from .card_feedback import code_entry
                entries = [code_entry(entry, n) for n, entry in enumerate(entries, len(cards) + 1)]
                cards.extend(rendered_cards[name])
            separator = '\n' if handoff and name == 'Status updates' else '\n\n'
            lines.extend([name, '', separator.join(entries), ''])
    return '\n'.join(lines)


OVERFLOW_PER_EMPLOYER = 5
OVERFLOW_EMAIL_LINES = 40


def is_card_payload(payload):
    """A job card (not a status update or coverage line), as render_envelope files it."""
    if isinstance(payload, dict) and payload.get('kind') in {'handoff_card', 'handoff_status'}:
        return payload['kind'] == 'handoff_card'
    decision = payload.get('decision') if isinstance(payload, dict) else None
    return (payload.get('kind') != 'coverage' and isinstance(decision, dict)
            and decision.get('lifecycle') == 'active' and decision.get('action_band') != 'reject')


def render_job_summary(ledger, *, carded_here, card_states):
    """Email candidate accounting plus the matches the digest caps left out.

    `carded_here` counts the cards actually in this email, which can include
    cards left pending by an earlier run. `card_states` are the current
    statuses of this run's selected card intents when the email is frozen:
    production adopts pre-V6 duplicates (accepted) before rendering, so
    those are suppressed, not awaiting review.
    """
    counts = ledger['counts']
    plural = '' if carded_here == 1 else 's'
    lines = [f"\nThis email carries {carded_here} job card{plural} (it can include cards "
             "left pending by an earlier run)."]
    cards = ledger.get('cards')
    overflow = ledger.get('overflow')
    listed = cards['listed'] if cards is not None else counts.get('overflow_cards', 0)
    if cards is not None:
        suppressed = card_states.get('accepted', 0)
        held = card_states.get('legacy_hold', 0)
        parts = [f"{cards['selected'] - suppressed - held} newly queued"]
        if suppressed:
            parts.append(f"{suppressed} suppressed as already sent before V6")
        if held:
            parts.append(f"{held} held for legacy review")
        parts += [f"{listed} listed below",
                  f"{cards['already_recorded']} already queued or sent in an earlier run"]
        lines.insert(0, f"\nCandidates this run: {cards['eligible']} matched; {', '.join(parts)}.")
        lines[1] = lines[1].lstrip('\n')
    # Reports staged before card accounting existed make no run-level claims.
    if overflow is None:
        if listed:
            lines.append(f"{listed} more matched candidates are in the local run audit.")
        return '\n'.join(lines) + '\n'
    if not overflow:
        return '\n'.join(lines) + '\n'
    lines += ['', 'Other matches (not full cards)', '']
    per_employer, hidden, shown = {}, {}, 0
    for entry in overflow:
        employer = entry.get('company') or entry.get('host') or 'unknown employer'
        if per_employer.get(employer, 0) >= OVERFLOW_PER_EMPLOYER or shown >= OVERFLOW_EMAIL_LINES:
            hidden[employer] = hidden.get(employer, 0) + 1
            continue
        per_employer[employer] = per_employer.get(employer, 0) + 1
        shown += 1
        where = (f"{entry['host']} ({entry.get('source') or 'source unknown'}) {entry['url']}"
                 if entry.get('url') else f"({entry.get('source') or 'source unknown'}) URL unavailable")
        lines.append(f"• {str(entry.get('band') or '').upper()} | {entry.get('title')} | "
                     f"{employer} · {where}")
    for employer, number in hidden.items():
        if employer in per_employer:
            lines.append(f"+ {number} more from {employer}")
    others = sum(n for e, n in hidden.items() if e not in per_employer)
    unlisted = listed - len(overflow)
    if others or unlisted:
        lines.append(f"+ {others + unlisted} more matched candidates in the local run audit")
    return '\n'.join(lines) + '\n'


class DigestTransport:
    # The isolated delivery trial binds a pre-existing transport via __new__
    # so its read-only preview never runs schema initialization.
    feedback = None
    weekly = ""

    def __init__(self, outbox, *, feedback=None, weekly=""):
        self.box, self.conn = outbox, outbox.conn
        self.feedback, self.weekly = feedback, weekly
        with transaction(self.conn):
            version = self.conn.execute("SELECT value FROM delivery_meta WHERE key='transport_version'").fetchone()
            if version and version[0] != '1':
                raise ValueError('unsupported transport schema')
            if not version:
                statement = ''
                for line in _SCHEMA.splitlines(True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        self.conn.execute(statement)
                        statement = ''
                self.conn.execute("INSERT INTO delivery_meta VALUES('transport_version','1')")
        if feedback is not None:
            self._measure(self._recover_visibility)

    def _measure(self, call, *args, **kwargs):
        """Card measurement is optional: an error there never blocks delivery.

        An interrupted visibility update is retried by the recovery pass the
        next time a transport opens. Only the error type is logged.
        """
        try:
            return call(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - any measurement failure
            log.warning("card feedback skipped: %s", type(exc).__name__)
            return None

    def _recover_visibility(self):
        # Receipt and feedback stores are separate. Recover an interrupted
        # visibility update (or a manual reconciliation) without resending.
        pending = self.feedback.conn.execute(
            "SELECT DISTINCT envelope_id FROM card_feedback WHERE NOT visible AND envelope_id IS NOT NULL"
        ).fetchall()
        for (envelope,) in pending:
            accepted = self.conn.execute(
                "SELECT 1 FROM delivery_envelopes WHERE id=? AND workspace=? AND profile=? AND status='accepted'",
                (envelope, self.box.workspace, self.box.profile),
            ).fetchone()
            if accepted:
                self.feedback.accept(envelope)

    def _owned(self, envelope):
        row = self.conn.execute('SELECT * FROM delivery_envelopes WHERE id=? AND workspace=? AND profile=?',
            (envelope, self.box.workspace, self.box.profile)).fetchone()
        if row is None:
            raise ValueError('envelope outside owner')
        return row

    def _items(self, envelope):
        return [self.box._owned(row[0]) for row in self.conn.execute(
            'SELECT intent FROM delivery_envelope_items WHERE envelope=? ORDER BY intent', (envelope,))]

    def _parts(self, envelope):
        return self.conn.execute('SELECT * FROM delivery_parts WHERE envelope=? ORDER BY ordinal', (envelope,)).fetchall()

    def _event(self, part, event, evidence, now):
        self.conn.execute('''INSERT INTO delivery_part_events(envelope,ordinal,attempt,event,evidence,created)
            VALUES(?,?,?,?,?,?)''', (part['envelope'], part['ordinal'], part['attempts'], event, evidence, clock(now)))

    def _preparable(self, row, destination, now):
        """The single acceptance rule shared by prepare() and deliverable_intents()."""
        current = self.box.current_revision(row['subject'])
        busy = self.conn.execute('''SELECT 1 FROM delivery_intents i JOIN delivery_revisions r ON r.id=i.revision
            WHERE r.workspace=? AND r.profile=? AND r.subject=? AND i.channel=? AND i.destination=?
            AND i.status IN ('leased','sending','uncertain','legacy_hold')''',
            (self.box.workspace, self.box.profile, row['subject'], destination.channel, destination.key)).fetchone()
        return not (row['channel'] != destination.channel or row['destination'] != destination.key
                    or row['status'] != 'pending' or row['revision'] != current
                    or row['available'] > clock(now) or busy or self.box._subject_reserved(row)
                    or self.conn.execute('SELECT 1 FROM delivery_envelope_items WHERE intent=?', (row['id'],)).fetchone())

    def deliverable_intents(self, destination, *, now, limit=100):
        """Pending intents prepare() would accept, oldest first, from any run.

        Selecting from the store (not only this run's report) means intents
        left over by a cap or a temporarily reserved job are sent later
        instead of dropping out of every later ledger.
        """
        if not isinstance(destination, Destination):
            raise ValueError('validated destination required')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('intent limit must be 1..100')
        now = clock(now)
        ready = []
        for (intent_id,) in self.conn.execute(
                '''SELECT i.id FROM delivery_intents i JOIN delivery_revisions r ON r.id=i.revision
                   WHERE r.workspace=? AND r.profile=? AND i.channel=? AND i.destination=?
                   AND i.status='pending' ORDER BY i.id''',
                (self.box.workspace, self.box.profile, destination.channel, destination.key)).fetchall():
            if self._preparable(self.box._owned(intent_id), destination, now):
                ready.append(intent_id)
                if len(ready) == limit:
                    break
        return ready

    def expire_leases(self, destination, *, now):
        """Expire leases a crashed run left behind; claim() only expires its own."""
        now = clock(now)
        with transaction(self.conn):
            for (envelope,) in self.conn.execute(
                    '''SELECT id FROM delivery_envelopes WHERE workspace=? AND profile=?
                       AND channel=? AND destination=? AND status='leased' AND lease_until<=?''',
                    (self.box.workspace, self.box.profile, destination.channel, destination.key, now)).fetchall():
                self._expire(envelope, now)

    def prepare(self, destination, intent_ids, *, now, summary_run_id=None):
        """Exact reviewed intent IDs only. No implicit draining of older pending mail."""
        ids = list(intent_ids)
        if (not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids)
                or any(type(i) is not int or i < 1 for i in ids)):
            raise ValueError('select 1..100 unique intent IDs')
        with transaction(self.conn):
            rows = [self.box._owned(i) for i in ids]
            for row in rows:
                if not self._preparable(row, destination, now):
                    raise ValueError('intent is stale, held, reserved, unavailable, or has a different destination')
            envelope = uuid.uuid4().hex
            cards = [] if self.feedback is not None else None
            origins = None
            if cards is not None:
                origins = {rev: run for rev, run in self.conn.execute(
                    'SELECT id,run_id FROM delivery_revisions WHERE id IN (%s)' % ','.join('?' * len(rows)),
                    [row['revision'] for row in rows])}
            body = render_envelope(rows, now=now, cards=cards, origins=origins)
            if summary_run_id is not None:
                from .delivery_outbox import identifier
                identifier(summary_run_id, 'staged run')
                record = self.conn.execute('SELECT report FROM delivery_runs WHERE workspace=? AND profile=? AND run_id=?',
                    (self.box.workspace,self.box.profile,summary_run_id)).fetchone()
                if record is None:
                    raise ValueError('coverage summary requires a staged run in this namespace')
                report = json.loads(record[0])
                ledger = next((d for d in report['destinations']
                               if d['channel']==destination.channel and d['destination']==destination.key), None)
                if ledger is None:
                    raise ValueError('coverage summary destination mismatch')
                coverage = ledger['coverage']
                keys = ('unchanged_or_healthy','already_recorded','selected','overflow','policy_review')
                if (any(type(coverage.get(k)) is not int or coverage[k]<0 for k in ('total',*keys))
                        or coverage['total'] != sum(coverage[k] for k in keys)):
                    raise ValueError('coverage summary ledger does not reconcile')
                card_states = {}
                for intent in ledger.get('card_intent_ids', []):
                    row = self.conn.execute('SELECT status FROM delivery_intents WHERE id=?',
                                            (intent,)).fetchone()
                    if row is not None:
                        card_states[row[0]] = card_states.get(row[0], 0) + 1
                carded_here = sum(is_card_payload(json.loads(row['payload'])) for row in rows)
                body += render_job_summary(ledger, carded_here=carded_here, card_states=card_states)
                body += (f"\nSource-health audit ({summary_run_id}): {coverage['total']} source scopes "
                         f"(data sources, not jobs); {coverage['unchanged_or_healthy']} healthy/unchanged, "
                         f"{coverage['already_recorded']} already reported, {coverage['selected']} shown above, "
                         f"{coverage['overflow']} deferred by the status cap, "
                         f"{coverage['policy_review']} held for policy review.\n"
                         "Deferred/held source updates are not individually delivered here; full details remain in the local run audit.\n")
                provenance = report.get('provenance')
                if isinstance(provenance, dict):
                    hashes = []
                    for key, label in (('code_sha256', 'code'), ('config_hash', 'config')):
                        value = provenance.get(key)
                        # Existing run config hashes are 16-character SHA-256
                        # prefixes; the runtime code hash contains all 64.
                        lengths = (16, 64) if key == 'config_hash' else (64,)
                        if (isinstance(value, str) and len(value) in lengths
                                and all(c in '0123456789abcdef' for c in value)):
                            hashes.append(f"{label} {value[:12]}")
                    if hashes:
                        body += "Run fingerprints (SHA-256 prefixes): " + "; ".join(hashes) + ".\n"
            if self.feedback is not None:
                from .card_feedback import digest_key, finish_digest, strip_codes
                bound = False
                if cards:
                    from .notify.email import digest_message_id
                    message_id = digest_message_id(f"{envelope}:0") if destination.channel == "email" else None
                    day = datetime.fromtimestamp(now, datetime.now().astimezone().tzinfo).date()
                    # Bind before freezing the body. If binding fails, send the
                    # digest without codes rather than codes nobody can resolve.
                    bound = self._measure(self.feedback.show, summary_run_id or envelope, day, cards,
                                          channel=destination.channel, envelope_id=envelope,
                                          message_id=message_id, visible=False) is not None
                if not bound:
                    body = strip_codes(body)
                body = finish_digest(body, weekly=self.weekly,
                                     digest_id=digest_key(destination.channel, envelope) if bound else None)
            if len(body.encode()) > 128 * 1024:
                raise ValueError('digest exceeds 128 KiB; select fewer intents')
            if destination.channel == 'telegram':
                parts = _telegram_parts(body)
            elif destination.channel == 'email':
                parts = [body]
            else:
                raise ValueError('unsupported channel')
            if len(parts) > 32:
                raise ValueError('digest exceeds 32 parts')
            self.conn.execute('INSERT INTO delivery_envelopes VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (envelope, self.box.workspace, self.box.profile, destination.channel, destination.key,
                 body, hashlib.sha256(body.encode()).hexdigest(), 'pending', None, None, clock(now)))
            self.conn.executemany('INSERT INTO delivery_envelope_items VALUES(?,?)', [(i, envelope) for i in ids])
            self.conn.executemany('INSERT INTO delivery_parts VALUES(?,?,?,\'pending\',0,?)',
                [(envelope, i, part, now) for i, part in enumerate(parts)])
            return envelope

    def inspect(self, envelope):
        row = dict(self._owned(envelope))
        row['parts'] = [dict(part) for part in self._parts(envelope)]
        row['intents'] = [item['id'] for item in self._items(envelope)]
        return row

    def ready_envelopes(self, destination, *, now, limit=4):
        """Return a bounded retry queue containing only provably unsent work.

        Uncertain, failed, cancelled and accepted envelopes are intentionally
        absent. ``claim`` remains the authority for freshness and ownership;
        it cancels an obsolete pending envelope rather than sending it.
        """
        if not isinstance(destination, Destination):
            raise ValueError('validated destination required')
        now = clock(now)
        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError('envelope limit must be 1..16')
        return [row['id'] for row in self.conn.execute(
            '''SELECT e.id FROM delivery_envelopes e
               WHERE e.workspace=? AND e.profile=? AND e.channel=?
               AND e.destination=? AND e.status='pending'
               AND EXISTS(
                 SELECT 1 FROM delivery_parts p
                 WHERE p.envelope=e.id AND p.status='pending' AND p.available<=?
               )
               ORDER BY e.created,e.id LIMIT ?''',
            (self.box.workspace, self.box.profile, destination.channel,
             destination.key, now, limit),
        ).fetchall()]

    def _set_intents(self, envelope, status, *, now):
        for item in self._items(envelope):
            # A newer revision superseded it (or it was already delivered):
            # an envelope's lease/abandon state must not make it look live.
            if item['status'] in {'superseded', 'accepted'}:
                continue
            self.box._event(item['id'], 'envelope_' + status, evidence=envelope, now=now)
            self.conn.execute('UPDATE delivery_intents SET status=?,token=NULL,lease_until=NULL WHERE id=?',
                              (status, item['id']))

    def _state(self, envelope, status):
        self.conn.execute('UPDATE delivery_envelopes SET status=?,token=NULL,lease_until=NULL WHERE id=?', (status, envelope))

    def _expire(self, envelope, now):
        row = self._owned(envelope)
        if row['status'] == 'leased' and row['lease_until'] <= now:
            sending = [p for p in self._parts(envelope) if p['status'] == 'sending']
            for part in sending:
                self.conn.execute("UPDATE delivery_parts SET status='uncertain' WHERE envelope=? AND ordinal=?", (envelope, part['ordinal']))
                self._event(part, 'uncertain', 'lease_expired', now)
            status = 'uncertain' if sending else 'pending'
            self._state(envelope, status)
            self._set_intents(envelope, status, now=now)

    def _current(self, envelope):
        return all(item['revision'] == self.box.current_revision(item['subject']) for item in self._items(envelope))

    def _stale(self, envelope, now):
        if self._current(envelope):
            return False
        # Partial or possibly delivered obsolete envelopes need manual resolution.
        partial = any(p['status'] in {'accepted','sending','uncertain'} for p in self._parts(envelope))
        self._state(envelope, 'uncertain' if partial else 'cancelled')
        if partial:
            self._set_intents(envelope, 'uncertain', now=now)
        else:
            for item in self._items(envelope):
                current = self.box.current_revision(item['subject'])
                state = 'pending' if item['revision'] == current else 'superseded'
                self.conn.execute('UPDATE delivery_intents SET status=?,token=NULL,lease_until=NULL WHERE id=?', (state,item['id']))
                self.box._event(item['id'], 'envelope_cancelled', evidence=envelope, now=now)
            # Keep historic mapping; an operator can explicitly abandon/reprepare,
            # never silently expand the old frozen envelope.
        return True

    def claim(self, envelope, destination, *, now, lease_seconds=180):
        now, lease_seconds = clock(now), clock(lease_seconds)
        if not 1 <= lease_seconds <= 3600:
            raise ValueError('lease must be 1..3600 seconds')
        with transaction(self.conn):
            self._expire(envelope, now)
            row = self._owned(envelope)
            if (row['channel'],row['destination']) != (destination.channel,destination.key):
                raise ValueError('configured sender/destination differs from frozen envelope')
            if row['status'] != 'pending' or self._stale(envelope, now):
                return None
            for item in self._items(envelope):
                if self.box._subject_reserved(item,except_envelope=envelope):
                    return None
            part = next((p for p in self._parts(envelope) if p['status'] != 'accepted'), None)
            if part is None or part['available'] > now:
                return None
            token = uuid.uuid4().hex
            self.conn.execute("UPDATE delivery_envelopes SET status='leased',token=?,lease_until=? WHERE id=?", (token,now+lease_seconds,envelope))
            for item in self._items(envelope):
                self.conn.execute("UPDATE delivery_intents SET status='leased',token=?,lease_until=? WHERE id=?", (token,now+lease_seconds,item['id']))
            return token

    def begin_part(self, envelope, token, *, now):
        with transaction(self.conn):
            self._expire(envelope, clock(now))
            row = self._owned(envelope)
            if row['status'] != 'leased' or row['token'] != token:
                return None
            if self._stale(envelope, now):
                return None
            part = next((p for p in self._parts(envelope) if p['status'] != 'accepted'), None)
            if part is None or part['status'] != 'pending' or part['available'] > now:
                return None
            limit = min(item['max_attempts'] for item in self._items(envelope))
            if part['attempts'] >= limit:
                self._state(envelope, 'failed'); self._set_intents(envelope, 'failed', now=now)
                return None
            self.conn.execute("UPDATE delivery_parts SET status='sending',attempts=attempts+1 WHERE envelope=? AND ordinal=?", (envelope,part['ordinal']))
            for item in self._items(envelope):
                self.conn.execute("UPDATE delivery_intents SET status='sending',attempts=attempts+1 WHERE id=?", (item['id'],))
            part = dict(self._parts(envelope)[part['ordinal']])
            self._event(part, 'send_started', 'transport', now)
            return part

    def _settle_part(self, envelope, part, receipt, now):
        limit = min(item['max_attempts'] for item in self._items(envelope))
        state = {'accepted':'accepted','not_sent':'pending','uncertain':'uncertain','permanent_failure':'failed'}[receipt.outcome]
        if state == 'pending' and part['attempts'] >= limit:
            state = 'failed'
        delay = max(receipt.retry_after, min(3600,30*2**min(part['attempts'],7))) if state == 'pending' else 0
        self.conn.execute('UPDATE delivery_parts SET status=?,available=? WHERE envelope=? AND ordinal=?', (state,now+delay,envelope,part['ordinal']))
        self._event(part, receipt.outcome, receipt.evidence, now)
        parts = self._parts(envelope)
        if all(p['status'] == 'accepted' for p in parts):
            self._state(envelope, 'accepted')
            for item in self._items(envelope):
                self.box._settle(item,'accepted',now=now,evidence='envelope:'+envelope)
        else:
            state = state if state in {'uncertain','failed'} else 'pending'
            self._state(envelope, state)
            self._set_intents(envelope, state, now=now)

    def finish_part(self, envelope, token, ordinal, receipt, *, now):
        if not isinstance(receipt, DeliveryReceipt):
            raise ValueError('typed provider receipt required')
        with transaction(self.conn):
            self._expire(envelope, clock(now))
        with transaction(self.conn):
            row = self._owned(envelope)
            part = next((p for p in self._parts(envelope) if p['ordinal'] == ordinal), None)
            if row['status'] != 'leased' or row['token'] != token or part is None or part['status'] != 'sending':
                raise ValueError('stale receipt; reconcile with evidence')
            self._settle_part(envelope,part,receipt,now)
        if self.feedback is not None and self._owned(envelope)["status"] == "accepted":
            self._measure(self.feedback.accept, envelope)

    def reconcile_part(self, envelope, ordinal, outcome, *, reviewed, evidence, now):
        if reviewed is not True or outcome not in {'accepted','not_sent'}:
            raise ValueError('explicit reviewed provider evidence required')
        receipt = DeliveryReceipt(outcome,evidence)
        with transaction(self.conn):
            row = self._owned(envelope)
            part = next((p for p in self._parts(envelope) if p['ordinal'] == ordinal), None)
            if row['status'] != 'uncertain' or part is None or part['status'] != 'uncertain':
                raise ValueError('part does not need receipt reconciliation')
            self._settle_part(envelope,part,receipt,clock(now))
        if self.feedback is not None and self._owned(envelope)["status"] == "accepted":
            self._measure(self.feedback.accept, envelope)

    def abandon(self, envelope, *, reviewed, evidence, now):
        """Explicitly stop an incomplete digest. No baseline or automatic replacement."""
        if reviewed is not True:
            raise ValueError('explicit reviewed abandonment required')
        DeliveryReceipt('permanent_failure',evidence)
        with transaction(self.conn):
            row = self._owned(envelope)
            if row['status'] not in {'pending','uncertain','failed','cancelled'}:
                raise ValueError('cannot abandon an active lease or completed digest')
            self._state(envelope, 'abandoned')
            self._set_intents(envelope,'failed',now=clock(now))
            for part in self._parts(envelope):
                self._event(part,'abandoned',evidence,now)

    def reissue_unsent(self, envelopes, intent_ids, *, reviewed, evidence, now):
        """Explicitly recover selected current intents from provably-unsent drafts.

        Create a linked notification generation, not a new material revision or
        policy identity. Original intents, bodies, membership and events remain.
        No part that has ever been attempted can pass this boundary, even after
        a 'not_sent' receipt or manual reconciliation.
        """
        from .delivery_outbox import identifier
        if reviewed is not True:
            raise ValueError('literal reviewed approval required')
        identifier(evidence, 'review evidence')
        now = clock(now)
        envelopes, ids = list(envelopes), list(intent_ids)
        if (not 1 <= len(envelopes) <= 10 or len(set(envelopes)) != len(envelopes)
                or not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids)
                or any(type(i) is not int or i < 1 for i in ids)):
            raise ValueError('bounded unique drafts and intent IDs required')
        with transaction(self.conn):
            version = self.conn.execute("SELECT value FROM delivery_meta WHERE key='version'").fetchone()
            if not version or version[0] != '2':
                raise ValueError('explicit notification-generation migration required')
            owned_ids = set()
            for envelope in envelopes:
                members=self.prove_unsent_draft(envelope)
                owned_ids.update(i['id'] for i in members)
            if not set(ids) <= owned_ids:
                raise ValueError('selected intent is outside the reviewed drafts')
            rows = [self.box._owned(i) for i in ids]
            for row in rows:
                current = self.box.current_revision(row['subject'])
                latest = self.conn.execute('SELECT id FROM delivery_intents WHERE revision=? AND channel=? AND destination=? ORDER BY generation DESC LIMIT 1',
                    (row['revision'],row['channel'],row['destination'])).fetchone()[0]
                sent = self.conn.execute("SELECT 1 FROM delivery_attempt_events WHERE intent=? AND (attempt>0 OR event IN ('send_started','accepted','uncertain','not_sent','permanent_failure'))", (row['id'],)).fetchone()
                accepted = self.conn.execute('SELECT 1 FROM delivery_baselines WHERE workspace=? AND profile=? AND subject=? AND channel=? AND destination=? AND revision=?',
                    (self.box.workspace,self.box.profile,row['subject'],row['channel'],row['destination'],row['revision'])).fetchone()
                held = self.conn.execute('''SELECT 1 FROM delivery_intents i JOIN delivery_revisions r ON r.id=i.revision
                    WHERE r.workspace=? AND r.profile=? AND r.subject=? AND i.channel=? AND i.destination=?
                    AND i.status IN ('leased','sending','uncertain','legacy_hold')''',
                    (self.box.workspace,self.box.profile,row['subject'],row['channel'],row['destination'])).fetchone()
                if (row['revision'] != current or row['id'] != latest or row['attempts'] != 0
                        or row['status'] not in {'pending','failed'} or sent or accepted or held):
                    raise ValueError('intent is stale, attempted, held, or already reissued')
            # All checks precede mutation; renderer/insert failures also roll back
            # abandonment through the enclosing transaction.
            for envelope in envelopes:
                if self._owned(envelope)['status'] != 'abandoned':
                    self.abandon(envelope, reviewed=True, evidence=evidence, now=now)
            reissued = []
            for row in rows:
                self.box._event(row['id'], 'reviewed_unsent_reissue', evidence=evidence, now=now)
                self.conn.execute("UPDATE delivery_intents SET status='superseded',token=NULL,lease_until=NULL WHERE id=?", (row['id'],))
                new_id = self.conn.execute('''INSERT INTO delivery_intents(
                    revision,channel,destination,status,payload,max_attempts,available,generation,replaces_intent)
                    VALUES(?,?,?,'pending',?,?,?,?,?)''',
                    (row['revision'],row['channel'],row['destination'],row['payload'],row['max_attempts'],now,row['generation']+1,row['id'])).lastrowid
                self.box._event(new_id, 'reviewed_unsent_replacement', evidence=evidence, now=now)
                reissued.append(new_id)
            return reissued

    def prove_unsent_draft(self,envelope,*,allowed_statuses=('pending','abandoned','cancelled')):
        """Whole-draft proof shared by review retirement and explicit reissue.

        Obsolete/unselected members can carry older per-intent receipts even
        when this transport draft has zero part attempts. Never erase that
        history by checking only the current selection or envelope parts.
        """
        row=self._owned(envelope);parts=self._parts(envelope);members=self._items(envelope)
        if row['status'] not in allowed_statuses or not parts or not members:
            raise ValueError('draft is not provably unsent')
        if any(p['attempts']!=0 or p['status']!='pending' for p in parts):
            raise ValueError('an attempted draft cannot be recomposed')
        if self.conn.execute("SELECT 1 FROM delivery_part_events WHERE envelope=? AND (attempt!=0 OR event!='abandoned')",(envelope,)).fetchone():
            raise ValueError('draft has provider-attempt evidence')
        for item in members:
            receipt=self.conn.execute('''SELECT 1 FROM delivery_attempt_events WHERE intent=?
                AND (attempt>0 OR event IN ('send_started','accepted','uncertain','not_sent','permanent_failure'))''',
                (item['id'],)).fetchone()
            baseline=self.conn.execute('''SELECT 1 FROM delivery_baselines WHERE workspace=? AND profile=?
                AND subject=? AND channel=? AND destination=? AND revision=?''',
                (self.box.workspace,self.box.profile,item['subject'],item['channel'],item['destination'],item['revision'])).fetchone()
            if (item['attempts']!=0 or item['status'] in {'leased','sending','accepted','uncertain','legacy_hold'}
                    or receipt or baseline):
                raise ValueError('draft member has provider-attempt or receipt evidence')
        return members


async def dispatch_envelope(transport, envelope, notifier, *, confirm_target, confirm_body,
                            max_parts=1, now=time.time):
    """Explicit bounded attempt; no sleeping, scraping, or legacy Boolean send API."""
    from .run_context import deny_review_side_effect
    deny_review_side_effect('delivery dispatch')
    if type(max_parts) is not int or not 1 <= max_parts <= 32:
        raise ValueError('max_parts must be 1..32')
    initial = transport.inspect(envelope)
    if confirm_target != initial['destination'] or confirm_body != initial['body_hash']:
        raise ValueError('reviewed target and body hashes required')
    if hashlib.sha256(initial['body'].encode()).hexdigest() != confirm_body:
        raise ValueError('frozen envelope integrity failure')
    expected = [initial['body']]
    if initial['channel'] == 'telegram':
        expected = _telegram_parts(initial['body'])
    if [p['body'] for p in initial['parts']] != expected:
        raise ValueError('frozen part integrity failure')
    for _ in range(max_parts):
        # Rebind before every part; configuration changes must never reroute mail.
        token = transport.claim(envelope,notifier.destination,now=now())
        if token is None:
            break
        part = transport.begin_part(envelope,token,now=now())
        if part is None:
            break
        try:
            receipt = await notifier.send_receipt(part['body'],delivery_key=f"{envelope}:{part['ordinal']}")
            if not isinstance(receipt,DeliveryReceipt):
                receipt = DeliveryReceipt('uncertain','invalid_sender_receipt')
        except Exception:
            receipt = DeliveryReceipt('uncertain','sender_exception')
        # Cancellation/process death leaves durable sending -> uncertain on expiry.
        transport.finish_part(envelope,token,part['ordinal'],receipt,now=now())
        if receipt.outcome != 'accepted':
            break
    return transport.inspect(envelope)['status']


async def deliver_destination(transport, destination, sender, *, run_id, now=time.time,
                              limit=4, max_parts=32, max_intents=100):
    """One run's delivery for ONE destination; returns envelope outcomes.

    Order matters: expire leases a crashed run left behind, then settle due
    retries (claim() cancels stale ones, which releases their jobs), then
    prepare every deliverable intent (from any run, never a reserved job) into
    today's envelope. Planning per destination keeps one failing channel from
    delaying another; plan_dispatch keeps a slot for today's envelope.
    """
    async def send(envelope):
        preview = transport.inspect(envelope)
        return await dispatch_envelope(
            transport, envelope, sender,
            confirm_target=preview['destination'], confirm_body=preview['body_hash'],
            max_parts=max_parts, now=now,
        )

    transport.expire_leases(destination, now=now())
    outcomes = []
    retries = transport.ready_envelopes(destination, now=now(), limit=16)
    for envelope in plan_dispatch(retries, None, limit=max(0, limit - 1)):
        outcomes.append((envelope, await send(envelope)))
    intents = transport.deliverable_intents(destination, now=now(), limit=max_intents)
    if intents:
        envelope = transport.prepare(destination, intents, now=now(), summary_run_id=run_id)
        outcomes.append((envelope, await send(envelope)))
    return outcomes
