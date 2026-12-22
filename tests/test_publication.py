"""Exercise CLI acquisition, the scheduler guard, and the public and file reader contracts."""

import json
import os
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from git_crawl.github import RepoInfo

from tao_git_crawl import api, cli, crawler, publication, scheduler, scoring
from tao_git_crawl.credit import Window
from tao_git_crawl.providers import JsonSubnetIdentityProvider
from tao_git_crawl.publication import recover_publication

ROWS = [
    {"netuid": 1, "registered_at": 11, "subnet_name": "One", "github_repo": "team/one"},
    {"netuid": 2, "registered_at": 22, "subnet_name": "Two", "github_repo": "team/two"},
    {"netuid": 3, "registered_at": 33, "subnet_name": "No repository"},
]


def read(path):
    return json.loads(path.read_text())


def get(output, route, status=200):
    response = api.handle_api_request(output, route)
    assert response.status == status, (route, response)
    return response.payload


@pytest.fixture
def run(tmp_path, monkeypatch):
    output = tmp_path / "output"
    fixture = tmp_path / "input.json"
    monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output))
    monkeypatch.setattr(cli, "_resolver_config_from_args", lambda args: None)
    monkeypatch.setattr(cli, "token_from_env", lambda name: None)
    state = SimpleNamespace(output=output, fixture=fixture, lines={1: 3, 2: 30}, fail=set(), watch=None)
    monkeypatch.setattr(scoring, "_today_utc", lambda: date(2026, 12, 22))
    monkeypatch.setattr(
        crawler,
        "list_repositories_from_urls",
        lambda urls, **kw: [SimpleNamespace(full_name=urls[0].split("github.com/")[1])],
    )

    def acquire(target, repositories, **kwargs):
        netuid = int(target.split("-")[2])
        if state.watch:
            state.watch(netuid)
        if netuid in state.fail:
            raise RuntimeError("offline failure")
        return SimpleNamespace(
            org=target,
            run=SimpleNamespace(status="success", run_id=f"run-{netuid}"),
            repo_state_updates=[],
            commits=[],
            repositories=repositories,
            netuid=netuid,
            target=target,
        )

    def write(result, directory, **kwargs):
        directory.mkdir(parents=True)
        key = {"repo": result.repositories[0].full_name, "sha": "same"}
        rows = {
            "summary.json": {
                "org": result.target,
                "run_id": result.run.run_id,
                "status": result.run.status,
                "repositories": {"crawled": 1},
                "history_since": "2025-12-22",
            },
            "commits.jsonl": {**key, "authored_at": "2026-12-22T23:30:00Z"},
            "file_changes.jsonl": {**key, "path": "app.py", "additions": state.lines[result.netuid]},
        }
        for name, row in rows.items():
            (directory / name).write_text(json.dumps(row))
        return list(directory.iterdir())

    def invoke(*args, rows=ROWS, command="crawl", directory=output):
        fixture.write_text(json.dumps(rows))
        return cli.main([command, "--from-json", str(fixture), "--output-dir", str(directory), *args])

    state.invoke = invoke
    monkeypatch.setattr(crawler, "crawl_repositories", acquire)
    monkeypatch.setattr(crawler, "write_crawl_outputs", write)
    return state


def assert_snapshot(output, lines):
    # TaoFlows compares score objects exactly across both reads, including
    # the registration marker in the details and the file fallback.
    aggregate = get(output, "/api/scores")
    assert aggregate["complete"] and aggregate["pending_count"] == 0
    assert {r["netuid"] for r in aggregate["scores"]} == {1, 2, 3}
    details = get(output, "/api/subnets")["data"]
    for score, detail in zip(aggregate["scores"], details, strict=True):
        n = score["netuid"]
        base = f"/api/subnets/{n}"
        subnet = output / "subnets" / str(n)
        assert score["snapshot_id"] == aggregate["run_id"]
        assert score["rank_total"] == 3
        assert score == detail["score"] == get(output, base)["score"] == get(output, base + "/score")
        assert score == read(subnet / "score.json")
        assert detail["identity_epoch"] == read(subnet / "identity-epoch.json")
        assert score["epoch_id"] == f"registration-{detail['identity_epoch']['registered_at']}"
        if n in lines:
            assert detail["summary"]["crawl"]["target"] == f"bittensor-subnet-{n}-{score['epoch_id']}"
            assert detail["summary"]["score"] == get(output, base + "/summary")["score"] == score
            assert detail["activity"]["totals"]["lines_added"] == lines[n]
            assert get(output, base + "/file-changes")["data"][0]["lines_added"] == lines[n]
            assert score["raw_metrics"]["credited_lines_added"] == lines[n]
        else:
            assert score["status"] == "unresolved" and detail["activity"] is None
    assert get(output, "/api/scores")["scores"] == aggregate["scores"] == read(output / "subnet-scores.json")["scores"]
    return aggregate["run_id"]


def test_cold_progress_restart_and_atomic_refresh(run):
    out = run.output
    observations = []

    def cold(n):
        progress = get(out, "/api/crawl-report")
        observations.append((progress["pending_count"], progress["complete"]))
        get(out, "/api/scores", 503)
        assert all(row["score"] is None and row["activity"] is None for row in get(out, "/api/subnets")["data"])

    run.watch = cold
    assert run.invoke() == 0
    assert observations == [(2, False), (1, False)]
    old = assert_snapshot(out, {1: 3, 2: 30})
    run.lines[1] = 300

    def interrupt(n):
        assert assert_snapshot(out, {1: 3, 2: 30}) == old
        if n == 2:
            raise KeyboardInterrupt

    run.watch = interrupt
    with pytest.raises(KeyboardInterrupt):
        run.invoke()
    api._OVERVIEW_CACHE.clear()
    assert assert_snapshot(out, {1: 3, 2: 30}) == old
    run.watch = lambda n: assert_snapshot(out, {1: 3, 2: 30})
    assert run.invoke() == 0
    assert assert_snapshot(out, run.lines) != old
    assert get(out, "/api/scores")["scores"][0]["rank"] == 1


def assert_failed_row(out, n, reason):
    base = f"/api/subnets/{n}"
    subnet = out / "subnets" / str(n)
    detail = get(out, base)
    score = get(out, base + "/score")
    assert score == detail["score"] == read(subnet / "score.json")
    assert score["status"] == "crawl_failed" and reason in score["reason"]
    assert score["score"] == score["score_momentum"] == score["composite_score"] == score["percentile"] == 0
    assert score["raw_metrics"] == scoring.ZERO_METRICS
    assert detail["current_crawl"] == {"current": False, "status": "crawl_failed", "reason": score["reason"]}
    assert detail["summary"] is detail["activity"] is None
    assert not detail["has_crawl"] and not (subnet / "crawl").exists()
    for route in ("activity", "summary", "manifest", *api.JSONL_DATASETS):
        get(out, base + "/" + route, 404)
    return score


