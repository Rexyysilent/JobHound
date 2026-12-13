"""Compact per-run counters and display-cohort funnels for lightweight labels."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json

from .card_feedback import Card, CardFeedback, discovery_source
from .config import CONFIG
from .store import Store

_REJECTS = ("scam", "source_quality", "location", "language", "credentials",
            "seniority", "pay", "trust", "role", "low_evidence")


def _empty():
    return Counter(raw=0, canonical=0, normalization_failures=0, surface_primary=0,
                   surface_verify=0, displayed=0, **{"reject_" + key: 0 for key in _REJECTS})


def _save(store, day, run_id, sources, lanes, cards):
    for card in cards:
        sources[card.source]["displayed"] += 1
        for lane in card.lanes:
            lanes[lane]["displayed"] += 1
    store.set_meta(f"scorecard:{day}:{run_id}", json.dumps(
        {"sources": sources, "lanes": lanes}, sort_keys=True, separators=(",", ":")
    ))


def account_run(store: Store, result, cards: list[Card], day: date) -> None:
    """One terminal reason per canonical. Raw counts are discovery only."""
    sources, lanes = defaultdict(_empty), defaultdict(_empty)
    for health in result.source_health:
        if not health.get("stage") and health.get("source"):
            sources[health["source"]]["raw"] += 0
    attributed = {}
    for item in result.evaluated:
        families = tuple(dict.fromkeys(item.assessment.role_families)) or ("unclassified",)
        for obs in item.canonical.observations:
            if obs.origin == "discovery":
                attributed[obs.observation_id] = families
        for row in [sources[discovery_source(item)], *(lanes[key] for key in families)]:
            row["canonical"] += 1
            row[item.decision.terminal_reason] += 1
    for obs in result.observations:
        if obs.origin != "discovery":
            continue
        families = attributed.get(obs.observation_id, ("unclassified",))
        for row in [sources[obs.source], *(lanes[key] for key in families)]:
            row["raw"] += 1
            row["normalization_failures"] += int(bool(obs.normalization_error))
    _save(store, day, result.metadata.run_id, sources, lanes, cards)


def account_v3(store, jobs, raw_sources, cards, day, run_id):
    """The legacy engine has coarser verdicts and no raw role assignments."""
    from .models import VERDICT_SURFACED
    from .notify.digest import _group_of
    sources, lanes = defaultdict(_empty), defaultdict(_empty)
    for source, count in raw_sources.items():
        sources[source]["raw"] = count
    for job in jobs:
        reason = "surface_legacy" if job.verdict == VERDICT_SURFACED else job.verdict.replace("rejected_", "reject_")
        for row in (sources[job.source], lanes[_group_of(job)]):
            row["canonical"] += 1
            row[reason] += 1
        lanes[_group_of(job)]["unknown_raw"] = 1
    _save(store, day, run_id, sources, lanes, cards)


def summarize(store: Store, *, days: int, end: date) -> dict:
    if not 1 <= days <= 3650:
        raise ValueError("days must be 1..3650")
    start = end - timedelta(days=days - 1)
    CardFeedback(store)  # lazy additive schema, including an empty installation
    sources, lanes, total = defaultdict(Counter), defaultdict(Counter), Counter()
    known = set()
    for key, value in store.conn.execute(
        "SELECT key,value FROM meta WHERE key>=? AND key<?",
        (f"scorecard:{start}:", f"scorecard:{end + timedelta(days=1)}:"),
    ):
        known.add(key.split(":", 2)[-1])
        run = json.loads(value)
        for label, groups in (("sources", sources), ("lanes", lanes)):
            for name, counts in run[label].items():
                # File displays are persisted with the run. Recompute the
                # union with accepted mail below; don't double count the file.
                counts.pop("displayed", None)
                counts["surfaced"] = sum(n for k, n in counts.items() if k.startswith("surface_"))
                groups[name].update(counts)
                if label == "sources":
                    total.update(counts)

    # A file, email and retry with the same run and subject are one exposure.
    # Several simultaneous lanes each get credit; totals are NOT summed lanes.
    displays, actions = {}, defaultdict(set)
    for row in store.conn.execute(
        "SELECT run_id,job_key,source,lanes,action,reason,origin FROM card_feedback "
        "WHERE visible AND digest_date BETWEEN ? AND ? ORDER BY rowid",
        (start.isoformat(), end.isoformat()),
    ):
        key = row["run_id"], row["job_key"]
        if row["action"] == "display":
            if key not in displays or row["origin"] == "file":
                displays[key] = row["source"], json.loads(row["lanes"])
        else:
            actions[key].add((row["action"], row["reason"]))
    for key, (source, families) in displays.items():
        labels = {action for action, _ in actions[key]}
        for row in [total, sources[source], *(lanes[lane] for lane in families)]:
            row["displayed"] += 1
            row["acted"] += int("a" in labels)
            row["reply"] += int(bool({"r", "i"} & labels))
            row["paid"] += int("p" in labels)
            if key[0] not in known:
                row["unknown_upstream"] += 1
            for action, reason in actions[key]:
                if action == "n":
                    row["not_fit_" + reason] += 1
    return {"sources": dict(sources), "lanes": dict(lanes), "total": total, "runs": len(known)}


def _reasons(row, prefix):
    ranking = sorted(((-count, key.removeprefix(prefix)) for key, count in row.items()
                      if key.startswith(prefix) and count))
    return ", ".join(f"{name}={-count}" for count, name in ranking[:3])


def _line(name, row):
    raw = "n/a" if row["unknown_raw"] or row["unknown_upstream"] else row["raw"]
    surfaced = "n/a" if row["unknown_upstream"] else row["surfaced"]
    shown, acted = row["displayed"], row["acted"]
    rate = f"{100 * acted / shown:.1f}%" if shown else "n/a"
    yield_ = f"{100 * acted / raw:.2f}" if isinstance(raw, int) and raw else "n/a"
    line = (f"{name}: {raw} -> {surfaced} -> {shown} -> {acted} -> {row['reply']} -> {row['paid']}"
            f" | act {rate} | per 100 raw {yield_}")
    for prefix, label in (("reject_", "rejected"), ("not_fit_", "not a fit")):
        reasons = _reasons(row, prefix)
        if reasons:
            line += f" | {label}: {reasons}"
    return line


def _recorded(store, start, end):
    """Expose late labels separately. Their submission date is not the event date."""
    def midnight(day):
        return datetime.combine(day, time.min).astimezone(timezone.utc).isoformat()

    seen = set()
    totals, older = Counter(), defaultdict(Counter)
    for row in store.conn.execute(
        "SELECT run_id,job_key,digest_date,action,source,lanes FROM card_feedback "
        "WHERE action IN ('a','r','i','p') AND ts>=? AND ts<?",
        (midnight(start), midnight(end + timedelta(days=1))),
    ):
        action = "r" if row["action"] == "i" else row["action"]
        key = row["run_id"], row["job_key"], action
        if key in seen:
            continue
        seen.add(key)
        totals[action] += 1
        if row["digest_date"] < start.isoformat():
            older["source " + row["source"]][action] += 1
            for lane in json.loads(row["lanes"]):
                older["lane " + lane][action] += 1

    def counts(row):
        return f"acted={row['a']} reply={row['r']} paid={row['p']}"

    lines = ["Recorded in window (any digest): " + counts(totals)]
    if older:
        lines.append("Of those, on earlier digests:")
        lines.extend(f"  {name}: {counts(row)}" for name, row in sorted(older.items()))
    return lines


def render(store: Store, *, days=7, end=None) -> str:
    end = end or date.today()
    values = summarize(store, days=days, end=end)
    start = end - timedelta(days=days - 1)
    lines = [f"Scorecard {start} to {end} (digest dates)"]
    if not values["runs"] and not values["total"]["displayed"]:
        lines.append("No measured digests in this window. Rates: n/a. Enable scorecard.enabled or label a file.")
        return "\n".join([*lines, *_recorded(store, start, end)])
    lines.extend(["raw -> surfaced -> displayed -> acted (a) -> reply (r or i) -> paid (p)",
                  _line("Total", values["total"])])
    for key, title in (("sources", "By source"), ("lanes", "By role lane (can overlap)")):
        lines.append(title)
        for name, row in sorted(values[key].items(), key=lambda pair: (-pair[1]["acted"], pair[0])):
            lines.append(_line(name, row))
    lines.extend(_recorded(store, start, end))
    lines.append("Unique cards per run. Later labels count toward the original digest; "
                 "n/a = missing history or no denominator. Labels are self-reported.")
    return "\n".join(lines)


def weekly(store: Store, day: date) -> str:
    if CONFIG.scorecard.weekly_in_digest and day.weekday() == 6:
        return render(store, days=7, end=day - timedelta(days=1))
    return ""
