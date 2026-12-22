import json
from http import HTTPStatus
from pathlib import Path

from tao_git_crawl.api import (
    SlidingWindowRateLimiter,
    get_subnet_dataset,
    get_subnet_detail,
    handle_api_request,
    list_subnets,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def test_list_subnets_includes_summary_and_target_counts(tmp_path):
    subnet_dir = tmp_path / "subnets" / "94"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (subnet_dir / "subnet-targets.json").write_text(
        json.dumps(
            {
                "targets": [
                    {
                        "kind": "owner",
                        "subnet_name": "Example subnet",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (subnet_dir / "unresolved.json").write_text("[]\n", encoding="utf-8")
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "calendar_span": {"days": 10, "weeks": 2, "months": 1},
                "repositories": {"discovered": 4, "selected": 3, "crawled": 3, "excluded": 1, "failed": 0},
                "totals": {
                    "commits": 20,
                    "file_changes": 999,
                    "lines_added": 9999,
                    "lines_deleted": 888,
                    "active_days": 5,
                    "repo_days": 6,
                    "contributor_days": 7,
                    "distinct_contributor_keys": 2,
                },
                "source_like_totals": {
                    "commits": 20,
                    "file_changes": 40,
                    "lines_added": 400,
                    "lines_deleted": 20,
                    "active_days": 5,
                    "repo_days": 6,
                    "contributor_days": 7,
                    "distinct_contributors": 2,
                },
                "generated_like_totals": {"file_changes": 9, "lines_added": 90, "lines_deleted": 8},
                "caveats": ["raw crawler caveat"],
            }
        ),
        encoding="utf-8",
    )
    (subnet_dir / "score.json").write_text(json.dumps({"score": 88.5, "percentile": 95.0}), encoding="utf-8")

    payload = list_subnets(tmp_path)

    assert len(payload) == 1
    subnet = payload[0]
    assert subnet["netuid"] == 94
    assert subnet["subnet_name"] == "Example subnet"
    assert subnet["has_crawl"] is True
    assert subnet["has_summary"] is True
    assert subnet["score"] is None  # A loose score.json cannot establish a population.
    assert subnet["target_count"] == 1
    assert subnet["repository_target_count"] == 0
    assert subnet["owner_target_count"] == 1
    assert subnet["unresolved_count"] == 0
    assert subnet["activity"]["schema_version"] == "tao-git-crawl-activity-v2"
    assert subnet["activity"]["totals"]["commits"] == 20
    assert subnet["activity"]["totals"]["file_changes"] == 40
    assert subnet["activity"]["averages"]["per_calendar_day"] == {
        "commits": 2.0,
        "file_changes": 4.0,
        "lines_added": 40.0,
        "lines_deleted": 2.0,
    }
    assert subnet["activity"]["averages"]["per_active_day"] == {
        "commits": 4.0,
        "file_changes": 8.0,
        "lines_added": 80.0,
        "lines_deleted": 4.0,
    }
    assert subnet["activity"]["skipped"] == {
        "file_changes": 9,
        "lines_added": 90,
        "lines_deleted": 8,
    }
    assert "activity_scope" not in subnet["activity"]
    assert "calculation_source" not in subnet["activity"]
    assert "churn_filter" not in subnet["activity"]
    assert subnet["summary"]["schema_version"] == "tao-git-crawl-subnet-summary-v2"
    assert subnet["summary"]["activity"] == subnet["activity"]
    assert subnet["summary"]["totals"]["file_changes"] == 40
    assert subnet["summary"]["skipped"] == subnet["activity"]["skipped"]
    assert "source_like_totals" not in subnet["summary"]
    assert "generated_like_totals" not in subnet["summary"]
    assert "path_classes" not in subnet["summary"]
    assert "caveats" not in subnet["summary"]
    assert subnet["summary"]["score"] is None


def test_get_subnet_detail_lists_files_and_endpoints(tmp_path):
    subnet_dir = tmp_path / "subnets" / "94"
    subnet_dir.mkdir(parents=True)
    (subnet_dir / "subnet-targets.json").write_text(json.dumps({"targets": []}), encoding="utf-8")
    (subnet_dir / "unresolved.json").write_text("[]\n", encoding="utf-8")

    detail = get_subnet_detail(tmp_path, 94)

    assert detail["files"] == ["subnet-targets.json", "unresolved.json"]
    assert detail["endpoints"]["summary"] == "/api/subnets/94/summary"
    assert detail["endpoints"]["activity"] == "/api/subnets/94/activity"
    assert detail["endpoints"]["score"] == "/api/subnets/94/score"
    assert detail["endpoints"]["contributor_days"] == "/api/subnets/94/contributor-days?limit=100&offset=0"
    assert "contributors" not in detail["endpoints"]
    assert detail["diagnostic_endpoints"]["failures"] == "/api/subnets/94/failures?limit=100&offset=0"


def test_api_exposes_current_identity_epoch_and_archived_history_audit(tmp_path):
    subnet_dir = tmp_path / "subnets" / "80"
    subnet_dir.mkdir(parents=True)
    marker = {
        "schema_version": "tao-git-crawl-identity-epoch-v1",
        "netuid": 80,
        "epoch_id": "registration-7000000",
        "registered_at": 7000000,
    }
    history = {
        "schema_version": "tao-git-crawl-identity-history-v1",
        "events": [{"netuid": 80, "previous_epoch_id": "registration-6000000"}],
    }
    (subnet_dir / "identity-epoch.json").write_text(json.dumps(marker), encoding="utf-8")
    (tmp_path / "identity-history.json").write_text(json.dumps(history), encoding="utf-8")

    detail = get_subnet_detail(tmp_path, 80)
    epoch_response = handle_api_request(tmp_path, "/api/subnets/80/identity-epoch")
    history_response = handle_api_request(tmp_path, "/api/identity-history")

    assert detail["identity_epoch"] == marker
    assert detail["endpoints"]["identity_epoch"] == "/api/subnets/80/identity-epoch"
    assert epoch_response.status == HTTPStatus.OK
    assert epoch_response.payload == marker
    assert history_response.status == HTTPStatus.OK
    assert history_response.payload == history


def test_identity_history_endpoint_is_empty_before_first_recycle(tmp_path):
    response = handle_api_request(tmp_path, "/api/identity-history")

    assert response.status == HTTPStatus.OK
    assert response.payload == {
        "schema_version": "tao-git-crawl-identity-history-v1",
        "events": [],
    }


def test_identity_reconciliation_sentinel_hides_all_previous_scores_and_crawl_rows(tmp_path):
    subnet_dir = tmp_path / "subnets" / "80"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (subnet_dir / "score.json").write_text('{"score":100}\n', encoding="utf-8")
    (crawl_dir / "commits.jsonl").write_text('{"sha":"old"}\n', encoding="utf-8")
    (tmp_path / "subnet-scores.json").write_text('{"scores":[{"netuid":80,"score":100}]}\n', encoding="utf-8")
    (tmp_path / "identity-reconciliation.json").write_text(
        '{"status":"in_progress"}\n',
        encoding="utf-8",
    )

    scores_response = handle_api_request(tmp_path, "/api/scores")
    commits_response = handle_api_request(tmp_path, "/api/subnets/80/commits")
    health_response = handle_api_request(tmp_path, "/health")
    detail = get_subnet_detail(tmp_path, 80)

    assert scores_response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert commits_response.status == HTTPStatus.NOT_FOUND
    assert health_response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert health_response.payload["ok"] is False
    assert health_response.payload["identity_reconciliation"] == {"status": "in_progress"}
    assert detail["has_crawl"] is False
    assert detail["score"] is None


def test_get_subnet_detail_omits_crawl_directory_contents_for_performance(tmp_path):
    subnet_dir = tmp_path / "subnets" / "94"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text("{}", encoding="utf-8")
    (crawl_dir / "commits.jsonl").write_text(
        "\n".join(json.dumps({"sha": i}) for i in range(500)) + "\n",
        encoding="utf-8",
    )
    (subnet_dir / "subnet-targets.json").write_text(json.dumps({"targets": []}), encoding="utf-8")

    detail = get_subnet_detail(tmp_path, 94)

    assert "crawl/" in detail["files"]
    assert "crawl/summary.json" not in detail["files"]
    assert "crawl/commits.jsonl" not in detail["files"]


def test_get_subnet_dataset_paginates_jsonl(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "commits.jsonl").write_text(
        "\n".join(json.dumps({"sha": idx}) for idx in range(4)) + "\n",
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "commits", {"limit": ["2"], "offset": ["1"]})

    assert payload == {
        "data": [{"sha": 1}, {"sha": 2}],
        "pagination": {
            "offset": 1,
            "limit": 2,
            "returned": 2,
            "next_offset": 3,
        },
    }


def test_get_subnet_dataset_omits_next_offset_at_end(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "commits.jsonl").write_text(
        "\n".join(json.dumps({"sha": idx}) for idx in range(3)) + "\n",
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "commits", {"limit": ["2"], "offset": ["1"]})

    assert payload["pagination"]["next_offset"] is None


def test_file_changes_dataset_only_returns_code_change_rows(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/app.py",
                "path_class": "source",
                "additions": 3,
                "deletions": 1,
                "is_binary": False,
                "is_generated_like": False,
                "is_lockfile": False,
            },
            {"repo": "owner/code", "sha": "lock-b", "path": "package-lock.json", "path_class": "lockfile"},
            {"repo": "owner/code", "sha": "lock-d", "path": "yarn.lock", "is_lockfile": True},
            {"repo": "owner/code", "sha": "gen-c", "path": "generated/client.py", "is_generated_like": True},
        ],
    )

    _write_jsonl(crawl_dir / "commits.jsonl", [
        {"repo": "owner/code", "sha": "code-a", "authored_at": "2025-01-01T00:00:00Z"}
    ])
    payload = get_subnet_dataset(tmp_path, 94, "file-changes")

    assert payload["data"] == [
        {
            "repo": "owner/code",
            "sha": "code-a",
            "path": "src/app.py",
            "path_class": "source",
            "file_changes": 1,
            "lines_added": 3,
            "lines_deleted": 1,
        }
    ]


def test_commits_dataset_only_returns_commits_with_code_changes_when_file_changes_exist(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/code.py",
                "path_class": "source",
                "additions": 4,
                "deletions": 2,
            },
            {"repo": "owner/code", "sha": "lock-b", "path_class": "lockfile", "additions": 99, "deletions": 9},
            {"repo": "owner/code", "sha": "lock-c", "is_lockfile": True, "additions": 90, "deletions": 8},
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "message": "real code",
                "authored_at": "2025-01-01T00:00:00Z",
                "files_changed": 3,
                "lines_added": 100,
                "lines_deleted": 50,
            },
            {"repo": "owner/code", "sha": "lock-b", "message": "lockfile only"},
            {"repo": "owner/code", "sha": "doc-c", "message": "no file-change row"},
        ],
    )

    payload = get_subnet_dataset(tmp_path, 94, "commits")

    assert payload["data"] == [
        {
            "repo": "owner/code",
            "sha": "code-a",
            "message": "real code",
            "authored_at": "2025-01-01T00:00:00Z",
            "file_changes": 1,
            "lines_added": 4,
            "lines_deleted": 2,
        }
    ]