def test_repeated_terminal_failure_advances_healthy_ranks_and_discards_old_activity(run):
    rows = [*ROWS, {"netuid": 4, "registered_at": 44, "github_repo": "team/four"}]
    run.lines[4] = 900
    assert run.invoke(rows=rows) == 0
    out = run.output
    assert get(out, "/api/subnets")["data"][3]["activity"]["totals"]["lines_added"] == 900
    previous = get(out, "/api/scores")
    run.fail = {4}
    for lines, rank in [(3, 2), (300, 1)]:
        run.lines[1] = lines
        assert run.invoke(rows=rows) == 3
        current = get(out, "/api/scores")
        progress = get(out, "/api/crawl-report")
        assert progress["complete"] and progress["status"] == "complete" and progress["pending_netuids"] == []
        assert progress["failed_count"] == 1 and progress["failed"][0]["netuid"] == 4
        assert current["run_id"] == progress["run_id"] != previous["run_id"]
        assert current["complete"] and current["pending_count"] == 0 and current["published_at"]
        assert current["scores"][0]["rank"] == rank
        assert current["scores"][0]["score"] != previous["scores"][0]["score"]
        assert current["scores"][0]["raw_metrics"]["credited_lines_added"] == lines
        assert current["scores"][3] == assert_failed_row(out, 4, "offline failure")
        details = get(out, "/api/subnets")["data"]
        assert details[0]["activity"]["totals"]["lines_added"] == lines
        assert details[3]["activity"] is None
        assert [d["score"] for d in details] == current["scores"] == get(out, "/api/scores")["scores"]
        assert all(s["rank_total"] == 4 and s["snapshot_id"] == current["run_id"] for s in current["scores"])
        previous = current


def test_cold_completed_run_with_partial_upstream_output(run, monkeypatch):
    acquire = crawler.crawl_repositories

    def partial(target, *args, **kwargs):
        result = acquire(target, *args, **kwargs)
        if result.netuid == 1:
            result.run.status = "partial"
        return result

    monkeypatch.setattr(crawler, "crawl_repositories", partial)
    # An individual rejected target must not mask the failure of the
    # remaining repository or turn the partial output into activity.
    targets = "https://github.com/team/one https://github.com/opentensor/subtensor"
    assert run.invoke(rows=[{**ROWS[0], "github_repo": targets}, *ROWS[1:]]) == 3
    assert get(run.output, "/api/crawl-report")["skipped_attribution"][0]["netuid"] == 1
    scores = get(run.output, "/api/scores")
    assert scores["scores"][0] == assert_failed_row(run.output, 1, "status partial")
    assert scores["scores"][1]["score"] == 100 and scores["scores"][1]["rank_total"] == 3
    assert scores["scores"][2]["status"] == "unresolved"
    assert scores["crawl_progress"]["complete"] and scores["crawl_progress"]["failed_count"] == 1


def test_inaccessible_skip_replaces_activity_without_counting_as_failure(run, monkeypatch):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    lookup = crawler.list_repositories_from_urls

    def inaccessible(urls, **kwargs):
        if urls[0].endswith("/two"):
            raise crawler.GitHubAPIError("missing target", status_code=404)
        return lookup(urls, **kwargs)

    monkeypatch.setattr(crawler, "list_repositories_from_urls", inaccessible)
    assert run.invoke() == 0
    progress = get(run.output, "/api/crawl-report")
    assert progress["complete"] and progress["run_id"] != old and not progress["failed"]
    assert [s["netuid"] for s in progress["skipped_inaccessible"]] == [2]
    assert_failed_row(run.output, 2, "GitHub target inaccessible")


@pytest.mark.parametrize(("failed", "args"), [({1}, ["--fail-fast"]), ({2}, ["--fail-fast"]), ({1, 2}, [])])
def test_failed_refresh_never_replaces_verified_scores(run, failed, args):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.fail = failed
    run.lines = {1: 500, 2: 100}
    assert run.invoke(*args) == 1
    assert assert_snapshot(run.output, {1: 3, 2: 30}) == old
    progress = get(run.output, "/api/crawl-report")
    assert progress["status"] == "failed" and not progress["complete"]
    assert progress["pending_count"] == (1 if failed == {1} else 0)
    assert {item["netuid"] for item in progress["failed"]} == failed


@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_misbound_success_cannot_publish_alongside_terminal_failure(run, missing):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)

    def break_first_summary(n):
        if n == 2:
            path = run.output / ".pending-crawl/subnets/1/crawl/summary.json"
            if missing:
                path.unlink()
            else:
                path.write_text(json.dumps({**read(path), "org": "bittensor-subnet-1-registration-99"}))

    run.watch = break_first_summary
    run.fail = {2}
    assert run.invoke() == 1
    report = get(run.output, "/api/crawl-report")
    assert report["status"] == "failed" and report["failed_count"] == 1
    assert report["succeeded"][0]["netuid"] == 1
    assert assert_snapshot(run.output, run.lines) == old


@pytest.mark.parametrize(("failed", "args"), [({1, 2}, []), ({2}, ["--fail-fast"])])
def test_cold_failure_exposes_progress_but_no_scores(run, failed, args):
    run.fail = failed
    assert run.invoke(*args) == 1
    get(run.output, "/api/scores", 503)
    assert not (run.output / "subnet-scores.json").exists()
    assert all(row["score"] is row["activity"] is None for row in get(run.output, "/api/subnets")["data"])
    assert get(run.output, "/api/crawl-report")["pending_count"] == 0
    get(run.output, "/health", 503)
    assert len(get(run.output, "/api/crawl-report")["failed"]) == len(failed)
    run.fail.clear()
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)


def test_scoped_crawl_requires_separate_output_before_any_identity_changes(run, tmp_path, capsys):
    out = run.output
    assert run.invoke() == 0
    old = assert_snapshot(out, run.lines)
    replacement = [{**ROWS[0], "registered_at": 44, "subnet_name": "New", "github_repo": "team/new"}]
    assert run.invoke(command="resolve", rows=replacement) == 1

    def files():
        return {p: (p.stat().st_ino, p.read_bytes()) for p in out.rglob("*") if p.is_file()}

    before = files()
    assert run.invoke("--netuid", "1") == 1
    assert run.invoke(rows=replacement) == 1
    assert capsys.readouterr().err.count("separate --output-dir") == 3
    assert files() == before
    assert assert_snapshot(out, run.lines) == old
    scoped = tmp_path / "scoped"
    assert run.invoke("--netuid", "1", directory=scoped) == 0
    assert get(scoped, "/api/scores")["scores"][0]["rank_total"] == 1
    assert run.invoke(rows=replacement, directory=scoped) == 0
    assert get(scoped, "/api/subnets/1")["identity_epoch"]["registered_at"] == 44


def test_only_full_live_crawl_can_remove_deregistered_slots(run, monkeypatch):
    monkeypatch.setattr(cli, "_provider_from_args", lambda args: JsonSubnetIdentityProvider(run.fixture))
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    command = ["crawl", "--output-dir", str(run.output), "--verify-identities"]
    assert cli.main([*command, "--netuid", "1"]) == 1
    assert assert_snapshot(run.output, run.lines) == old

    run.fixture.write_text(json.dumps(ROWS[:1]))
    assert cli.main(command) == 0
    assert get(run.output, "/api/scores")["scores"][0]["rank_total"] == 1
    assert {e["netuid"] for e in get(run.output, "/api/identity-history")["events"]} == {2, 3}


def test_registration_rollover_with_warm_cache(run):
    out = run.output
    assert run.invoke() == 0
    assert_snapshot(out, run.lines)
    replacement = [{**ROWS[0], "registered_at": 44, "subnet_name": "New", "github_repo": "team/new"}, *ROWS[1:]]
    run.fail = {1, 2}
    assert run.invoke(rows=replacement) == 1
    get(out, "/api/scores", 503)
    assert get(out, "/api/subnets/1")["score"] is None
    [event] = get(out, "/api/identity-history")["events"]
    assert (out / event["archive_dir"] / "score.json").exists()
    run.fail.clear()
    assert run.invoke(rows=replacement) == 0
    row = get(out, "/api/subnets/1")
    assert row["identity_epoch"]["registered_at"] == 44
    assert row["summary"]["credited_repositories"] == ["team/new"]


