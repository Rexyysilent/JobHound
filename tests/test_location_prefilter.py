"""Native provider fixtures; never issue a provider request or open a user DB."""
import asyncio
from contextlib import closing
import json

import httpx
import pytest
from pydantic import ValidationError

from jobhound import cli, pipeline
from jobhound.config import CONFIG, SourcesCfg
from jobhound.v41 import engine, provenance, replay
from jobhound.v41.digest import build_digest
from jobhound.v41.store import V41Store
from test_v6_continuity import NOW

PROVIDERS = ("arbeitnow", "greenhouse", "lever", "ashby")
RULE = {"remote_only": True, "allow_regions": ["worldwide", "anywhere", "apac", "asia", "india"],
        "drop_onsite": True}


def configure(monkeypatch, source, rule=RULE, *, boards=1):
    ats = {name: {f"example{n}": "Example" for n in range(boards)} for name in PROVIDERS[1:]}
    arbeitnow = {"max_pages": 3}
    if rule is not None:
        if source == "arbeitnow":
            arbeitnow["location_prefilter"] = rule
        else:
            ats["location_prefilter"] = {source: rule}
    monkeypatch.setattr(CONFIG._default, "sources", SourcesCfg(ats=ats, arbeitnow=arbeitnow))


def listing(source, number, where, *, remote=True, **extra):
    title = "Text reviewer"
    url = f"https://jobs.example.org/post/{number}"
    if source == "arbeitnow":
        row = dict(title=title, company_name="Example", url=url, location=where, remote=remote)
    elif source == "greenhouse":
        row = dict(id=number, title=title, absolute_url=url, location={"name": where},
                   content="This role is fully remote." if remote else "This role is on-site.")
    elif source == "lever":
        row = dict(id=str(number), text=title, hostedUrl=url, categories={"location": where},
                   workplaceType="remote" if remote else "on-site")
    else:
        row = dict(id=str(number), title=title, jobUrl=url, isRemote=remote, isListed=True, location=where)
    return {**row, **extra}


def payload(source, rows):
    if source == "arbeitnow":
        return {"data": rows, "links": {"next": None}}
    return rows if source == "lever" else {"jobs": rows}


def fetch(source, responses, limit=None):
    calls = []

    def fake(request):
        calls.append(request.url.host)
        value = responses[len(calls)-1]
        return httpx.Response(value) if isinstance(value, int) else httpx.Response(200, json=value)

    records, [health] = asyncio.run(pipeline.ingest_raw_with_health(
        limit, source, transport=httpx.MockTransport(fake)))
    return records, health.as_dict(), calls


@pytest.mark.parametrize("source", PROVIDERS)
def test_only_retained_rows_reach_normalization_and_all_raw_are_accounted(source, monkeypatch, tmp_path):
    configure(monkeypatch, source)
    monkeypatch.setattr(CONFIG.v55, "enabled", True)
    rows = [listing(source, 1, "India"), listing(source, 2, "Berlin, Germany"),
            listing(source, 3, "India", remote=False), listing(source, 4, "Remote - APAC")]
    records, health, calls = fetch(source, [payload(source, rows)])
    seen = []
    normalize = provenance.normalize

    def counted(record):
        seen.append(record["raw"])
        return normalize(record)

    monkeypatch.setattr(provenance, "normalize", counted)
    result = engine.evaluate_raw(records, as_of=NOW)
    assert len(seen) == 2 and len(calls) == 1
    assert health["item_count"] == 4 and health["prefiltered_location"] == 2
    assert health["status"] == "ok" and not health["failed_requests"]
    assert len(result.evaluated) == 2 and not result.normalization_failures
    result.source_health = [health]
    engine.recount_result(result)
    assert result.accounting_ok and result.counts["raw_observations"] == 4
    assert result.counts["normalized_observations"] == result.counts["prefiltered_location"] == 2
    assert result.counts["duplicate_observations_collapsed"] == 0
    assert "prefiltered_location 2" in build_digest(result, include_all=True).text
    with closing(V41Store(tmp_path / "example.sqlite")) as store:
        store.record_run(result)
        assert json.loads(store.conn.execute("SELECT counts_json FROM runs").fetchone()[0])["prefiltered_location"] == 2
        assert store.conn.execute("SELECT count(*) FROM observations WHERE normalized_job_json IS NULL "
                                  "AND normalization_error IS NULL").fetchone()[0] == 2
    path = replay.write_snapshot(records, result, directory=tmp_path)
    configure(monkeypatch, source, None)
    again = replay.replay(path)
    assert again.counts == result.counts and again.source_health == [health]
    assert engine.decision_fingerprint(again) == engine.decision_fingerprint(result)
    assert len(seen) == 4