def test_day_datasets_are_recomputed_from_code_changes_when_rows_exist(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/a.py",
                "path_class": "source",
                "additions": 4,
                "deletions": 1,
            },
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/b.py",
                "path_class": "source",
                "additions": 6,
                "deletions": 2,
            },
            {"repo": "owner/code", "sha": "lock-b", "path_class": "lockfile", "additions": 500, "deletions": 100},
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "run_id": "run-1",
                "org": "bittensor-subnet-94",
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_name": "Alice",
                "author_email": "alice@example.com",
                "author_login": "alice",
            },
            {
                "run_id": "run-1",
                "org": "bittensor-subnet-94",
                "repo": "owner/code",
                "sha": "lock-b",
                "authored_at": "2025-01-01T12:00:00Z",
                "author_name": "Bot",
                "author_email": "bot@example.com",
                "author_login": "bot",
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "repo_days.jsonl",
        [{"repo": "owner/code", "date": "2025-01-01", "commits": 99, "files_changed": 99}],
    )

    repo_days = get_subnet_dataset(tmp_path, 94, "repo-days")
    contributor_days = get_subnet_dataset(tmp_path, 94, "contributor-days")
    org_days = get_subnet_dataset(tmp_path, 94, "org-days")

    assert repo_days["data"] == [
        {
            "run_id": "run-1",
            "org": "bittensor-subnet-94",
            "date": "2025-01-01",
            "commits": 1,
            "unique_contributors": 1,
            "lines_added": 10,
            "lines_deleted": 3,
            "file_changes": 2,
            "repo": "owner/code",
        }
    ]
    assert contributor_days["data"] == [
        {
            "run_id": "run-1",
            "org": "bittensor-subnet-94",
            "date": "2025-01-01",
            "commits": 1,
            "lines_added": 10,
            "lines_deleted": 3,
            "file_changes": 2,
            "repo": "owner/code",
            "author_name": "Alice",
            "author_email": "alice@example.com",
            "author_login": "alice",
        }
    ]
    assert org_days["data"][0]["commits"] == 1
    assert org_days["data"][0]["file_changes"] == 2