@pytest.mark.parametrize(
    ("path", "change"),
    [
        ("subnets/1/identity-epoch.json", {"registered_at": 99}),
        ("subnets/1/crawl/summary.json", {"org": "bittensor-subnet-2-registration-22"}),
        ("subnets/1/crawl/summary.json", {"org": "bittensor-subnet-1-registration-99"}),
        ("subnet-targets.json", {"target": "other"}),
    ],
)
def test_tampered_binding_invalidates_entire_warm_ranking(run, path, change):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    marker = run.output / path
    stat = marker.stat()
    original = marker.read_bytes()
    replacement = marker.with_suffix(".tmp")
    replacement.write_text(json.dumps({**read(marker), **change}, indent=2, sort_keys=True) + "\n")
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(marker)
    get(run.output, "/api/scores", 503)
    assert all(row["score"] is None for row in get(run.output, "/api/subnets")["data"])
    get(run.output, "/api/subnets/2/score", 404)
    get(run.output, "/api/subnets/2/commits", 404)
    marker.write_bytes(original)
    assert assert_snapshot(run.output, run.lines) == old


def test_publication_retry_is_separate_from_acquisition(run, monkeypatch):
    write = crawler.write_score_outputs
    attempts = []

    def flaky(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("transient")
        return write(*args)

    monkeypatch.setattr(crawler, "write_score_outputs", flaky)
    assert run.invoke() == 0
    assert len(attempts) == 2
    old = assert_snapshot(run.output, run.lines)

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(crawler, "write_score_outputs", broken)
    assert run.invoke() == 1
    progress = get(run.output, "/api/crawl-report")
    assert progress["status"] == "failed"
    assert [r["netuid"] for r in progress["succeeded"]] == [1, 2]
    assert not progress["failed"]
    assert assert_snapshot(run.output, run.lines) == old


def test_failed_aggregate_swap_rolls_back_tree(run, monkeypatch):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.lines[1] = 1000
    replace = Path.replace

    def fail_commit(self, target):
        if target == run.output / "subnet-scores.json":
            get(run.output, "/api/scores", 503)
            raise OSError("cannot commit")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_commit)
    assert run.invoke() == 1
    assert assert_snapshot(run.output, {1: 3, 2: 30}) == old


def test_guarded_refresh_keeps_only_matching_snapshot(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    current = scheduler._identity_fingerprint(list(JsonSubnetIdentityProvider(run.fixture).fetch()))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: 1)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current)[0] == 1
    assert assert_snapshot(run.output, run.lines) == old
    current = ((1, 55, "Replacement", ("team/new", "", "", "", "")), *current[1:])
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current)[0] == 1
    get(run.output, "/api/scores", 503)


@pytest.mark.parametrize("change", [{"registered_at": 55}, {"github_repo": "team/new"}])
def test_guard_checks_failed_identity_again_before_publication(run, change):
    assert run.invoke() == 0
    run.fail = {2}
    changed = [ROWS[0], {**ROWS[1], **change}, ROWS[2]]
    run.watch = lambda n: run.fixture.write_text(json.dumps(changed))
    assert run.invoke("--verify-identities") == 1
    get(run.output, "/api/scores", 503)
    get(run.output, "/api/subnets/1/commits", 404)
    assert get(run.output, "/api/crawl-report")["status"] == "failed"


def test_scheduler_checks_published_identity_even_if_both_polls_match(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    current = scheduler._identity_fingerprint(list(JsonSubnetIdentityProvider(run.fixture).fetch()))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    run.fail = {2}
    # Both scheduler polls see the same identity, but the CLI saw a different
    # target at both of its reads during the first attempt.
    transient = [ROWS[0], {**ROWS[1], "github_repo": "team/transient"}, ROWS[2]]
    attempts = []

    def crawl(log_dir):
        if attempts:
            get(run.output, "/api/scores", 503)
        code = run.invoke("--verify-identities", rows=ROWS if attempts else transient)
        attempts.append(code)
        return code

    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (3, current, False)
    assert attempts == [3, 3]
    assert scheduler._snapshot_state(run.output, current) is scheduler._Snapshot.VERIFIED
    assert_failed_row(run.output, 2, "offline failure")


def test_restart_between_tree_rename_and_score_commit_recovers_previous(run, monkeypatch):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.lines[1] = 800
    replace = Path.replace

    def interrupt(self, target):
        if target == run.output / "subnet-scores.json":
            raise KeyboardInterrupt
        return replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run.invoke()
    get(run.output, "/api/scores", 503)
    assert run.invoke("--netuid", "1") == 1
    assert read(run.output / "identity-reconciliation.json")["status"] == "publishing"
    run.fail = {1, 2}
    assert run.invoke() == 1
    assert assert_snapshot(run.output, {1: 3, 2: 30}) == old
    run.fail.clear()
    assert run.invoke() == 0
    assert assert_snapshot(run.output, run.lines) != old


def test_request_spanning_publish_cannot_mix_rows(run, monkeypatch):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.lines[1] = 600
    overview = api._subnet_overview

    def switch_after_first(directory, **kwargs):
        result = overview(directory, **kwargs)
        if directory.name == "1":
            assert run.invoke() == 0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(api, "_subnet_overview", switch_after_first)
        response = get(run.output, "/api/subnets", 503)
        assert "data" not in response
    assert assert_snapshot(run.output, run.lines) != old


def test_snapshot_cutoff_survives_midnight_in_crawl_and_api_cache(run, monkeypatch):
    # The second subnet is acquired on the next day. Its future-authored
    # commit must stay outside the first day's snapshot, even after restart.
    write = crawler.write_crawl_outputs

    def with_future(result, directory, **kwargs):
        files = write(result, directory, **kwargs)
        if result.netuid == 2:
            path = directory / "commits.jsonl"
            path.write_text(json.dumps({**read(path), "authored_at": "2026-12-23T00:00:00Z"}))
        return files

    def midnight(n):
        if n == 2:
            monkeypatch.setattr(scoring, "_today_utc", lambda: date(2026, 12, 23))

    run.watch = midnight
    monkeypatch.setattr(crawler, "write_crawl_outputs", with_future)
    assert run.invoke() == 0
    scores = get(run.output, "/api/scores")
    assert scores["scoring_window"]["score_until"] == "2026-12-22"
    assert scores["scores"][1]["raw_metrics"]["credited_lines_added"] == 0
    for _ in range(2):
        row = get(run.output, "/api/subnets")["data"][1]
        assert row["activity"]["totals"]["lines_added"] == 0
        assert row["summary"]["credited_repositories"] == row["summary"]["top_paths"] == []
        assert get(run.output, "/api/subnets/2/activity") == row["activity"]
        for dataset in ("commits", "file-changes", "contributor-days", "repo-days", "org-days"):
            assert get(run.output, "/api/subnets/2/" + dataset)["data"] == []
        api._OVERVIEW_CACHE.clear()
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)