@pytest.mark.parametrize("source,where,extra,drop", [
    ("arbeitnow", "Anywhere", {"remote": False, "title": "Remote manager"}, True),
    ("arbeitnow", "Germany", {"remote": True, "description": "A worldwide team in India"}, True),
    ("arbeitnow", "Remote", {"remote": True}, False),
    ("arbeitnow", "Anywhere", {"remote": "false"}, True),
    ("arbeitnow", "WorldWide (excluding Cuba, Iran)", {}, False),
    ("arbeitnow", "Bangalore", {}, False),
    ("arbeitnow", "Malaysia", {}, True),  # not a word match for Asia
    ("greenhouse", "India", {"content": "Our teams value remote-first culture."}, True),
    ("greenhouse", "India", {"content": "This position is fully remote."}, False),
    ("greenhouse", "Hybrid - India", {}, True),
    ("greenhouse", "Remote - India", {"content": "This role is on-site."}, True),
    ("greenhouse", "Remote - India", {"content": "On-site attendance is optional."}, False),
    ("ashby", "IN", {}, False),
    ("greenhouse", "Remote in the US", {}, True),
    ("greenhouse", "Remote - IN", {}, False),
    ("greenhouse", "Indianapolis, IN", {}, True),
    ("greenhouse", "India", {"title": "Remote Sensing Analyst", "content": "Map terrain."}, True),
    ("ashby", "Remote anywhere in the US", {}, True),
    ("lever", "Anywhere within Germany", {}, True),
    ("arbeitnow", "Anywhere in India", {}, False),
    ("greenhouse", "Fully Remote - Asia Pacific", {}, False),
    ("greenhouse", "Remote - EU", {"title": "India growth analyst"}, True),
    ("lever", "Remote", {"country": "IN"}, False),
    ("lever", "Remote", {"country": "US"}, True),
    ("lever", "Remote", {"categories": {"location": "US", "allLocations": ["India"]}}, False),
    ("lever", "India", {"workplaceType": "hybrid"}, True),
    ("ashby", "Worldwide", {"workplaceType": "Hybrid", "isRemote": True}, True),
    ("ashby", "Asia", {"workplaceType": "Remote", "isRemote": False}, False),
    ("ashby", "United States", {"secondaryLocations": [{"location": "Remote - APAC"}]}, False),
    ("ashby", "Remote, India", {"isRemote": False}, True),
    ("ashby", "Remote, India", {"isRemote": True, "title": "Non-remote analyst"}, True),
    # Review fixes: unrestricted worldwide phrasing, per-location exclusions,
    # and Lever/Ashby role text when no native remote flag exists.
    ("greenhouse", "Remote - Anywhere in the World", {}, False),
    ("arbeitnow", "Anywhere around the globe", {}, False),
    ("greenhouse", "Remote - Global", {}, False),
    ("ashby", "International", {}, False),
    ("ashby", "Remote - EMEA except UK", {"secondaryLocations": [{"location": "India"}]}, False),
    ("ashby", "Remote - EMEA except UK", {}, True),
    ("lever", "Remote - EMEA except UK", {"categories": {"location": "Remote - EMEA except UK",
                                                         "allLocations": ["India"]}}, False),
    ("lever", "Bengaluru", {"workplaceType": "unspecified",
                            "descriptionPlain": "This role is fully remote across India."}, False),
    ("lever", "Bengaluru", {"workplaceType": "unspecified"}, True),
    ("ashby", "Bengaluru", {"isRemote": None,
                            "descriptionHtml": "<p>This position is fully remote.</p>"}, False),
    ("ashby", "Bengaluru", {"isRemote": None, "descriptionPlain": "Our teams value remote-first culture."}, True),
])
def test_provider_authority_and_positive_alternatives(monkeypatch, source, where, extra, drop):
    configure(monkeypatch, source)
    row = listing(source, 1, where, **extra)
    records, health, _ = fetch(source, [payload(source, [row])])
    assert health["prefiltered_location"] == int(drop)
    assert health["status"] == "ok" and health["item_count"] == 1
    assert len(engine.evaluate_raw(records, as_of=NOW).evaluated) == int(not drop)