def test_file_change_detail_endpoints_match_activity_churn_precedence(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "calendar_span": {"days": 1, "weeks": 1, "months": 1},
                "repositories": {"crawled": 1},
                "source_like_totals": {},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/app.py",
                "path_class": "source",
                "additions": 0,
                "lines_added": 999,
                "deletions": 0,
                "lines_deleted": 888,
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "run_id": "run-1",
                "org": "bittensor-subnet-94",
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "alice",
            }
        ],
    )

    activity = get_subnet_dataset(tmp_path, 94, "activity")
    file_changes = get_subnet_dataset(tmp_path, 94, "file-changes")
    commits = get_subnet_dataset(tmp_path, 94, "commits")
    repo_days = get_subnet_dataset(tmp_path, 94, "repo-days")
    summary = get_subnet_dataset(tmp_path, 94, "summary")

    expected_churn = {"lines_added": 0, "lines_deleted": 0}
    assert {key: activity["totals"][key] for key in expected_churn} == expected_churn
    assert {key: file_changes["data"][0][key] for key in expected_churn} == expected_churn
    assert {key: commits["data"][0][key] for key in expected_churn} == expected_churn
    assert {key: repo_days["data"][0][key] for key in expected_churn} == expected_churn
    assert {key: summary["top_paths"][0][key] for key in expected_churn} == expected_churn
    assert {key: summary["top_repositories"][0][key] for key in expected_churn} == expected_churn


def test_handle_api_request_returns_json_errors(tmp_path):
    response = handle_api_request(tmp_path, "/api/subnets/nope")

    assert response.status == HTTPStatus.BAD_REQUEST
    assert response.payload == {"error": "netuid must be an integer"}