def flaky_fetch(monkeypatch, failing):
    """Fail the given 1-based identity reads. Return the call log and the retry delays."""
    fetch = JsonSubnetIdentityProvider.fetch
    calls, delays = [], []

    def flaky(self, netuids=None):
        calls.append(1)
        if failing(len(calls)):
            raise ConnectionError("rpc down")
        return fetch(self, netuids)

    monkeypatch.setattr(JsonSubnetIdentityProvider, "fetch", flaky)
    monkeypatch.setattr(cli.time, "sleep", delays.append)
    return calls, delays


def test_identity_check_survives_a_brief_outage(run, monkeypatch):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.lines[1] = 700
    calls, delays = flaky_fetch(monkeypatch, lambda n: n in (2, 3))
    assert run.invoke("--verify-identities") == 0
    assert len(calls) == 4 and delays == [5, 15]
    assert assert_snapshot(run.output, run.lines) != old


@pytest.mark.parametrize(("args", "code", "waited"), [(["--verify-identities"], 0, [5, 15]), ([], 1, [])])
def test_only_a_scheduled_crawl_waits_out_an_outage_at_its_start(run, monkeypatch, args, code, waited):
    _, delays = flaky_fetch(monkeypatch, lambda n: n <= 2)
    assert run.invoke(*args) == code
    assert delays == waited


@pytest.mark.parametrize("known_baseline", [True, False])
@pytest.mark.parametrize("first_failure", [1, 2])
def test_chain_outage_keeps_the_verified_ranking(run, monkeypatch, tmp_path, known_baseline, first_failure):
    # The outage starts before the crawl or during it, and outlasts the scheduler's own poll.
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    current = scheduler._identity_fingerprint(list(JsonSubnetIdentityProvider(run.fixture).fetch()))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: None)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: run.invoke("--verify-identities"))
    flaky_fetch(monkeypatch, lambda n: n >= first_failure)
    run.lines[1] = 700
    baseline = current if known_baseline else None
    assert scheduler._run_crawl_with_identity_guard(tmp_path, baseline) == (1, baseline, True)
    assert not (run.output / "identity-reconciliation.json").exists()
    assert assert_snapshot(run.output, {1: 3, 2: 30}) == old


def test_chain_outage_does_not_restore_a_ranking_known_to_be_outdated(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    changed = ((1, 55, "Replacement", ("team/new", "", "", "", "")),)
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: None)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: 1)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, changed)[0] == 1
    get(run.output, "/api/scores", 503)


@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("first_read_unknown", [True, False])
def test_first_poll_after_outage_is_compared_with_the_retained_ranking(run, monkeypatch, changed, first_read_unknown):
    assert run.invoke() == 0
    current = scheduler._identity_fingerprint(list(JsonSubnetIdentityProvider(run.fixture).fetch()))
    if changed:
        current = ((1, 55, "Replacement", ("team/new", "", "", "", "")), *current[1:])
    clock = [0]
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    if first_read_unknown:
        stat = Path.stat

        def flaky_stat(self, *args, **kwargs):
            if self == run.output / "subnet-scores.json" and clock[0] < 1800:
                raise OSError("ranking metadata unavailable")
            return stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", flaky_stat)
    assert scheduler._wait_for_crawl_trigger(3600, 900, None) == (changed, current)
    first_readable_poll = 1800 + scheduler.SNAPSHOT_READ_ATTEMPTS - 1 if first_read_unknown else 900
    assert clock[0] == (first_readable_poll if changed else 3600)


def test_scoped_crawl_cannot_publish_while_the_full_ranking_is_withheld(run, capsys):
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    run.fail = {1, 2}
    assert run.invoke(rows=replacement) == 1
    assert not (run.output / "subnet-scores.json").exists()
    run.fail.clear()
    assert run.invoke("--netuid", "1", rows=replacement) == 1
    assert "separate --output-dir" in capsys.readouterr().err
    get(run.output, "/api/scores", 503)
    # An interrupted first swap can leave the markers only in the tree set aside.
    (run.output / "subnets").rename(run.output / ".previous-subnets")
    assert run.invoke("--netuid", "1", rows=replacement) == 1
    (run.output / ".previous-subnets").rename(run.output / "subnets")
    assert run.invoke(rows=replacement) == 0
    assert len(get(run.output, "/api/scores")["scores"]) == 3


def test_partial_crawl_does_not_advance_incremental_state(run, monkeypatch, tmp_path):
    acquire = crawler.crawl_repositories
    finalized = {}

    def partial(target, *args, **kwargs):
        result = acquire(target, *args, **kwargs)
        result.run.status = "partial" if result.netuid == 1 else "success"
        return result

    monkeypatch.setattr(crawler, "crawl_repositories", partial)
    monkeypatch.setattr(
        crawler, "finalize_crawl_state", lambda state, db, **kwargs: finalized.update({state.run.run_id: kwargs})
    )
    assert run.invoke("--state-db", str(tmp_path / "state.sqlite")) == 3
    assert finalized == {"run-1": {"update_repo_states": False}, "run-2": {}}


def test_state_error_after_publication_keeps_the_new_ranking(run, monkeypatch, tmp_path, capsys):
    def locked(*args, **kwargs):
        raise Exception("database is locked")

    monkeypatch.setattr(crawler, "finalize_crawl_state", locked)
    assert run.invoke("--state-db", str(tmp_path / "state.sqlite")) == 1
    assert "could not save incremental crawl state: database is locked" in capsys.readouterr().err
    assert_snapshot(run.output, run.lines)


