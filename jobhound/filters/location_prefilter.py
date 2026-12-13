"""Optional bulk-board triage. Passing is not proof of location eligibility."""
from __future__ import annotations

import re

from ..config import CONFIG, LocationPrefilterCfg
from ..normalize import remote_signal
from ..text import html_to_text
from .listing_quality import _EXCLUSION_CLAUSE, _INDIA_LOCATION, geographic_alias, location_gate


def _locations(source, raw):
    location = raw.get("location")
    if source == "greenhouse":
        yield location.get("name") if isinstance(location, dict) else location
    elif source == "lever":
        categories = raw.get("categories")
        if isinstance(categories, dict):
            yield categories.get("location")
            alternatives = categories.get("allLocations")
            if isinstance(alternatives, list):
                yield from alternatives
        yield raw.get("country")
    else:
        yield location
        if source == "ashby":
            alternatives = raw.get("secondaryLocations")
            if isinstance(alternatives, list):
                for other in alternatives:
                    yield other.get("location") if isinstance(other, dict) else other


def _allowed(location: str, regions: list[str]) -> bool:
    # "Remote" without a country is unspecified, not a worldwide assertion.
    # Keep it for the existing requirements/verification checks.
    if not regions or not location or re.fullmatch(r"(?:fully\s+)?remote|wfh|work from home", location, re.I):
        return True
    actual = _EXCLUSION_CLAUSE.sub("", location)
    # "Anywhere in Germany" is not an unrestricted "anywhere". Match the
    # named region instead. Keep the standalone remote country-code syntax
    # separate from US state suffixes such as "Indianapolis, IN".
    actual = re.sub(r"\banywhere\s+(?:in|within|across)\b", "", actual, flags=re.I)
    if re.fullmatch(r"(?i:remote)\s*(?:[-–—,|]\s*IN|\(IN\))", actual):
        actual = "India"
    for term in regions:
        name = term.strip().casefold()
        if name == "india" and _INDIA_LOCATION.search(actual):
            return True
        if name == "apac" and re.search(r"\basia[- ]pacific\b", actual, re.I):
            return True
        if name and geographic_alias(name, actual, structured=True):
            return True
    return False


def _drop(source: str, raw: dict, policy: LocationPrefilterCfg) -> bool:
    title = raw.get("text" if source == "lever" else "title")
    url = {"arbeitnow": raw.get("url"), "greenhouse": raw.get("absolute_url"),
           "lever": raw.get("hostedUrl") or raw.get("applyUrl"),
           "ashby": raw.get("jobUrl") or raw.get("applyUrl")}[source]
    if not all(isinstance(value, str) and value.strip() for value in (title, url)):
        return False  # leave malformed rows to the normalizer
    if source == "greenhouse" and raw.get("location") and not isinstance(raw["location"], dict):
        return False
    if source == "lever" and raw.get("categories") and not isinstance(raw["categories"], dict):
        return False
    places = [v.strip() for v in _locations(source, raw) if isinstance(v, str) and v.strip()]
    location = ", ".join(dict.fromkeys("India" if v.upper() == "IN" else v for v in places))
    if not _allowed(location, policy.allow_regions):
        return True
    if not (policy.drop_onsite or policy.remote_only):
        return False

    content = ""
    if source == "greenhouse" and isinstance(raw.get("content"), str):
        try:
            content = html_to_text(raw["content"], role_only=True)
        except (ValueError, AssertionError):
            # Preserve an unreadable role/form boundary for the existing
            # normalization ledger instead of losing the whole source batch.
            return False
    native = str(raw.get("workplaceType") or "").strip().casefold()
    text = f"{title}\n{location}"
    if (native in {"hybrid", "on-site", "onsite", "on site"}
            or re.search(r"\b(?:not\s+|non[- ]?)remote\b", text, re.I)
            or "rejected_location:onsite_or_hybrid" in location_gate(True, [], location, content, title=title)):
        return True
    if source == "arbeitnow":
        flag = raw.get("remote")
        return flag is False or (policy.remote_only and flag is not True)
    if native == "remote":
        return False
    if source == "ashby" and isinstance(raw.get("isRemote"), bool):
        # A broad true flag can include hybrid: retain for downstream checks,
        # without elevating it to evidence of fully remote work.
        return raw["isRemote"] is False
    # As in the work-arrangement evidence view, a technical noun phrase
    # (for example "remote sensing") does not describe where the job is.
    arrangement = re.sub(r"\bremote\s+(?:sensing|control|desktop|access)\b", "", text, flags=re.I)
    if not policy.remote_only or remote_signal(arrangement):
        return False
    if content:
        # No native workplace flag here. Don't treat generic remote-company
        # boilerplate or a form's dropdown options as a role location.
        from ..v41.evidence_dimensions import _role_remote_clause
        return not any(_role_remote_clause(clause.strip()) for clause in re.split(r"[.!?;\n]+", content))
    return True


def mark_batch(source: str, records: list[dict]) -> int | None:
    if source == "arbeitnow":
        policy = CONFIG.sources.arbeitnow.location_prefilter
    elif source in {"ashby", "lever", "greenhouse"}:
        policy = CONFIG.sources.ats.location_prefilter.get(source)
    else:
        return None
    if policy is None:
        return None
    dropped = 0
    for record in records:
        if _drop(source, record["raw"], policy):
            # Mark the capture wrapper, never trust provider data as a decision.
            record["_prefiltered_location"] = True
            dropped += 1
    return dropped