def test_health_does_not_parse_subnet_outputs(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text("{not-json", encoding="utf-8")

    response = handle_api_request(tmp_path, "/health")

    assert response.status == HTTPStatus.OK
    assert response.payload == {
        "ok": True,
        "output_dir": str(tmp_path),
        "subnets": 1,
    }


def test_json_read_errors_return_json_errors(tmp_path):
    (tmp_path / "crawl-report.json").mkdir()

    response = handle_api_request(tmp_path, "/api/crawl-report")

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.payload["error"].startswith("could not read crawl-report.json:")


def test_handle_api_request_withholds_unverified_aggregate(tmp_path):
    (tmp_path / "subnet-scores.json").write_text(json.dumps({"scores": [{"netuid": 1}]}), encoding="utf-8")

    response = handle_api_request(tmp_path, "/api/scores")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert "scores" not in response.payload


def test_routes_payload_uses_canonical_endpoint_names(tmp_path):
    response = handle_api_request(tmp_path, "/api")

    assert response.status == HTTPStatus.OK
    assert "/api/subnets/{netuid}/contributor-days?limit=100&offset=0" in response.payload["routes"]
    assert "/api/subnets/{netuid}/contributors?limit=100&offset=0" not in response.payload["routes"]
    assert "/api/subnets/{netuid}/failures?limit=100&offset=0" in response.payload["diagnostic_routes"]


def test_legacy_contributors_endpoint_aliases_contributor_days(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    _write_jsonl(
        crawl_dir / "contributor_days.jsonl",
        [{"repo": "owner/code", "date": "2025-01-01", "files_changed": 2, "lines_added": 10}],
    )

    payload = get_subnet_dataset(tmp_path, 94, "contributors")

    assert payload["data"] == [{"repo": "owner/code", "date": "2025-01-01", "lines_added": 10, "file_changes": 2}]


def test_summary_endpoint_ignores_unbound_score(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "org": "bittensor-subnet-94",
                "run_id": "run-1",
                "ref_scope": "default-branch",
                "calendar_span": {"days": 2, "weeks": 1, "months": 1},
                "repositories": {"crawled": 1},
                "totals": {
                    "commits": 6,
                    "file_changes": 10,
                    "lines_added": 20,
                    "lines_deleted": 4,
                    "active_days": 2,
                    "distinct_contributor_keys": 1,
                },
                "source_like_totals": {
                    "commits": 6,
                    "file_changes": 8,
                    "lines_added": 16,
                    "lines_deleted": 2,
                    "active_days": 2,
                    "distinct_contributors": 1,
                },
                "top_repositories_by_commits": [
                    {
                        "repo": "owner/code",
                        "commits": 6,
                        "files_changed": 8,
                        "lines_added": 16,
                        "lines_deleted": 2,
                    }
                ],
                "top_paths_by_lines_added": [
                    {
                        "repo": "owner/code",
                        "path": "src/app.py",
                        "path_class": "source",
                        "files_changed": 8,
                        "lines_added": 16,
                        "lines_deleted": 2,
                    }
                ],
                "caveats": ["raw crawler caveat"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "subnets" / "94" / "score.json").write_text(json.dumps({"score": 42.0}), encoding="utf-8")

    payload = get_subnet_dataset(tmp_path, 94, "summary")

    assert payload["status"] == "success"
    assert payload["schema_version"] == "tao-git-crawl-subnet-summary-v2"
    assert payload["crawl"] == {
        "target": "bittensor-subnet-94",
        "run_id": "run-1",
        "ref_scope": "default-branch",
    }
    assert payload["score"] is None
    assert payload["totals"]["file_changes"] == 8
    assert "source_like_totals" not in payload
    assert "top_repositories_by_commits" not in payload
    assert "top_paths_by_lines_added" not in payload
    assert "caveats" not in payload
    assert payload["top_repositories"] == []
    assert payload["top_paths"] == []
    assert payload["activity"]["totals"]["file_changes"] == 8
    assert payload["activity"]["averages"]["per_calendar_day"]["file_changes"] == 4.0
    assert payload["activity"]["averages"]["per_active_day"]["commits"] == 3.0


def test_activity_endpoint_returns_consistent_code_changes_activity_payload(tmp_path):
    crawl_dir = tmp_path / "subnets" / "64" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "history_until": None,
                "calendar_span": {"days": 5, "weeks": 1, "months": 1},
                "repositories": {"discovered": 2, "selected": 1, "crawled": 1, "excluded": 1, "failed": 0},
                "totals": {
                    "commits": 10,
                    "file_changes": 1000,
                    "lines_added": 10000,
                    "lines_deleted": 5000,
                    "active_days": 2,
                    "repo_days": 2,
                    "contributor_days": 3,
                    "distinct_contributor_keys": 2,
                },
                "source_like_totals": {"file_changes": 20, "lines_added": 200, "lines_deleted": 50},
                "generated_like_totals": {"file_changes": 980, "lines_added": 9800, "lines_deleted": 4950},
                "path_classes": {"source": {"files_changed": 20, "lines_added": 200, "lines_deleted": 50}},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/a.py",
                "additions": 10,
                "deletions": 1,
                "path_class": "source",
                "is_generated_like": False,
            },
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/b.py",
                "additions": 5,
                "deletions": 2,
                "path_class": "source",
                "is_generated_like": False,
            },
            {
                "repo": "owner/code",
                "sha": "code-b",
                "path": "src/c.py",
                "additions": 20,
                "deletions": 3,
                "path_class": "source",
                "is_generated_like": False,
            },
            {
                "repo": "owner/code",
                "sha": "code-b",
                "path": "src/d.py",
                "additions": 0,
                "lines_added": 999,
                "deletions": 0,
                "lines_deleted": 999,
                "path_class": "source",
                "is_generated_like": False,
            },
            {
                "repo": "owner/code",
                "sha": "noise-c",
                "additions": 1000,
                "deletions": 500,
                "path_class": "lockfile",
                "is_generated_like": True,
            },
            {
                "repo": "owner/code",
                "sha": "schema-d",
                "additions": 800,
                "deletions": 400,
                "path_class": "spec/schema-like",
                "is_generated_like": False,
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "alice",
            },
            {
                "repo": "owner/code",
                "sha": "code-b",
                "authored_at": "2025-01-02T10:00:00Z",
                "author_email": "bob@example.com",
            },
            {
                "repo": "owner/code",
                "sha": "noise-c",
                "authored_at": "2025-01-03T10:00:00Z",
                "author_login": "build-bot",
            },
            {
                "repo": "owner/code",
                "sha": "schema-d",
                "authored_at": "2025-01-04T10:00:00Z",
                "author_login": "schema-bot",
            },
        ],
    )

    payload = get_subnet_dataset(tmp_path, 64, "activity")

    assert payload["schema_version"] == "tao-git-crawl-activity-v2"
    assert payload["history"]["since"] == "2025-01-01"
    assert payload["repositories"]["crawled"] == 1
    assert payload["totals"] == {
        "commits": 2,
        "file_changes": 4,
        "lines_added": 35,
        "lines_deleted": 6,
        "active_days": 2,
        "repo_days": 2,
        "contributor_days": 2,
        "distinct_contributors": 2,
    }
    assert payload["averages"]["per_active_day"] == {
        "commits": 1.0,
        "file_changes": 2.0,
        "lines_added": 17.5,
        "lines_deleted": 3.0,
    }
    assert payload["averages"]["per_calendar_day"] == {
        "commits": 0.4,
        "file_changes": 0.8,
        "lines_added": 7.0,
        "lines_deleted": 1.2,
    }
    assert payload["skipped"] == {
        "file_changes": 2,
        "lines_added": 1800,
        "lines_deleted": 900,
        "by_reason": {
            "lockfile": {"file_changes": 1, "lines_added": 1000, "lines_deleted": 500},
            "spec/schema-like": {"file_changes": 1, "lines_added": 800, "lines_deleted": 400},
        },
    }
    assert "activity_scope" not in payload
    assert "calculation_source" not in payload
    assert "churn_filter" not in payload
    assert "caveats" not in payload


def test_activity_counts_contributor_days_per_repo_day_when_recomputed_from_jsonl(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "calendar_span": {"days": 1, "weeks": 1, "months": 1},
                "repositories": {"crawled": 2},
                "source_like_totals": {},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/a",
                "sha": "sha-a",
                "path": "src/a.py",
                "path_class": "source",
                "additions": 1,
                "deletions": 0,
            },
            {
                "repo": "owner/b",
                "sha": "sha-b",
                "path": "src/b.py",
                "path_class": "source",
                "additions": 2,
                "deletions": 0,
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/a",
                "sha": "sha-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "dev",
            },
            {
                "repo": "owner/b",
                "sha": "sha-b",
                "authored_at": "2025-01-01T23:30:00",
                "author_login": "dev",
            },
        ],
    )

    activity = get_subnet_dataset(tmp_path, 94, "activity")
    contributor_days = get_subnet_dataset(tmp_path, 94, "contributor-days")

    assert activity["totals"] == {
        "commits": 2,
        "file_changes": 2,
        "lines_added": 3,
        "lines_deleted": 0,
        "active_days": 1,
        "repo_days": 2,
        "contributor_days": 2,
        "distinct_contributors": 1,
    }
    assert {row["repo"] for row in contributor_days["data"]} == {"owner/a", "owner/b"}