@pytest.fixture
def incremental(tmp_path, monkeypatch):
    """Real Git history and SQLite state, with only GitHub discovery replaced."""
    source, output, fixture = tmp_path / "source", tmp_path / "output", tmp_path / "input.json"

    def git(*args):
        identity = ["-c", "user.name=Dev", "-c", "user.email=dev@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(source), *identity, *args], check=True, capture_output=True)

    def commit(name, authored_at):
        (source / name).write_text("x = 1\n")
        git("add", ".")
        git("commit", "-m", name, "--date", authored_at)

    source.mkdir()
    git("init", "-b", "main")
    repo = RepoInfo(
        name="one", full_name="team/one", clone_url=source.as_uri(), ssh_url="", default_branch="main",
        pushed_at=None, archived=False, fork=False, private=False, language=None,
    )
    fixture.write_text(json.dumps(ROWS[:1]))
    monkeypatch.setattr(cli, "_resolver_config_from_args", lambda args: None)
    monkeypatch.setattr(cli, "token_from_env", lambda name: None)
    monkeypatch.setattr(crawler, "list_repositories_from_urls", lambda urls, **kwargs: [repo])
    monkeypatch.setattr(scoring, "_today_utc", lambda: date(2026, 12, 22))

    def crawl(*args):
        return cli.main([
            "crawl", "--from-json", str(fixture), "--output-dir", str(output), "--cache-dir", str(tmp_path / "cache"),
            "--state-db", str(tmp_path / "state.sqlite"), *args,
        ])

    def paths():
        return [row["path"] for row in get(output, "/api/subnets/1/file-changes")["data"]]

    return SimpleNamespace(commit=commit, crawl=crawl, paths=paths)


def test_unpublished_incremental_crawl_repeats_its_commits(incremental, monkeypatch):
    incremental.commit("first.py", "2026-12-22T09:00:00Z")
    assert incremental.crawl() == 0
    assert incremental.paths() == ["first.py"]
    incremental.commit("second.py", "2026-12-22T10:00:00Z")
    with monkeypatch.context() as patch:
        flaky_fetch(patch, lambda n: n > 1)
        assert incremental.crawl("--verify-identities") == 1
    assert incremental.paths() == ["first.py"]
    assert incremental.crawl() == 0
    assert incremental.paths() == ["second.py"]
    assert incremental.crawl() == 0
    assert incremental.paths() == []


def test_incremental_crawl_over_midnight_credits_the_new_day_next_time(incremental, monkeypatch):
    incremental.commit("first.py", "2026-12-22T21:00:00Z")
    assert incremental.crawl() == 0
    incremental.commit("second.py", "2026-12-23T00:05:00Z")
    assert incremental.crawl() == 0
    assert incremental.paths() == []
    monkeypatch.setattr(scoring, "_today_utc", lambda: date(2026, 12, 23))
    assert incremental.crawl() == 0
    assert incremental.paths() == ["second.py"]
    assert incremental.crawl() == 0
    assert incremental.paths() == []


@pytest.mark.parametrize(
    ("until", "ahead", "kept"),
    [
        (None, timedelta(0), []),
        (None, timedelta(days=1), []),
        (None, timedelta(microseconds=-1), ["head"]),
        # A wrong clock must not repeat the same delta for years.
        (None, timedelta(days=9999), ["head"]),
        # An explicit end is part of the saved scope, so later commits are never due.
        ("2100-01-01T00:00:00Z", timedelta(0), ["head"]),
    ],
)
def test_only_commits_of_the_next_window_hold_a_repository_head(until, ahead, kept):
    window = Window.from_summary({"score_as_of": "2100-01-01", "history_until": until})
    head = SimpleNamespace(repo="team/one")
    other = SimpleNamespace(repo="team/other")
    commit = SimpleNamespace(repo="team/one", authored_at=datetime(2100, 1, 2, tzinfo=UTC) + ahead)
    result = SimpleNamespace(commits=[commit], repo_state_updates=[head, other])
    settled = crawler._settled_updates(result, window)
    assert settled == ([head, other] if kept else [other])


def guard(run, monkeypatch, tmp_path, polls, views):
    """Run the scheduler guard with fixed polls. Each crawl reads views[n] first, then ROWS."""
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: polls)
    attempts = []

    def crawl(log_dir):
        run.watch = lambda n: run.fixture.write_text(json.dumps(ROWS))
        attempts.append(run.invoke("--verify-identities", rows=views[min(len(attempts), len(views) - 1)]))
        return attempts[-1]

    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    baseline = scheduler._identity_fingerprint([*map_rows(run, ROWS)])
    return scheduler._run_crawl_with_identity_guard(tmp_path, baseline), attempts


def map_rows(run, rows):
    run.fixture.write_text(json.dumps(rows))
    return JsonSubnetIdentityProvider(run.fixture).fetch()


OTHER_ROWS = [{**ROWS[0], "github_repo": "other/repo"}, *ROWS[1:]]


@pytest.mark.parametrize("cold", [True, False])
@pytest.mark.parametrize("chain_reachable", [True, False])
def test_guard_retries_when_only_the_crawl_saw_a_change(run, monkeypatch, tmp_path, cold, chain_reachable):
    if not cold:
        assert run.invoke() == 0
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    polls = current if chain_reachable else None
    result, attempts = guard(run, monkeypatch, tmp_path, polls, [OTHER_ROWS, ROWS])
    assert attempts == [1, 0] and result == (0, current, False)
    assert_snapshot(run.output, run.lines)


def test_guard_bounds_retries_when_every_crawl_sees_a_change(run, monkeypatch, tmp_path):
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    result, attempts = guard(run, monkeypatch, tmp_path, current, [OTHER_ROWS])
    assert attempts == [1, 1, 1] and result == (1, current, False)
    get(run.output, "/api/scores", 503)
    # The final marker must not make a later unrelated failure look like a change.
    assert not read(run.output / "identity-reconciliation.json").get("identity_changed")


@pytest.mark.parametrize("settles_on", ["published", "previous"])
def test_outage_after_publishing_other_identities_is_settled_by_the_next_poll(
    run, monkeypatch, tmp_path, settles_on
):
    assert run.invoke() == 0
    previous = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    published = scheduler._identity_fingerprint(list(map_rows(run, OTHER_ROWS)))
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: run.invoke("--verify-identities", rows=OTHER_ROWS))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: None)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, previous) == (0, None, False)
    live = published if settles_on == "published" else previous
    clock = [0]
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: live)
    assert scheduler._wait_for_crawl_trigger(86400, 900, None) == (live is previous, live)


@pytest.mark.parametrize("name", ["subnet-scores.json", "subnet-targets.json"])
@pytest.mark.parametrize("failing_read", [1, 2, 3, 4])
def test_transient_read_error_never_discards_the_verified_ranking(run, monkeypatch, tmp_path, name, failing_read):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: run.invoke())
    opened, reads = Path.open, []

    def flaky(self, *args, **kwargs):
        if self == run.output / name:
            reads.append(1)
            if len(reads) == failing_read:
                raise OSError("transient")
        return opened(self, *args, **kwargs)

    run.fail = {1, 2}
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", flaky)
        assert scheduler._run_crawl_with_identity_guard(tmp_path, current)[0] == 1
    assert assert_snapshot(run.output, run.lines) == old


@pytest.mark.parametrize("crash", ["before_report", "before_unlink", "after_unlink"])
def test_recovery_reports_a_committed_generation_as_complete(run, monkeypatch, crash):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.lines[1] = 800
    unlink = Path.unlink
    write = crawler.write_json_atomic

    def interrupt_report(path, payload):
        if path == run.output / "crawl-report.json" and payload["complete"]:
            raise KeyboardInterrupt
        write(path, payload)

    def interrupt(self, *args, **kwargs):
        if self == run.output / "identity-reconciliation.json":
            if crash == "after_unlink":
                unlink(self, *args, **kwargs)
            raise KeyboardInterrupt
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        if crash == "before_report":
            patch.setattr(crawler, "write_json_atomic", interrupt_report)
        else:
            patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run.invoke()
    recover_publication(run.output)
    assert assert_snapshot(run.output, run.lines) != old
    scores = get(run.output, "/api/scores")
    assert scores["crawl_progress"]["run_id"] == scores["run_id"]
    assert scores["crawl_progress"]["status"] == "complete" and scores["crawl_progress"]["complete"]
    for row in get(run.output, "/api/crawl-report")["succeeded"]:
        assert Path(row["output_dir"]).is_dir()
        assert all(Path(name).is_file() for name in row["written_files"])


@pytest.mark.parametrize("persistent", [False, True])
def test_unreadable_epoch_never_archives_or_invalidates_an_unchanged_subnet(run, monkeypatch, persistent):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    marker = run.output / "subnets/1/identity-epoch.json"
    read_text = Path.read_text
    failed = False

    def flaky(self, *args, **kwargs):
        nonlocal failed
        if self == marker and (persistent or not failed):
            failed = True
            raise OSError("temporary marker read error")
        return read_text(self, *args, **kwargs)

    run.fail = {1, 2}
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", flaky)
        assert run.invoke() == 1
    assert failed
    assert not (run.output / "subnet-history/1").exists()
    assert assert_snapshot(run.output, run.lines) == old


