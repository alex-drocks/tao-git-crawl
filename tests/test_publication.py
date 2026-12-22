"""Exercise CLI acquisition, the scheduler guard, and the public and file reader contracts."""

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tao_git_crawl import api, cli, crawler, scheduler, scoring
from tao_git_crawl.providers import JsonSubnetIdentityProvider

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
            run=SimpleNamespace(status="success", run_id=f"run-{netuid}"),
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
                "status": "success",
                "repositories": {"crawled": 1},
                "history_since": "2025-12-22",
            },
            "commits.jsonl": {**key, "authored_at": "2026-12-22T23:30:00Z"},
            "file_changes.jsonl": {**key, "path": "app.py", "additions": state.lines[result.netuid]},
        }
        for name, row in rows.items():
            (directory / name).write_text(json.dumps(row))
        return list(directory.iterdir())

    def invoke(*args, rows=ROWS, command="crawl"):
        fixture.write_text(json.dumps(rows))
        return cli.main([command, "--from-json", str(fixture), "--output-dir", str(output), *args])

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


@pytest.mark.parametrize(("failed", "args", "code"), [({2}, [], 3), ({1}, ["--fail-fast"], 1), ({1, 2}, [], 1)])
def test_failed_refresh_never_replaces_verified_scores(run, failed, args, code):
    assert run.invoke() == 0
    old = assert_snapshot(run.output, run.lines)
    run.fail = failed
    run.lines = {1: 500, 2: 100}
    assert run.invoke(*args) == code
    assert assert_snapshot(run.output, {1: 3, 2: 30}) == old
    progress = get(run.output, "/api/crawl-report")
    assert progress["status"] == "failed" and not progress["complete"]
    assert progress["pending_count"] == (1 if args else 0)
    assert {item["netuid"] for item in progress["failed"]} == failed


def test_cold_failure_exposes_progress_but_no_scores(run):
    run.fail = {2}
    assert run.invoke() == 3
    get(run.output, "/api/scores", 503)
    get(run.output, "/api/subnets/1/score", 404)
    assert get(run.output, "/api/crawl-report")["pending_count"] == 0
    run.fail.add(1)
    assert run.invoke() == 1
    get(run.output, "/health", 503)
    assert len(get(run.output, "/api/crawl-report")["failed"]) == 2
    run.fail.clear()
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)


def test_scope_and_registration_rollover_with_warm_cache(run):
    out = run.output
    assert run.invoke() == 0
    old = assert_snapshot(out, run.lines)
    replacement = [{**ROWS[0], "registered_at": 44, "subnet_name": "New", "github_repo": "team/new"}]
    assert run.invoke(command="resolve", rows=replacement) == 1
    assert assert_snapshot(out, run.lines) == old
    assert run.invoke("--netuid", "1") == 0
    assert get(out, "/api/scores")["scores"][0]["rank_total"] == 1
    assert (out / "subnets/2/crawl/commits.jsonl").exists()
    assert get(out, "/api/subnets/2")["score"] is None
    assert get(out, "/api/subnets")["data"][1]["activity"] is None
    get(out, "/api/subnets/2/score", 404)
    run.fail = {1}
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


def test_tampered_marker_invalidates_entire_ranking(run):
    assert run.invoke() == 0
    assert_snapshot(run.output, run.lines)
    marker = run.output / "subnets/1/identity-epoch.json"
    marker.write_text(json.dumps({**read(marker), "registered_at": 99}))
    get(run.output, "/api/scores", 503)
    assert all(row["score"] is None for row in get(run.output, "/api/subnets")["data"])
    get(run.output, "/api/subnets/2/score", 404)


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


def test_guard_checks_again_before_publication(run):
    assert run.invoke() == 0
    run.watch = lambda n: run.fixture.write_text(json.dumps([{**ROWS[0], "registered_at": 55}]))
    assert run.invoke("--verify-identities") == 1
    get(run.output, "/api/scores", 503)
    assert get(run.output, "/api/crawl-report")["status"] == "failed"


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
    run.fail = {2}
    assert run.invoke() == 3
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