def test_activity_endpoint_prefers_git_crawl_activity_json_when_available(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "calendar_span": {"days": 10, "weeks": 2, "months": 1},
                "repositories": {"crawled": 1},
                "totals": {"commits": 99, "file_changes": 99, "lines_added": 99, "active_days": 99},
                "source_like_totals": {"commits": 9, "file_changes": 9, "lines_added": 9, "active_days": 9},
            }
        ),
        encoding="utf-8",
    )
    (crawl_dir / "activity.json").write_text(
        json.dumps(
            {
                "schema_version": "git-crawl-activity-v1",
                "totals": {
                    "commits": 7,
                    "file_changes": 8,
                    "lines_added": 90,
                    "lines_deleted": 10,
                    "active_days": 4,
                    "repo_days": 5,
                    "contributor_days": 6,
                    "distinct_contributors": 3,
                },
                "skipped": {
                    "file_changes": 0,
                    "lines_added": 0,
                    "lines_deleted": 0,
                    "by_reason": {},
                },
            }
        ),
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["schema_version"] == "tao-git-crawl-activity-v2"
    assert payload["totals"] == {
        "commits": 7,
        "file_changes": 8,
        "lines_added": 90,
        "lines_deleted": 10,
        "active_days": 4,
        "repo_days": 5,
        "contributor_days": 6,
        "distinct_contributors": 3,
    }
    assert payload["averages"]["per_active_day"] == {
        "commits": 1.75,
        "file_changes": 2.0,
        "lines_added": 22.5,
        "lines_deleted": 2.5,
    }
    assert payload["skipped"] == {"file_changes": 0, "lines_added": 0, "lines_deleted": 0}


def test_activity_endpoint_prefers_jsonl_rows_over_activity_json_when_available(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "calendar_span": {"days": 10, "weeks": 2, "months": 1},
                "repositories": {"crawled": 1},
                "source_like_totals": {"commits": 99, "file_changes": 99, "lines_added": 99, "active_days": 99},
            }
        ),
        encoding="utf-8",
    )
    (crawl_dir / "activity.json").write_text(
        json.dumps(
            {
                "schema_version": "git-crawl-activity-v1",
                "totals": {
                    "commits": 50,
                    "file_changes": 50,
                    "lines_added": 50000,
                    "lines_deleted": 0,
                    "active_days": 10,
                    "repo_days": 10,
                    "contributor_days": 10,
                    "distinct_contributors": 10,
                },
                "skipped": {"file_changes": 0, "lines_added": 0, "lines_deleted": 0},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {"repo": "owner/code", "sha": "code-a", "path": "src/app.py", "additions": 3, "deletions": 1},
            {
                "repo": "owner/code",
                "sha": "data-b",
                "path": "datasets/swebench_verified.json",
                "additions": 7502,
                "deletions": 0,
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "dev",
            },
            {
                "repo": "owner/code",
                "sha": "data-b",
                "authored_at": "2025-01-02T10:00:00Z",
                "author_login": "data-bot",
            },
        ],
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["totals"] == {
        "commits": 1,
        "file_changes": 1,
        "lines_added": 3,
        "lines_deleted": 1,
        "active_days": 1,
        "repo_days": 1,
        "contributor_days": 1,
        "distinct_contributors": 1,
    }
    assert payload["skipped"] == {
        "file_changes": 1,
        "lines_added": 7502,
        "lines_deleted": 0,
        "by_reason": {"artifact/data": {"file_changes": 1, "lines_added": 7502, "lines_deleted": 0}},
    }


def test_activity_endpoint_ignores_invalid_activity_json_when_jsonl_rows_exist(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "calendar_span": {"days": 1, "weeks": 1, "months": 1},
                "repositories": {"crawled": 1},
                "source_like_totals": {"commits": 99, "file_changes": 99, "lines_added": 99, "active_days": 99},
            }
        ),
        encoding="utf-8",
    )
    (crawl_dir / "activity.json").write_text(json.dumps({"schema_version": "old"}), encoding="utf-8")
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [{"repo": "owner/code", "sha": "code-a", "path": "src/app.py", "additions": 3, "deletions": 1}],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "dev",
            }
        ],
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["totals"]["commits"] == 1
    assert payload["totals"]["file_changes"] == 1
    assert payload["totals"]["lines_added"] == 3


def test_activity_rejects_orphaned_malformed_and_out_of_window_change_rows(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2026-01-01",
                "history_until": "2026-01-31",
                "calendar_span": {"days": 30, "weeks": 5, "months": 1},
                "repositories": {"crawled": 1},
                "source_like_totals": {},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {"repo": "owner/code", "sha": "valid", "path": "src/valid.py", "additions": 3},
            {"repo": "owner/code", "sha": "valid", "path": "src/valid.py", "additions": 300},
            {"repo": "owner/code", "sha": "valid", "path": "", "additions": 300},
            {"repo": "owner/code", "sha": "valid", "path": "src/negative.py", "additions": -30},
            {"repo": "owner/code", "sha": "before", "path": "src/before.py", "additions": 30},
            {"repo": "owner/code", "sha": "after", "path": "src/after.py", "additions": 30},
            {"repo": "owner/code", "sha": "bad-date", "path": "src/bad.py", "additions": 30},
            {"repo": "owner/code", "sha": "orphan", "path": "src/orphan.py", "additions": 30},
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {"repo": "owner/code", "sha": "valid", "authored_at": "2026-01-15T00:00:00Z"},
            {"repo": "owner/code", "sha": "before", "authored_at": "2025-12-31T23:59:59Z"},
            {"repo": "owner/code", "sha": "after", "authored_at": "2026-02-01T00:00:00Z"},
            {"repo": "owner/code", "sha": "bad-date", "authored_at": "not-a-date"},
        ],
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["totals"]["commits"] == 1
    assert payload["totals"]["file_changes"] == 1
    assert payload["totals"]["lines_added"] == 3
    assert payload["totals"]["active_days"] == 1