@pytest.mark.parametrize("phase", ["before", "after"])
def test_guard_preserves_ranking_after_exhausting_read_retries(run, monkeypatch, tmp_path, phase):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    read_text = Path.read_text
    failing = phase == "before"
    failures = 0

    def flaky(self, *args, **kwargs):
        nonlocal failures
        if failing and self == run.output / "subnet-scores.json":
            failures += 1
            raise OSError("storage unavailable")
        return read_text(self, *args, **kwargs)

    def crawl(log_dir):
        nonlocal failing
        failing = False
        code = run.invoke()
        failing = phase == "after"
        return code

    run.fail = {1, 2}
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", flaky)
        code, baseline, owed = scheduler._run_crawl_with_identity_guard(tmp_path, current)
    assert code == 1 and not owed and failures == scheduler.SNAPSHOT_READ_ATTEMPTS
    assert baseline == (current if phase == "before" else None)
    assert assert_snapshot(run.output, run.lines) == old


def test_live_restart_keeps_recovered_tree_hidden_until_identity_reconciliation(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    unlink = Path.unlink

    def interrupt(self, *args, **kwargs):
        if self == run.output / "identity-reconciliation.json":
            raise KeyboardInterrupt
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run.invoke()

    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    current = scheduler._identity_fingerprint(list(map_rows(run, replacement)))
    observed = []
    fetch = JsonSubnetIdentityProvider.fetch

    def observe():
        observed.append(api.handle_api_request(run.output, "/api/scores").status)

    def fetch_live(self, netuids=None):
        observe()
        return fetch(self, netuids)

    def remove_guard(self, *args, **kwargs):
        result = unlink(self, *args, **kwargs)
        if self == run.output / "identity-reconciliation.json":
            observe()
        return result

    monkeypatch.setattr(Path, "unlink", remove_guard)
    monkeypatch.setattr(JsonSubnetIdentityProvider, "fetch", fetch_live)
    monkeypatch.setattr(cli, "_provider_from_args", lambda args: JsonSubnetIdentityProvider(run.fixture))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    command = ["crawl", "--output-dir", str(run.output), "--verify-identities"]
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: cli.main(command))
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current)[0] == 0
    assert observed[-1] == 200 and set(observed[:-1]) == {503}
    assert get(run.output, "/api/scores")["scores"][0]["epoch_id"] == "registration-44"


def schedule(run, monkeypatch, tmp_path, reachable, until, *, run_on_start=True, rows=ROWS):
    """Run the real scheduler loop and CLI on a fake clock. Each subnet takes 10 minutes to crawl.

    Return the time each crawl started and ended, and the API status after it.
    """
    clock, crawls = [0], []
    fetch = JsonSubnetIdentityProvider.fetch

    def advance(seconds):
        clock[0] += seconds
        if clock[0] > until:
            raise KeyboardInterrupt

    def fetch_live(self, netuids=None):
        if not reachable(clock[0]):
            raise ConnectionError("rpc down")
        return fetch(self, netuids)

    def crawl(log_dir):
        started = clock[0]
        advance(1)
        code = run.invoke("--verify-identities", rows=rows)
        crawls.append((started, clock[0], code, api.handle_api_request(run.output, "/api/scores").status))
        return code

    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    monkeypatch.setenv("TAO_CRAWL_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", str(run_on_start))
    for name in ("INTERVAL_SECONDS", "IDENTITY_CHECK_SECONDS"):
        monkeypatch.delenv(f"TAO_CRAWL_{name}", raising=False)
    run.fixture.write_text(json.dumps(rows))
    run.watch = lambda n: advance(600)
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler.time, "sleep", advance)
    monkeypatch.setattr(JsonSubnetIdentityProvider, "fetch", fetch_live)
    monkeypatch.setattr(
        scheduler,
        "_fetch_live_identity_fingerprint",
        lambda: scheduler._identity_fingerprint(list(JsonSubnetIdentityProvider(run.fixture).fetch())),
    )
    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    with pytest.raises(KeyboardInterrupt):
        scheduler.main()
    return crawls


HOUR = 3600


@pytest.mark.parametrize("cold", [True, False])
@pytest.mark.parametrize("down_from", [0, 1, 300], ids=["before_start", "before_crawl", "during_crawl"])
def test_scheduler_recrawls_soon_after_a_chain_outage(run, monkeypatch, tmp_path, cold, down_from):
    if not cold:
        assert run.invoke() == 0
        run.lines[1] = 700
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: not down_from <= now < 3 * HOUR, 30 * HOUR)
    failed, recovered, regular = crawls
    assert failed[2:] == (1, 503 if cold else 200)
    assert 3 * HOUR <= recovered[0] <= 3 * HOUR + 900
    assert recovered[2:] == (0, 200)
    assert_snapshot(run.output, run.lines)
    # The normal interval applies again once a crawl has succeeded.
    assert regular[0] == recovered[1] + 24 * HOUR


@pytest.mark.parametrize(("full_disk_crawls", "unreadable_marker"), [(1, False), (3, False), (1, True)])
def test_scheduler_recrawls_soon_when_the_final_report_cannot_be_saved(
    run, monkeypatch, tmp_path, caplog, full_disk_crawls, unreadable_marker
):
    assert run.invoke() == 0
    run.lines[1] = 700
    write, invoke_cli, runs = crawler.write_json_atomic, run.invoke, []
    read_text, unreadable = Path.read_text, []

    def invoke(*args, **kwargs):
        runs.append(1)
        unreadable.clear()
        code = invoke_cli(*args, **kwargs)
        if unreadable_marker and len(runs) == 1:
            unreadable.append(run.output / "identity-reconciliation.json")
        return code

    def flaky_read(self, *args, **kwargs):
        if self in unreadable:
            raise OSError("storage unavailable")
        return read_text(self, *args, **kwargs)

    def full_disk(path, payload):
        if path == run.output / "crawl-report.json" and payload["complete"] and len(runs) <= full_disk_crawls:
            raise OSError("no space left on device")
        write(path, payload)

    run.invoke = invoke
    monkeypatch.setattr(Path, "read_text", flaky_read)
    monkeypatch.setattr(crawler, "write_json_atomic", full_disk)
    monkeypatch.setattr(publication, "write_json_atomic", full_disk)
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: True, 12 * HOUR)
    assert [crawl[2:] for crawl in crawls] == [(1, 503)] * full_disk_crawls + [(0, 200)]
    gaps = [after[0] - before[1] for before, after in zip(crawls, crawls[1:], strict=False)]
    assert gaps == [900, 1800, 3600][:full_disk_crawls]
    assert "Retaining the verified snapshot" not in caplog.text
    assert_snapshot(run.output, run.lines)


def interrupt_before_marker_removal(run, monkeypatch):
    """Stop at the end of registration reconciliation or publication, whichever happens first."""
    unlink = Path.unlink

    def killed(self, *args, **kwargs):
        if self == run.output / "identity-reconciliation.json":
            raise KeyboardInterrupt
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", killed)
        with pytest.raises(KeyboardInterrupt):
            run.invoke()
    get(run.output, "/api/scores", 503)


@pytest.mark.parametrize("interrupted", ["publishing", "in_progress", None])
def test_restart_without_an_immediate_run_still_restores_an_interrupted_publication(
    run, monkeypatch, tmp_path, interrupted
):
    if interrupted != "in_progress":
        assert run.invoke() == 0
    if interrupted:
        interrupt_before_marker_removal(run, monkeypatch)
        assert read(run.output / "identity-reconciliation.json")["status"] == interrupted
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: True, 30 * HOUR, run_on_start=False)
    assert [(crawl[0], *crawl[2:]) for crawl in crawls][:1] == [(900 if interrupted else 24 * HOUR, 0, 200)]
    assert_snapshot(run.output, run.lines)