def test_absent_and_per_provider_config_do_not_change_other_sources_or_old_snapshots(monkeypatch, tmp_path):
    configure(monkeypatch, "ashby")
    for source in PROVIDERS[:-1]:
        records, health, _ = fetch(source, [payload(source, [listing(source, 1, "EU", remote=False)])])
        assert "prefiltered_location" not in health
        assert set(records[0]) == {"source", "raw"}
        result = engine.evaluate_raw(records, as_of=NOW)
        assert len(result.evaluated) == 1 and "prefiltered_location" not in result.counts
    path = replay.write_snapshot(records, result, directory=tmp_path)
    configure(monkeypatch, source)
    assert replay.replay(path).counts == result.counts
    with pytest.raises(ValidationError):
        SourcesCfg(ats={"location_prefilter": {"typo": RULE}})


def test_options_are_independent_and_limits_never_refill_dropped_rows(monkeypatch):
    configure(monkeypatch, "arbeitnow", {"allow_regions": ["germany"]})
    rows = [listing("arbeitnow", 1, "Germany", remote=False), listing("arbeitnow", 2, "India")]
    records, health, _ = fetch("arbeitnow", [payload("arbeitnow", rows)])
    assert health["prefiltered_location"] == 1
    assert engine.evaluate_raw(records, as_of=NOW).evaluated[0].job.location == "Germany"
    configure(monkeypatch, "arbeitnow", {"drop_onsite": True})
    records, health, calls = fetch("arbeitnow", [payload("arbeitnow", rows)], limit=1)
    assert len(calls) == 1 and health["status"] == "partial" and health["prefiltered_location"] == 1
    assert health["query_results"][-1]["omitted_item_count"] == 1
    assert not engine.evaluate_raw(records).evaluated


@pytest.mark.parametrize("code", [403, 429])
def test_partial_boards_do_not_look_like_location_drops(monkeypatch, code):
    configure(monkeypatch, "ashby", boards=3)
    records, health, calls = fetch("ashby", [payload("ashby", [listing("ashby", 1, "EU")]), code])
    assert len(calls) == 2 and health["status"] == "partial"
    assert health["prefiltered_location"] == 1 and health["failed_requests"] == 1
    assert health["board_results"][-1]["status"] == "deferred"
    assert len(records) == 1


@pytest.mark.parametrize("value,status", [({"jobs": []}, "empty"), ({"wrong": []}, "failed")])
def test_empty_and_malformed_remain_distinct(monkeypatch, value, status):
    configure(monkeypatch, "greenhouse")
    records, health, calls = fetch("greenhouse", [value])
    assert not records and len(calls) == 1 and health["status"] == status
    assert health["prefiltered_location"] == 0


def test_legacy_pipeline_counts_before_normalizing(monkeypatch):
    configure(monkeypatch, "arbeitnow")
    records, _, _ = fetch("arbeitnow", [payload("arbeitnow", [
        listing("arbeitnow", 1, "India"), listing("arbeitnow", 2, "Germany")])])

    async def synthetic(*_):
        return records

    monkeypatch.setattr(pipeline, "ingest_raw", synthetic)
    jobs, counts = asyncio.run(pipeline.run_pipeline())
    assert len(jobs) == 1 and counts["raw"] == 2 and counts["prefiltered_location"] == 1
    assert counts["unaccounted"] == 0
    assert "prefiltered_location 1" in cli.format_run_summary(counts, 0)
    assert replay._evaluate_v3(records)[1] == counts