def test_api_ignores_stale_crawl_outputs_for_current_inaccessible_report_entry(tmp_path):
    subnet_dir = tmp_path / "subnets" / "2"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "history_since": "2025-01-01",
                "calendar_span": {"days": 365, "weeks": 53, "months": 12},
                "repositories": {"crawled": 1},
                "source_like_totals": {
                    "commits": 100,
                    "file_changes": 100,
                    "lines_added": 1000,
                    "active_days": 100,
                },
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "old/team",
                "sha": "stale",
                "authored_at": "2025-01-01T00:00:00Z",
                "author_login": "old-dev",
            }
        ],
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [{"repo": "old/team", "sha": "stale", "path": "src/app.py", "additions": 1000}],
    )
    (subnet_dir / "score.json").write_text(
        json.dumps({"status": "crawl_failed", "score": 0.0, "reason": "GitHub target inaccessible: 404"}),
        encoding="utf-8",
    )
    (tmp_path / "crawl-report.json").write_text(
        json.dumps(
            {
                "succeeded": [],
                "failed": [],
                "skipped_unresolved_netuids": [],
                "skipped_inaccessible": [{"netuid": 2, "reason": "GitHub API request failed with HTTP 404"}],
            }
        ),
        encoding="utf-8",
    )

    subnets = list_subnets(tmp_path)
    detail = get_subnet_detail(tmp_path, 2)
    activity_response = handle_api_request(tmp_path, "/api/subnets/2/activity")
    commits_response = handle_api_request(tmp_path, "/api/subnets/2/commits")

    assert subnets[0]["has_crawl"] is False
    assert subnets[0]["has_summary"] is False
    assert subnets[0]["activity"] is None
    assert subnets[0]["summary"] is None
    assert subnets[0]["score"] is None
    assert subnets[0]["current_crawl"]["status"] == "crawl_failed"
    assert subnets[0]["current_crawl"]["current"] is False
    assert "GitHub target inaccessible" in subnets[0]["current_crawl"]["reason"]
    assert detail["activity"] is None
    assert activity_response.status == HTTPStatus.NOT_FOUND
    assert activity_response.payload == {
        "error": (
            "current crawl did not produce subnet 2: "
            "GitHub target inaccessible: GitHub API request failed with HTTP 404"
        )
    }
    assert commits_response.status == HTTPStatus.NOT_FOUND
    assert commits_response.payload["error"].startswith("current crawl did not produce subnet 2:")


def test_api_ignores_stale_crawl_outputs_for_attribution_rejection(tmp_path):
    subnet_dir = tmp_path / "subnets" / "80"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "repositories": {"crawled": 1},
                "source_like_totals": {"commits": 4388, "file_changes": 16744},
            }
        ),
        encoding="utf-8",
    )
    (subnet_dir / "score.json").write_text(
        json.dumps(
            {
                "status": "attribution_rejected",
                "score": 0.0,
                "reason": "shared upstream GitHub target cannot be attributed",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "crawl-report.json").write_text(
        json.dumps(
            {
                "succeeded": [],
                "failed": [],
                "skipped_unresolved_netuids": [],
                "skipped_inaccessible": [],
                "skipped_attribution": [
                    {"netuid": 80, "reason": "shared upstream GitHub target cannot be attributed"}
                ],
            }
        ),
        encoding="utf-8",
    )

    [subnet] = list_subnets(tmp_path)
    activity_response = handle_api_request(tmp_path, "/api/subnets/80/activity")

    assert subnet["has_crawl"] is False
    assert subnet["activity"] is None
    assert subnet["score"] is None
    assert subnet["current_crawl"] == {
        "status": "attribution_rejected",
        "current": False,
        "reason": "shared upstream GitHub target cannot be attributed",
    }
    assert activity_response.status == HTTPStatus.NOT_FOUND
    assert "shared upstream GitHub target" in activity_response.payload["error"]


def test_activity_endpoint_rejects_non_object_summary_json(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text("[]", encoding="utf-8")

    response = handle_api_request(tmp_path, "/api/subnets/94/activity")

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.payload == {"error": "invalid crawl summary: expected JSON object"}


def test_summary_activity_matches_detail_and_list_endpoints_when_jsonl_rows_exist(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "calendar_span": {"days": 1, "weeks": 1, "months": 1},
                "repositories": {"crawled": 1},
                "totals": {"commits": 99, "file_changes": 99, "lines_added": 99, "active_days": 99},
                "source_like_totals": {"commits": 9, "file_changes": 9, "lines_added": 9, "active_days": 9},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "path": "src/code.py",
                "additions": 3,
                "deletions": 1,
                "path_class": "source",
                "is_generated_like": False,
            },
            {
                "repo": "owner/code",
                "sha": "lock-b",
                "additions": 300,
                "deletions": 100,
                "path_class": "lockfile",
                "is_generated_like": True,
            },
        ],
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {
                "repo": "owner/code",
                "sha": "code-a",
                "authored_at": "2025-01-01T10:00:00Z",
                "author_login": "dev",
            },
            {
                "repo": "owner/code",
                "sha": "lock-b",
                "authored_at": "2025-01-02T10:00:00Z",
                "author_login": "bot",
            },
        ],
    )
    (tmp_path / "subnets" / "94" / "score.json").write_text(json.dumps({"score": 42.0}), encoding="utf-8")

    summary_payload = get_subnet_dataset(tmp_path, 94, "summary")
    activity_payload = get_subnet_dataset(tmp_path, 94, "activity")
    list_summary = list_subnets(tmp_path)[0]["summary"]

    assert summary_payload["activity"] == activity_payload
    assert activity_payload["totals"]["commits"] == 1
    assert activity_payload["totals"]["file_changes"] == 1
    assert summary_payload["totals"] == activity_payload["totals"]
    assert summary_payload["top_repositories"] == [
        {"repo": "owner/code", "commits": 1, "file_changes": 1, "lines_added": 3, "lines_deleted": 1}
    ]
    assert summary_payload["top_paths"] == [
        {
            "repo": "owner/code",
            "path": "src/code.py",
            "path_class": "source",
            "file_changes": 1,
            "lines_added": 3,
            "lines_deleted": 1,
        }
    ]
    assert summary_payload["credited_repositories"] == list_summary["credited_repositories"] == ["owner/code"]
    assert list_summary["top_repositories"] == summary_payload["top_repositories"]
    assert list_summary["top_paths"] == summary_payload["top_paths"]
    assert "source_like_totals" not in summary_payload


def test_activity_does_not_fall_back_to_raw_churn_totals(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "calendar_span": {"days": 7, "weeks": 1, "months": 1},
                "repositories": {"crawled": 1},
                "totals": {
                    "commits": 30,
                    "file_changes": 500,
                    "lines_added": 10000,
                    "lines_deleted": 2000,
                    "active_days": 7,
                    "repo_days": 7,
                    "contributor_days": 10,
                    "distinct_contributor_keys": 4,
                },
            }
        ),
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["totals"] == {
        "commits": 0,
        "file_changes": 0,
        "lines_added": 0,
        "lines_deleted": 0,
        "active_days": 0,
        "repo_days": 0,
        "contributor_days": 0,
        "distinct_contributors": 0,
    }
    assert payload["skipped"]["file_changes"] == 500
    assert payload["skipped"]["lines_added"] == 10000
    assert payload["skipped"]["lines_deleted"] == 2000