@pytest.mark.parametrize("replaced", [True, False])
def test_restart_without_an_immediate_run_finishes_a_stopped_crawl(run, monkeypatch, tmp_path, replaced):
    # The scheduler was stopped during its first crawl, or after a crawl retired an outdated ranking.
    rows = ROWS
    if replaced:
        assert run.invoke() == 0
        rows = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]

    def stop(n):
        raise KeyboardInterrupt

    run.watch = stop
    with pytest.raises(KeyboardInterrupt):
        run.invoke(rows=rows)
    get(run.output, "/api/scores", 503)
    assert not (run.output / "identity-reconciliation.json").exists()
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: True, 20 * HOUR, run_on_start=False, rows=rows)
    assert [(crawl[0], *crawl[2:]) for crawl in crawls] == [(900, 0, 200)]


@pytest.mark.parametrize("unused", [True, False])
def test_restart_without_an_immediate_run_keeps_the_normal_interval(run, monkeypatch, tmp_path, unused):
    if not unused:
        assert run.invoke() == 0
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: True, 30 * HOUR, run_on_start=False)
    assert [crawl[0] for crawl in crawls] == [24 * HOUR]


@pytest.mark.parametrize("down_until", [0, 3 * HOUR])
def test_restart_without_an_immediate_run_notices_a_changed_registration(run, monkeypatch, tmp_path, down_until):
    # The registration changed while the scheduler was stopped, so both polls already see the new one.
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    crawls = schedule(
        run, monkeypatch, tmp_path, lambda now: now >= down_until, 20 * HOUR, run_on_start=False, rows=replacement
    )
    assert [(crawl[0], *crawl[2:]) for crawl in crawls] == [(max(900, down_until), 0, 200)]
    assert get(run.output, "/api/scores")["scores"][0]["epoch_id"] == "registration-44"


@pytest.mark.parametrize("known_baseline", [True, False])
@pytest.mark.parametrize("long_outage", [True, False])
def test_scheduler_restores_an_interrupted_publication_soon_after_an_outage(
    run, monkeypatch, tmp_path, caplog, known_baseline, long_outage
):
    assert run.invoke() == 0
    interrupt_before_marker_removal(run, monkeypatch)
    reads = []

    def reachable(now):
        reads.append(now)
        if known_baseline and len(reads) == 1:
            return True
        # A short outage ends after the CLI's last retry. The scheduler's poll right after it succeeds.
        failed_reads = len(cli.IDENTITY_CHECK_RETRY_DELAYS) + (2 if known_baseline else 3)
        return now >= 3 * HOUR if long_outage else len(reads) > failed_reads

    crawls = schedule(run, monkeypatch, tmp_path, reachable, 12 * HOUR)
    assert [crawl[2:] for crawl in crawls] == [(1, 503), (0, 200)]
    crawl_ended = 1 + sum(cli.IDENTITY_CHECK_RETRY_DELAYS)
    polls = range(crawl_ended + 900, 4 * HOUR, 900)
    assert crawls[1][0] == next(now for now in polls if now >= 3 * HOUR or not long_outage)
    assert "Retaining the verified snapshot" not in caplog.text
    assert_snapshot(run.output, run.lines)


@pytest.mark.parametrize("read_error", [True, False])
def test_new_registration_hides_the_old_ranking_before_the_crawl(run, monkeypatch, tmp_path, read_error):
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    current = scheduler._identity_fingerprint(list(map_rows(run, replacement)))
    read_text, crawling = Path.read_text, []

    def flaky(self, *args, **kwargs):
        # No marker exists yet. A failed read must not pass for one that already hides the ranking.
        if read_error and not crawling and self == run.output / "identity-reconciliation.json":
            raise OSError("transient lookup failure")
        return read_text(self, *args, **kwargs)

    def crawl(log_dir):
        crawling.append(1)
        get(run.output, "/api/scores", 503)
        return run.invoke("--verify-identities", rows=replacement)

    monkeypatch.setattr(Path, "read_text", flaky)
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (0, current, False)
    assert get(run.output, "/api/scores")["scores"][0]["epoch_id"] == "registration-44"


@pytest.mark.parametrize("fault", ["none", "read", "stat", "both"])
def test_interrupted_first_publication_survives_marker_io_errors(run, monkeypatch, tmp_path, fault):
    # The new tree is in place but there is no aggregate to verify on a cold start.
    marker = run.output / "identity-reconciliation.json"
    scores = run.output / "subnet-scores.json"
    replace = Path.replace

    def interrupt(self, target):
        if target == scores:
            raise KeyboardInterrupt
        return replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run.invoke()
    transaction = read(marker)
    assert transaction["status"] == "publishing" and not scores.exists()
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: -9)

    with monkeypatch.context() as patch:
        fail_file_io(patch, marker, fault)
        assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (-9, current, True)

    assert read(marker) == transaction
    get(run.output, "/api/scores", 503)
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)


def fail_file_io(patch, path, fault):
    def failing(operation):
        def wrapped(self, *args, **kwargs):
            if self == path:
                raise OSError("file unavailable")
            return operation(self, *args, **kwargs)

        return wrapped

    if fault in {"read", "both"}:
        patch.setattr(Path, "read_text", failing(Path.read_text))
    if fault in {"stat", "both"}:
        patch.setattr(Path, "stat", failing(Path.stat))


@pytest.mark.parametrize("fault", ["none", "read", "stat", "both"])
def test_guard_creation_with_missing_marker_during_io_errors(run, monkeypatch, fault):
    assert run.invoke() == 0
    marker = run.output / "identity-reconciliation.json"
    assert not marker.exists()
    with monkeypatch.context() as patch:
        fail_file_io(patch, marker, fault)
        scheduler._write_identity_guard_failure("registration changed")
    assert read(marker)["status"] == "failed"
    get(run.output, "/api/scores", 503)


def test_ranking_stat_error_does_not_retire_scores_or_set_a_baseline(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: 1)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)
    with monkeypatch.context() as patch:
        fail_file_io(patch, run.output / "subnet-scores.json", "stat")
        assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (1, None, False)
    assert assert_snapshot(run.output, run.lines) == old


@pytest.mark.parametrize("failure", ["locked", "disk_full"])
def test_guard_write_failure_is_logged_and_retried(run, monkeypatch, tmp_path, caplog, failure):
    current = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)
    monkeypatch.setattr(scheduler, "run_crawl", lambda log_dir: 1)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)

    def full(*args, **kwargs):
        raise OSError("no space left on device")

    if failure == "locked":
        with publication.output_writer(run.output):
            outcome = scheduler._run_crawl_with_identity_guard(tmp_path, current)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(scheduler, "write_json_atomic", full)
            outcome = scheduler._run_crawl_with_identity_guard(tmp_path, current)
    assert outcome == (1, current, True)
    assert "Could not confirm" in caplog.text
    assert not (run.output / "identity-reconciliation.json").exists()
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (1, current, False)
    assert read(run.output / "identity-reconciliation.json")["status"] == "failed"