def test_scoped_cli_fetch_never_hydrates_drops_or_charges_a_second_request(tmp_path, monkeypatch):
    from argparse import Namespace
    from jobhound.run_context import run_scope
    from test_v6_production_fetch import v6_config
    configure(monkeypatch, "ashby")
    context = cli._production_context(v6_config(), root=tmp_path)
    calls = []

    def offline(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"jobs": [
            listing("ashby", 1, "EU"), listing("ashby", 2, "India", workplaceType="hybrid")
        ]})

    args = Namespace(limit=None, source="ashby", skip_llm=True)
    with run_scope(context):
        _, result = asyncio.run(cli._fetch_and_evaluate(args, inner_transport=httpx.MockTransport(offline)))
    assert calls == ["api.ashbyhq.com"]
    assert result.accounting_ok and not result.evaluated
    assert result.counts["prefiltered_location"] == 2 and not result.counts["normalization_failures"]
    assert result.source_health[0]["prefiltered_location"] == 2
    receipt = json.loads((tmp_path / "runtime" / "v6" / "request_budget_receipt.json").read_text())
    assert receipt["requests_reserved"] == 1


def test_invalid_native_rows_and_provider_keys_are_not_exclusions(monkeypatch):
    configure(monkeypatch, "greenhouse")
    rows = [
        listing("greenhouse", 1, "Remote - India", _prefiltered_location=True),
        listing("greenhouse", 2, "Europe", title=""),
        listing("greenhouse", 3, "Europe", absolute_url=""),
        listing("greenhouse", 4, "Europe", location="malformed"),
    ]
    records, health, _ = fetch("greenhouse", [payload("greenhouse", rows)])
    result = engine.evaluate_raw(records)
    assert health["prefiltered_location"] == 0
    assert len(result.normalization_failures) == 3 and len(result.evaluated) == 1
    assert result.accounting_ok


def test_unclosed_role_markup_is_a_normalization_failure_not_a_batch_failure(monkeypatch):
    configure(monkeypatch, "greenhouse")
    monkeypatch.setattr(CONFIG.v55, "enabled", True)
    rows = [
        listing("greenhouse", 1, "India", content="<form><select>Remote"),
        listing("greenhouse", 2, "India", content="This role is fully remote."),
        listing("greenhouse", 3, "Europe"),
    ]
    records, health, calls = fetch("greenhouse", [payload("greenhouse", rows)])
    result = engine.evaluate_raw(records, as_of=NOW)
    assert len(calls) == 1 and health["item_count"] == 3
    assert health["prefiltered_location"] == 1 and result.accounting_ok
    assert result.counts["normalized_observations"] == result.counts["normalization_failures"] == 1


def test_same_bulk_corpus_before_after_counts_known_fit_separately_from_uncertain(monkeypatch):
    """40 synthetic cards; measure normalization workload, not actual job fit."""
    profile = [
        ("India", True, "in"), ("Worldwide", True, "in"), ("Asia", True, "in"),
        ("APAC", True, "in"), ("Remote", True, "unknown"),
        ("Remote - EU", True, "out"), ("Remote - United States", True, "out"),
        ("Germany", False, "out"), ("India", False, "out"), ("Hybrid - India", True, "out"),
    ]
    outcomes = []
    for policy in (None, RULE):
        tally = {"in": 0, "out": 0, "unknown": 0}
        for source in PROVIDERS:
            configure(monkeypatch, source, policy)
            rows = [listing(source, i, place, remote=remote) for i, (place, remote, _) in enumerate(profile)]
            batch, health, _ = fetch(source, [payload(source, rows)])
            result = engine.evaluate_raw(batch, as_of=NOW)
            assert result.accounting_ok and result.counts["raw_observations"] == health["item_count"] == 10
            assert not result.normalization_failures
            assert len(result.observations) == len(profile)
            for obs, (_, _, expected) in zip(result.observations, profile):
                if obs.job is not None:
                    tally[expected] += 1
        outcomes.append(tally)
    assert outcomes == [{"in": 16, "out": 20, "unknown": 4}, {"in": 16, "out": 0, "unknown": 4}]


def test_one_malformed_row_never_aborts_the_batch(monkeypatch):
    """Review fix: a provider row that breaks the prefilter stays for the normalizer."""
    from jobhound.filters.location_prefilter import mark_batch
    configure(monkeypatch, "greenhouse")
    good = listing("greenhouse", 1, "Germany", remote=False)
    records = [{"source": "greenhouse", "raw": None}, {"source": "greenhouse", "raw": "oops"},
               {"source": "greenhouse", "raw": good}]
    assert mark_batch("greenhouse", records) == 1
    assert [r.get("_prefiltered_location", False) for r in records] == [False, False, True]