def test_activity_omits_empty_skipped_reason_buckets_from_summary(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "repositories": {"crawled": 1},
                "totals": {"commits": 1, "file_changes": 2, "lines_added": 10, "lines_deleted": 1},
                "source_like_totals": {"commits": 1, "file_changes": 1, "lines_added": 5, "lines_deleted": 1},
                "path_classes": {
                    "lockfile": {"files_changed": 0, "lines_added": 0, "lines_deleted": 0},
                    "generated": {"files_changed": 1, "lines_added": 5, "lines_deleted": 0},
                },
            }
        ),
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["skipped"]["by_reason"] == {
        "generated": {"file_changes": 1, "lines_added": 5, "lines_deleted": 0}
    }


def test_activity_keeps_empty_source_like_totals_as_empty_code_activity(tmp_path):
    crawl_dir = tmp_path / "subnets" / "94" / "crawl"
    crawl_dir.mkdir(parents=True)
    (crawl_dir / "summary.json").write_text(
        json.dumps(
            {
                "status": "success",
                "repositories": {"crawled": 1},
                "totals": {"commits": 3, "file_changes": 100, "lines_added": 500, "active_days": 2},
                "source_like_totals": {},
            }
        ),
        encoding="utf-8",
    )

    payload = get_subnet_dataset(tmp_path, 94, "activity")

    assert payload["totals"] == {
        "commits": 0,
        "file_changes": 0,
        "lines_added": 0,
        "lines_deleted": 0,
        "active_days": 0,
        "repo_days": 0,
        "contributor_days": 0,
        "distinct_contributors": 0,
    }
    assert payload["skipped"]["file_changes"] == 100
    assert payload["skipped"]["lines_added"] == 500


def test_sliding_window_rate_limiter_blocks_and_recovers():
    now = 100.0
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=10, now=lambda: now)

    first = limiter.check("127.0.0.1")
    second = limiter.check("127.0.0.1")
    blocked = limiter.check("127.0.0.1")

    assert first.allowed is True
    assert first.remaining == 1
    assert second.allowed is True
    assert second.remaining == 0
    assert blocked.allowed is False
    assert blocked.retry_after_seconds == 10

    now = 110.0
    recovered = limiter.check("127.0.0.1")

    assert recovered.allowed is True
    assert recovered.remaining == 1


def test_sliding_window_rate_limiter_can_be_disabled():
    limiter = SlidingWindowRateLimiter(max_requests=0, window_seconds=60)

    decision = limiter.check("127.0.0.1")

    assert decision.allowed is True
    assert decision.remaining == 0


def test_api_is_exposed_in_project_metadata_and_compose():
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")

    assert 'tao-git-crawl-api = "tao_git_crawl.api:main"' in pyproject
    assert "tao_git_crawl.api" in compose
    assert "TAO_API_PORT" in compose
    assert "tao-data:/data:ro" in compose


def test_readme_one_off_compose_command_overrides_entrypoint():
    readme = Path("README.md").read_text(encoding="utf-8")

    assert "docker compose run --rm --entrypoint python scheduler" in readme
    assert "docker compose run --rm scheduler \\\n  python -m tao_git_crawl.cli crawl" not in readme