def test_changed_registration_waits_for_writer_then_hides_scores_before_crawl(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    current = scheduler._identity_fingerprint(list(map_rows(run, replacement)))
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)

    def crawl(log_dir):
        get(run.output, "/api/scores", 503)
        return run.invoke("--verify-identities", rows=replacement)

    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)
    with publication.output_writer(run.output):
        # No crawl ran, so there is no exit code.
        assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (None, current, True)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (0, current, False)
    assert get(run.output, "/api/scores")["scores"][0]["epoch_id"] == "registration-44"


def disk_full_for_guards(monkeypatch, full):
    """Fail the scheduler's own marker writes while full() is true. Return the number of attempts."""
    write, attempts = scheduler.write_json_atomic, []

    def flaky(*args, **kwargs):
        attempts.append(1)
        if full(len(attempts)):
            raise OSError("no space left on device")
        write(*args, **kwargs)

    monkeypatch.setattr(scheduler, "write_json_atomic", flaky)
    return attempts


def test_brief_write_error_does_not_leave_a_replaced_registration_visible(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    current = scheduler._identity_fingerprint(list(map_rows(run, replacement)))
    attempts = disk_full_for_guards(monkeypatch, lambda attempt: attempt < 3)
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint_safely", lambda: current)

    def crawl(log_dir):
        get(run.output, "/api/scores", 503)
        return run.invoke("--verify-identities", rows=replacement)

    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    assert scheduler._run_crawl_with_identity_guard(tmp_path, current) == (0, current, False)
    assert len(attempts) == 3


@pytest.mark.parametrize("chain_down", [False, True])
def test_full_disk_hides_a_replaced_registration_soon_after_space_is_freed(run, monkeypatch, tmp_path, chain_down):
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    freed, reachable_again, now, hidden = 10 * HOUR, 14 * HOUR if chain_down else 0, [0], []

    def reachable(clock):
        now[0] = clock
        return clock < 5 * HOUR or clock >= reachable_again

    disk_full_for_guards(monkeypatch, lambda attempt: scheduler.time.monotonic() < freed)
    write_guard = scheduler._write_identity_guard_failure

    def guard(*args, **kwargs):
        written = write_guard(*args, **kwargs)
        if written and not hidden:
            hidden.append(scheduler.time.monotonic())
            get(run.output, "/api/scores", 503)
        return written

    monkeypatch.setattr(scheduler, "_write_identity_guard_failure", guard)
    crawls = schedule(run, monkeypatch, tmp_path, reachable, 20 * HOUR, rows=replacement)
    assert freed <= hidden[0] <= freed + 1000
    # No crawl ran while the old ranking could not be hidden, so there is no reason to back off.
    assert [crawl[2:] for crawl in crawls] == [(0, 200)]
    assert max(freed, reachable_again) <= crawls[0][0] <= max(freed, reachable_again) + 1000
    assert get(run.output, "/api/scores")["scores"][0]["epoch_id"] == "registration-44"


@pytest.mark.parametrize(("code", "gaps"), [(-9, [900, 1800, 3600]), (1, [24 * HOUR] * 3)])
@pytest.mark.parametrize("cold", [True, False])
def test_killed_crawl_is_retried_early_with_backoff(run, monkeypatch, tmp_path, code, gaps, cold):
    if not cold:
        assert run.invoke() == 0
    invoke, runs = run.invoke, []

    def killed(*args, **kwargs):
        runs.append(1)
        return code if len(runs) <= 3 else invoke(*args, **kwargs)

    run.invoke = killed
    crawls = schedule(run, monkeypatch, tmp_path, lambda now: True, sum(gaps) + 2 * HOUR)
    assert [crawl[2:] for crawl in crawls] == [(code, 503 if cold else 200)] * 3 + [(0, 200)]
    assert [after[0] - before[1] for before, after in zip(crawls, crawls[1:], strict=False)] == gaps
    assert_snapshot(run.output, run.lines)


def test_guard_is_retried_at_the_next_poll_while_the_next_crawl_backs_off(run, monkeypatch, tmp_path):
    assert run.invoke() == 0
    replacement = [{**ROWS[0], "registered_at": 44}, *ROWS[1:]]
    now, runs, hidden = scheduler.time, [], []

    def killed(*args, **kwargs):
        runs.append(1)
        if len(runs) == 2:  # The registration changes during the first early retry, while the disk is full.
            run.fixture.write_text(json.dumps(replacement))
        return -9

    run.invoke = killed
    disk_full_for_guards(monkeypatch, lambda attempt: attempt <= 3)
    write_guard = scheduler._write_identity_guard_failure

    def guard(*args, **kwargs):
        written = write_guard(*args, **kwargs)
        if written and not hidden:
            hidden.append(now.monotonic())
            get(run.output, "/api/scores", 503)
        return written

    monkeypatch.setattr(scheduler, "_write_identity_guard_failure", guard)
    crawls = schedule(run, monkeypatch, tmp_path, lambda clock: True, 1.5 * HOUR)
    assert [crawl[3] for crawl in crawls] == [200, 200, 503]
    assert 900 <= hidden[0] - crawls[1][1] <= 910
    assert 1800 <= crawls[2][0] - crawls[1][1] <= 1810


def test_disabled_polling_makes_no_chain_reads_or_guard_decisions(run, monkeypatch, tmp_path):
    def unexpected(*args, **kwargs):
        raise AssertionError("polling is disabled")

    starts, clock = [], [0]

    def crawl(log_dir):
        starts.append(clock[0])
        if len(starts) == 3:
            raise KeyboardInterrupt
        return -9

    for name in ("_fetch_live_identity_fingerprint_safely", "_run_crawl_with_identity_guard", "_read_marker"):
        monkeypatch.setattr(scheduler, name, unexpected)
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    monkeypatch.setenv("TAO_CRAWL_IDENTITY_CHECK_SECONDS", "0")
    monkeypatch.setenv("TAO_CRAWL_INTERVAL_SECONDS", "86400")
    monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", "true")
    monkeypatch.setenv("TAO_CRAWL_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    with pytest.raises(KeyboardInterrupt):
        scheduler.main()
    assert starts == [0, 24 * HOUR, 48 * HOUR]


@pytest.mark.parametrize("failing_write", [None, 1, 3])
@pytest.mark.parametrize("chain_reachable", [True, False])
def test_change_seen_by_every_attempt_is_bounded_and_owed_if_unsettled(
    run, monkeypatch, tmp_path, chain_reachable, failing_write
):
    baseline = scheduler._identity_fingerprint(list(map_rows(run, ROWS)))
    crawls, writes = [], []

    def crawl(log_dir):
        crawls.append(1)
        run.watch = lambda n: run.fixture.write_text(json.dumps(ROWS))
        return run.invoke("--verify-identities", rows=OTHER_ROWS)

    write_guard = scheduler._write_identity_guard_failure

    def guard(*args, **kwargs):
        writes.append(1)
        return len(writes) != failing_write and write_guard(*args, **kwargs)

    monkeypatch.setattr(scheduler, "run_crawl", crawl)
    monkeypatch.setattr(scheduler, "_write_identity_guard_failure", guard)
    monkeypatch.setattr(
        scheduler, "_fetch_live_identity_fingerprint_safely", lambda: baseline if chain_reachable else None
    )
    owed = not chain_reachable or failing_write is not None
    assert scheduler._run_crawl_with_identity_guard(tmp_path, baseline) == (1, baseline, owed)
    assert len(crawls) == (1 if failing_write == 1 else 3)