def test_registry_credit_exclusions_hide_rows_from_datasets_and_activity(tmp_path):
    subnet_dir = tmp_path / "subnets" / "23"
    crawl_dir = subnet_dir / "crawl"
    crawl_dir.mkdir(parents=True)
    (subnet_dir / "subnet-targets.json").write_text(
        json.dumps(
            {
                "targets": [{"kind": "repository", "subnet_name": "Vendored"}],
                "credit_exclusions": [
                    {
                        "netuid": 23, "repo": "owner/code", "path": "vendor-copy/", "reason": "vendored upstream",
                        "except_paths": ["vendor-copy/adapter.py"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (crawl_dir / "summary.json").write_text(
        json.dumps({"status": "success", "history_since": "2025-01-01", "calendar_span": {"days": 10}}),
        encoding="utf-8",
    )
    _write_jsonl(
        crawl_dir / "commits.jsonl",
        [
            {"repo": "owner/code", "sha": "own", "authored_at": "2025-01-02T00:00:00+00:00", "author_login": "a"},
            {"repo": "owner/code", "sha": "imp", "authored_at": "2025-01-03T00:00:00+00:00", "author_login": "a"},
        ],
    )
    _write_jsonl(
        crawl_dir / "file_changes.jsonl",
        [
            {"repo": "owner/code", "sha": "own", "path": "src/app.py", "path_class": "source", "additions": 3},
            {"repo": "owner/code", "sha": "imp", "path": "vendor-copy/a.py", "path_class": "source", "additions": 900},
            {
                "repo": "owner/code", "sha": "imp", "path": "vendor-copy/adapter.py", "path_class": "source",
                "additions": 5,
            },
        ],
    )

    file_changes = get_subnet_dataset(tmp_path, 23, "file-changes")
    commits = get_subnet_dataset(tmp_path, 23, "commits")
    activity = get_subnet_dataset(tmp_path, 23, "activity")

    assert [row["path"] for row in file_changes["data"]] == ["src/app.py", "vendor-copy/adapter.py"]
    assert [row["sha"] for row in commits["data"]] == ["own", "imp"]
    assert activity["totals"]["file_changes"] == 2
    assert activity["totals"]["lines_added"] == 8
    assert activity["skipped"]["by_reason"]["registry exclusion"] == {
        "file_changes": 1,
        "lines_added": 900,
        "lines_deleted": 0,
    }


def test_list_subnets_reuses_overviews_until_subnet_output_changes(tmp_path, monkeypatch):
    from tao_git_crawl import api

    subnet_dir = tmp_path / "subnets" / "7"
    (subnet_dir / "crawl").mkdir(parents=True)
    (subnet_dir / "subnet-targets.json").write_text(
        json.dumps({"targets": [{"kind": "owner", "subnet_name": "Cached"}]}), encoding="utf-8"
    )
    (subnet_dir / "score.json").write_text(json.dumps({"score": 10.0}), encoding="utf-8")
    builds = []
    build = api._build_subnet_overview
    monkeypatch.setattr(
        api, "_build_subnet_overview", lambda path, **kwargs: builds.append(path) or build(path, **kwargs)
    )

    assert list_subnets(tmp_path)[0]["subnet_name"] == "Cached"
    get_subnet_detail(tmp_path, 7)["files"].append("caller-owned")
    assert "files" not in list_subnets(tmp_path)[0]
    assert len(builds) == 1

    replacement = subnet_dir / "subnet-targets.json.tmp"
    replacement.write_text(json.dumps({"targets": [{"subnet_name": "Updated"}]}), encoding="utf-8")
    replacement.replace(subnet_dir / "subnet-targets.json")

    assert list_subnets(tmp_path)[0]["subnet_name"] == "Updated"
    assert len(builds) == 2


def test_handler_logs_one_line_when_client_disconnects(tmp_path, capsys):
    from tao_git_crawl.api import _make_handler

    class ClosedSocket:
        def write(self, _body):
            raise BrokenPipeError(32, "Broken pipe")

    handler_class = _make_handler(
        tmp_path, cors_origin="*", rate_limiter=SlidingWindowRateLimiter(max_requests=0, window_seconds=0)
    )
    handler = handler_class.__new__(handler_class)
    handler.wfile = ClosedSocket()
    handler.client_address = ("127.0.0.1", 1)
    handler.requestline = "GET /api/subnets HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.path = "/api/subnets"
    handler._headers_buffer = []

    handler._send_json(HTTPStatus.OK, {"data": []})

    assert capsys.readouterr().err.strip().endswith(
        '"GET /api/subnets HTTP/1.1" client disconnected before the response was sent'
    )

def test_credited_repository_inventory_is_not_limited_to_top_ten(tmp_path):
    crawl = tmp_path / "subnets" / "64" / "crawl"
    crawl.mkdir(parents=True)
    (crawl / "summary.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    names = [f"owner/repo-{n:02}" for n in range(12)]
    _write_jsonl(crawl / "commits.jsonl", [
        {"repo": name, "sha": "abc", "authored_at": "2026-01-01T00:00:00Z"}
        for name in names + ["owner/generated-only"]
    ])
    _write_jsonl(crawl / "file_changes.jsonl", [
        {"repo": name, "sha": "abc", "path": "src/code.py", "path_class": "source", "additions": 1}
        for name in names
    ] + [{"repo": "owner/generated-only", "sha": "abc", "path": "bun.lock", "path_class": "lockfile",
           "is_generated_like": True, "additions": 100}])
    summary = get_subnet_dataset(tmp_path, 64, "summary")
    assert summary["credited_repositories"] == names
    assert [row["repo"] for row in summary["top_repositories"]] == names[:10]


def test_all_credited_exports_use_same_utc_join_and_paginate_after_deduplication(tmp_path):
    directory = tmp_path / "subnets/1/crawl"
    directory.mkdir(parents=True)
    (directory / "summary.json").write_text(json.dumps({
        "status": "success", "history_since": "2026-11-22", "history_until": "2026-12-21T19:00:00-05:00",
    }))
    base = {"repo": "team/one", "sha": "a"}
    end = {**base, "sha": "b"}
    _write_jsonl(directory / "commits.jsonl", [
        {**base, "authored_at": "invalid"},
        {**base, "authored_at": "2026-11-21T23:59:59Z"},
        {**base, "authored_at": "2026-11-21T22:00:00-02:00"},
        {**base, "authored_at": "2026-11-23T00:00:00Z"},
        {**end, "authored_at": "2026-12-22T00:00:00Z"},
        {**end, "sha": "future", "authored_at": "2026-12-22T00:00:01Z"},
    ])
    _write_jsonl(directory / "file_changes.jsonl", [
        {**base, "path": "a.py", "additions": 2},
        {**base, "path": "a.py", "additions": 300},
        {**base, "path": "bad.py", "additions": -1},
        {**end, "sha": "future", "path": "future.py", "additions": 500},
        {**base, "repo": "unrelated/other", "path": "orphan.py", "additions": 700},
        {**end, "path": "b.py", "additions": 3},
    ])
    for dataset in ("file-changes", "commits", "repo-days", "org-days", "contributor-days"):
        payload = get_subnet_dataset(tmp_path, 1, dataset)
        assert len(payload["data"]) == 2
        assert sum(r["lines_added"] for r in payload["data"]) == 5
        page = get_subnet_dataset(tmp_path, 1, dataset, {"offset": ["1"], "limit": ["1"]})
        assert page["data"] == payload["data"][1:]
        assert page["pagination"]["next_offset"] is None
    summary = get_subnet_dataset(tmp_path, 1, "summary")
    assert summary["totals"]["lines_added"] == 5
    assert summary["credited_repositories"] == ["team/one"]
    assert [p["lines_added"] for p in summary["top_paths"]] == [3, 2]
    assert {row["date"] for row in get_subnet_dataset(tmp_path, 1, "org-days")["data"]} == {
        "2026-11-22", "2026-12-22"
    }


def test_upstream_skips_are_merged_once_for_the_actual_export_filter(tmp_path):
    for level in ("source_like", "non_binary", "all"):
        root = tmp_path / level
        directory = root / "subnets/1/crawl"
        directory.mkdir(parents=True)
        (directory / "summary.json").write_text(json.dumps({"commit_changes_filtration_level": level}))
        (directory / "activity.json").write_text(json.dumps({
            "schema_version": "git-crawl-activity-v1",
            "filter": {"mode": "source_like"},
            "skipped": {"by_reason": {
                "binary": {"file_changes": 1}, "lockfile": {"file_changes": 1, "lines_added": 20},
            }},
        }))
        key = {"repo": "team/one", "sha": "a"}
        _write_jsonl(directory / "commits.jsonl", [{**key, "authored_at": "2026-01-01T00:00:00Z"}])
        changes = [{**key, "path": "app.py", "additions": 9}, {**key, "path": "a.log", "additions": 100}]
        if level != "source_like":
            changes.append({**key, "path": "yarn.lock", "additions": 20, "is_lockfile": True})
        if level == "all":
            changes.append({**key, "path": "a.bin", "is_binary": True})
        _write_jsonl(directory / "file_changes.jsonl", changes)
        activity = get_subnet_dataset(root, 1, "activity")
        assert activity["totals"]["lines_added"] == 9
        assert activity["skipped"]["file_changes"] == 3
        assert activity["skipped"]["lines_added"] == 120
        assert set(activity["skipped"]["by_reason"]) == {"artifact/data", "lockfile", "binary"}
