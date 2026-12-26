from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from uuid import uuid4

from git_crawl.github import (
    GITHUB_API_URL,
    GitHubAPIError,
    RepoInfo,
    _headers,
    _repo_from_api,
    _request_json,
    list_owner_repositories,
    list_repositories_from_urls,
    parse_github_repo_url,
    partition_repositories,
)
from git_crawl.metrics import CommitChangesFiltrationLevel
from git_crawl.pipeline import (
    DEFAULT_COMMIT_CHANGES_FILTRATION_LEVEL,
    REF_SCOPE_DEFAULT_BRANCH,
    crawl_repositories,
    finalize_crawl_state,
    write_crawl_outputs,
)
from git_crawl.redaction import redact_text
from git_crawl.retry import RetryPolicy

from . import scoring
from .atomic_io import write_json_atomic
from .attribution import (
    TURBOVISION_TRANSFER,
    canonical_owner_rejection,
    canonical_repository_rejection,
    target_attribution_rejection,
)
from .credit import Window
from .identity_epochs import epoch_scoped_target
from .models import GitHubTarget
from .publication import STAGE_DIRNAME, promote, recover_publication, verify_scores
from .resolver import ResolutionDocument, write_resolution_outputs
from .scoring import write_score_outputs


@dataclass(frozen=True)
class SubnetCrawlFailure:
    netuid: int
    target_label: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {"netuid": self.netuid, "target": self.target_label, "reason": self.reason}


@dataclass(frozen=True)
class SubnetCrawlSkip:
    netuid: int
    target_label: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {"netuid": self.netuid, "target": self.target_label, "reason": self.reason}


@dataclass(frozen=True)
class SubnetFallbackUse:
    netuid: int
    target_label: str
    primary_reasons: list[str]
    fallback_targets: list[str]

    def to_dict(self) -> dict[str, object]:
        return {
            "netuid": self.netuid,
            "target": self.target_label,
            "primary_reasons": list(self.primary_reasons),
            "fallback_targets": list(self.fallback_targets),
        }


@dataclass(frozen=True)
class RepositoryResolution:
    repositories: list[Any]
    skipped_inaccessible: list[str]
    attribution_rejections: list[str]
    inaccessible_status_codes: list[int]
    attempted_targets: int
    rejected_targets: int


@dataclass(frozen=True)
class _RepositoryLimitView:
    full_name: str
    pushed_at: str | None
    archived: bool
    fork: bool
    private: bool


@dataclass(frozen=True)
class SubnetCrawlSuccess:
    netuid: int
    target_label: str
    output_dir: Path
    repositories: int
    status: str
    run_id: str
    written_files: tuple[Path, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "netuid": self.netuid,
            "target": self.target_label,
            "output_dir": str(self.output_dir),
            "repositories": self.repositories,
            "run_id": self.run_id,
            "status": self.status,
            "written_files": [str(path) for path in self.written_files],
        }


@dataclass(frozen=True)
class _DeferredCrawlState:
    """The part of a crawl result needed to save its state, without holding its commit rows."""

    org: str
    run: Any
    repo_state_updates: list[Any]


@dataclass
class SubnetCrawlReport:
    succeeded: list[SubnetCrawlSuccess]
    failed: list[SubnetCrawlFailure]
    skipped_unresolved_netuids: list[int]
    skipped_inaccessible: list[SubnetCrawlSkip]
    report_path: Path | None = None
    fallback_used: list[SubnetFallbackUse] = field(default_factory=list)
    skipped_attribution: list[SubnetCrawlSkip] = field(default_factory=list)

    run_id: str = field(default_factory=lambda: uuid4().hex)
    pending: set[int] = field(default_factory=set)
    status: str = "running"
    total: int = 0

    @property
    def succeeded_netuids(self) -> list[int]:
        return [item.netuid for item in self.succeeded]

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "complete": self.status == "complete",
            "total": self.total,
            "failed_count": len(self.failed),
            "pending_count": len(self.pending),
            "pending_netuids": sorted(self.pending),
            "succeeded": [item.to_dict() for item in self.succeeded],
            "failed": [item.to_dict() for item in self.failed],
            "skipped_unresolved_netuids": list(self.skipped_unresolved_netuids),
            "skipped_inaccessible": [item.to_dict() for item in self.skipped_inaccessible],
            "skipped_attribution": [item.to_dict() for item in self.skipped_attribution],
            "fallback_used": [item.to_dict() for item in self.fallback_used],
        }


def crawl_resolved_subnets(
    document: ResolutionDocument,
    *,
    output_dir: str | Path,
    cache_dir: str | Path,
    state_db: str | Path | None = None,
    token: str | None = None,
    active_since: str | None = None,
    since: str | None = None,
    until: str | None = None,
    include_archived: bool = False,
    include_forks: bool = False,
    max_repos: int | None = None,
    prefer_ssh: bool = False,
    ref_scope: str = REF_SCOPE_DEFAULT_BRANCH,
    workers: int = 1,
    fail_fast: bool = False,
    verify_identities: Callable[[], None] | None = None,
    commit_changes_filtration_level: CommitChangesFiltrationLevel = DEFAULT_COMMIT_CHANGES_FILTRATION_LEVEL,
) -> SubnetCrawlReport:
    """Crawl each resolved subnet independently under subnet-scoped target labels."""
    output_path = Path(output_dir)
    cache_path = Path(cache_dir)
    succeeded: list[SubnetCrawlSuccess] = []
    failed: list[SubnetCrawlFailure] = []
    skipped_inaccessible: list[SubnetCrawlSkip] = []
    skipped_attribution: list[SubnetCrawlSkip] = []
    fallback_used: list[SubnetFallbackUse] = []
    recover_publication(output_path)
    if not document.netuids:
        raise ValueError("refusing to publish an empty subnet population")
    with suppress(OSError):  # An unreadable ranking may still be valid.
        if verify_scores(output_path) is None:
            (output_path / "subnet-scores.json").unlink(missing_ok=True)
    targets = output_path / "subnet-targets.json"
    if not targets.exists() or json.loads(targets.read_text(encoding="utf-8")) != document.to_dict():
        write_resolution_outputs(document, output_path)
    unresolved = sorted({item.netuid for item in document.unresolved})
    report_path = output_path / "crawl-report.json"
    report = SubnetCrawlReport(
        succeeded=succeeded,
        failed=failed,
        skipped_unresolved_netuids=unresolved,
        skipped_inaccessible=skipped_inaccessible,
        report_path=report_path,
        fallback_used=fallback_used,
        skipped_attribution=skipped_attribution,
        pending=set(document.netuids) - set(unresolved),
        total=len(document.netuids),
    )
    deferred_states: list[_DeferredCrawlState] = []
    as_of = scoring._today_utc().isoformat()
    stage = output_path / STAGE_DIRNAME

    def publish_progress() -> None:
        _retry_write(lambda: write_json_atomic(report_path, report.to_dict()))

    try:
        publish_progress()
        if stage.exists():
            shutil.rmtree(stage)
        for netuid in document.netuids:
            subnet_document = document.for_netuid(netuid)
            if not subnet_document.targets:
                continue
            target_label = epoch_scoped_target(
                subnet_document.target_label,
                subnet_document.identity_epoch_for_netuid(netuid),
            )
            try:
                transfer_active = any(
                    target.expected_repository_id == TURBOVISION_TRANSFER.repository_id
                    for target in (*subnet_document.targets, *subnet_document.fallback_targets)
                )
                resolution = _resolve_repositories_for_subnet(
                    subnet_document.targets,
                    token=token,
                    active_since=active_since,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_repos=max_repos,
                    transfer_active=transfer_active,
                )
                if _should_retry_with_fallback(resolution, subnet_document.fallback_targets):
                    fallback_resolution = _resolve_repositories_for_subnet(
                        subnet_document.fallback_targets,
                        token=token,
                        active_since=active_since,
                        include_archived=include_archived,
                        include_forks=include_forks,
                        max_repos=max_repos,
                        transfer_active=transfer_active,
                    )
                    if fallback_resolution.repositories:
                        fallback_used.append(
                            SubnetFallbackUse(
                                netuid=netuid,
                                target_label=target_label,
                                primary_reasons=[
                                    *resolution.skipped_inaccessible,
                                    *resolution.attribution_rejections,
                                ],
                                fallback_targets=[target.url for target in subnet_document.fallback_targets],
                            )
                        )
                        skipped_inaccessible.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in fallback_resolution.skipped_inaccessible
                        )
                        skipped_attribution.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in fallback_resolution.attribution_rejections
                        )
                        resolution = fallback_resolution
                    else:
                        skipped_inaccessible.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in resolution.skipped_inaccessible
                        )
                        skipped_inaccessible.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in fallback_resolution.skipped_inaccessible
                        )
                        skipped_attribution.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in resolution.attribution_rejections
                        )
                        skipped_attribution.extend(
                            SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                            for reason in fallback_resolution.attribution_rejections
                        )
                        continue
                else:
                    skipped_inaccessible.extend(
                        SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                        for reason in resolution.skipped_inaccessible
                    )
                    skipped_attribution.extend(
                        SubnetCrawlSkip(netuid=netuid, target_label=target_label, reason=reason)
                        for reason in resolution.attribution_rejections
                    )
                    if not resolution.repositories and (
                        resolution.skipped_inaccessible or resolution.attribution_rejections
                    ):
                        continue
                result = crawl_repositories(
                    target_label,
                    resolution.repositories,
                    cache_dir=cache_path,
                    state_db=state_db,
                    active_since=active_since,
                    since=since,
                    until=until,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_repos=max_repos,
                    prefer_ssh=prefer_ssh,
                    ref_scope=ref_scope,
                    workers=workers,
                    fail_fast=fail_fast,
                    commit_changes_filtration_level=commit_changes_filtration_level,
                    # Advance incremental repo state only after publication, so an unpublished
                    # crawl does not drop its commits from the next delta.
                    finalize_state=state_db is None,
                )
                subnet_output_dir = stage / "subnets" / str(netuid) / "crawl"
                try:
                    written_files = tuple(
                        write_crawl_outputs(
                            result,
                            subnet_output_dir,
                            write_json=True,
                            write_csv_files=False,
                        )
                    )
                    summary_path = subnet_output_dir / "summary.json"
                    summary = json.loads(summary_path.read_text(encoding="utf-8"))
                    summary.update(
                        snapshot_id=report.run_id,
                        score_as_of=as_of,
                        commit_changes_filtration_level=commit_changes_filtration_level,
                    )
                    write_json_atomic(summary_path, summary)
                except Exception as exc:
                    if state_db:
                        error_messages = [result.run.error_message, f"output write failed: {exc}"]
                        finalize_crawl_state(
                            result,
                            state_db,
                            status="failed",
                            error_message=redact_text("; ".join(message for message in error_messages if message)),
                            update_repo_states=False,
                        )
                    raise
                if state_db:
                    deferred_states.append(
                        _DeferredCrawlState(
                            result.org, result.run, _settled_updates(result, Window.from_summary(summary))
                        )
                    )
                success = SubnetCrawlSuccess(
                    netuid=netuid,
                    target_label=target_label,
                    output_dir=subnet_output_dir,
                    repositories=len(result.repositories),
                    status=result.run.status,
                    run_id=getattr(result.run, "run_id", ""),
                    written_files=written_files,
                )
                if result.run.status == "success":
                    succeeded.append(success)
                    continue
                failed.append(
                    SubnetCrawlFailure(
                        netuid=netuid,
                        target_label=target_label,
                        reason=_crawl_status_failure_reason(result),
                    )
                )
                if fail_fast:
                    break
            except Exception as exc:  # noqa: BLE001 - per-subnet failures should not abort the whole dataset
                failed.append(SubnetCrawlFailure(netuid=netuid, target_label=target_label, reason=redact_text(exc)))
                if fail_fast:
                    break
            finally:
                outcomes = (succeeded, failed, skipped_inaccessible, skipped_attribution)
                if any(items and items[-1].netuid == netuid for items in outcomes):
                    report.pending.discard(netuid)
                publish_progress()

        # An explicit failure is terminal. A fail-fast abort is incomplete
        # even if the failure happened on the last target.
        if report.pending or (failed and (fail_fast or not succeeded)):
            report.status = "failed"
            publish_progress()
        else:
            report.status = "publishing"
            publish_progress()
            # A partial upstream run or a failed write may have left files
            # behind. A failed row publishes its zero score alone.
            for failure in failed:
                partial = stage / "subnets" / str(failure.netuid) / "crawl"
                if partial.exists():
                    shutil.rmtree(partial)
            _retry_write(lambda: write_json_atomic(stage / "crawl-report.json", report.to_dict()))
            _retry_write(lambda: write_score_outputs(document, stage))
            if verify_identities is not None:
                verify_identities()

            def complete_report() -> None:
                report.succeeded = [
                    replace(
                        item,
                        output_dir=output_path / item.output_dir.relative_to(stage),
                        written_files=tuple(output_path / path.relative_to(stage) for path in item.written_files),
                    )
                    for item in succeeded
                ]
                report.status = "complete"
                publish_progress()

            promote(output_path, stage, report.run_id, on_commit=complete_report)
        try:
            _finalize_deferred_states(deferred_states, state_db, published=report.status == "complete")
        except Exception as exc:
            raise RuntimeError(f"could not save incremental crawl state: {redact_text(exc)}") from exc
        return report
    except (Exception, KeyboardInterrupt):
        if report.status != "complete":
            report.status = "failed"
            publish_progress()
            with suppress(Exception):  # Keep the original error. Unsaved heads only repeat commits.
                _finalize_deferred_states(deferred_states, state_db, published=False)
        raise


def _settled_updates(result: Any, window: Window) -> list[Any]:
    """Drop the new head of a repository that has commits just past this run's window.

    A crawl can cross midnight and read commits that only the next window
    credits. Its previous head must stay so the next delta includes them. A
    commit dated further ahead has a wrong clock and must not hold it forever.
    """
    if window.inclusive:
        return result.repo_state_updates
    horizon = max(window.until + timedelta(days=1), datetime.now(UTC))
    waiting = {commit.repo for commit in result.commits if window.until <= commit.authored_at <= horizon}
    return [update for update in result.repo_state_updates if update.repo not in waiting]


def _finalize_deferred_states(
    states: list[_DeferredCrawlState],
    state_db: str | Path | None,
    *,
    published: bool,
) -> None:
    """Record finished runs, advancing repo heads only for output that was published."""
    while states:
        state = states.pop(0)
        if not published:
            finalize_crawl_state(
                state,
                state_db,
                status="failed",
                error_message="crawl output was not published",
                update_repo_states=False,
            )
        elif state.run.status == "success":
            finalize_crawl_state(state, state_db)
        else:
            # A partial crawl scores zero and its output is discarded.
            finalize_crawl_state(state, state_db, update_repo_states=False)


def _retry_write(write: Callable[[], object]) -> None:
    """A publication retry must never re-acquire a subnet or change its outcome."""
    try:
        write()
    except OSError:
        write()


def _fetch_pinned_repository(target: GitHubTarget, token: str | None) -> tuple[RepoInfo, object]:
    # git-crawl's RepoInfo drops the numeric ID. Keep it from the same response used to build the crawl candidate.
    ref = parse_github_repo_url(target.url)
    request = Request(f"{GITHUB_API_URL}/repos/{ref.full_name}", headers=_headers(token))
    payload = _request_json(
        request,
        urlopen=urlopen,
        retry_policy=RetryPolicy(max_attempts=5, initial_delay=2.0),
    )
    if not isinstance(payload, dict):
        raise GitHubAPIError(f"Unexpected GitHub repository response for {ref.full_name}", url=request.full_url)
    return _repo_from_api(payload), payload.get("id")


def _resolve_repositories_for_subnet(
    targets: list[GitHubTarget] | tuple[GitHubTarget, ...],
    *,
    token: str | None,
    active_since: str | None,
    include_archived: bool,
    include_forks: bool,
    max_repos: int | None,
    transfer_active: bool,
) -> RepositoryResolution:
    repositories: list[Any] = []
    skipped_inaccessible: list[str] = []
    attribution_rejections: list[str] = []
    inaccessible_status_codes: list[int] = []
    attempted_targets = 0
    rejected_targets = 0
    repository_targets = [target for target in targets if target.kind == "repository"]
    for target in repository_targets:
        if _has_reached_selected_repo_limit(
            repositories,
            active_since=active_since,
            include_archived=include_archived,
            include_forks=include_forks,
            max_repos=max_repos,
        ):
            break
        attempted_targets += 1
        target_rejection = target_attribution_rejection(target)
        if target_rejection is not None:
            attribution_rejections.append(target_rejection)
            rejected_targets += 1
            continue
        try:
            if target.expected_repository_id is not None:
                candidates = [_fetch_pinned_repository(target, token)]
            else:
                repositories_from_url = list_repositories_from_urls([target.url], token=token, max_repos=1)
                candidates = [(repo, None) for repo in repositories_from_url]
            accepted_candidates = []
            for candidate, repository_id in candidates:
                rejection = canonical_repository_rejection(target, getattr(candidate, "full_name", None), repository_id)
                if rejection is not None:
                    attribution_rejections.append(rejection)
                    continue
                accepted_candidates.append(candidate)
            if candidates and not accepted_candidates:
                rejected_targets += 1
            _append_unique_repositories(
                repositories,
                accepted_candidates,
                active_since=active_since,
                include_archived=include_archived,
                include_forks=include_forks,
                max_repos=max_repos,
            )
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise
            skipped_inaccessible.append(redact_text(exc))
            inaccessible_status_codes.append(exc.status_code)
    for target in targets:
        if target.kind != "owner":
            continue
        if _has_reached_selected_repo_limit(
            repositories,
            active_since=active_since,
            include_archived=include_archived,
            include_forks=include_forks,
            max_repos=max_repos,
        ):
            break
        attempted_targets += 1
        target_rejection = target_attribution_rejection(target)
        if target_rejection is not None:
            attribution_rejections.append(target_rejection)
            rejected_targets += 1
            continue
        try:
            owner_repos = list_owner_repositories(target.owner, owner_type="auto", token=token)
            accepted_owner_repos = []
            for candidate in owner_repos:
                full_name = getattr(candidate, "full_name", None)
                rejection = canonical_owner_rejection(target, full_name)
                if rejection is None and transfer_active and TURBOVISION_TRANSFER.matches_url(
                    f"https://github.com/{str(full_name).strip()}"
                ):
                    rejection = f"GitHub repository {full_name} requires the explicit SN44 repository ID check"
                if rejection is not None:
                    attribution_rejections.append(rejection)
                    continue
                accepted_owner_repos.append(candidate)
            if owner_repos and not accepted_owner_repos:
                rejected_targets += 1
            _append_unique_repositories(
                repositories,
                accepted_owner_repos,
                active_since=active_since,
                include_archived=include_archived,
                include_forks=include_forks,
                max_repos=max_repos,
            )
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise
            skipped_inaccessible.append(redact_text(exc))
            inaccessible_status_codes.append(exc.status_code)
    return RepositoryResolution(
        repositories=_dedupe_repositories(repositories),
        skipped_inaccessible=skipped_inaccessible,
        attribution_rejections=attribution_rejections,
        inaccessible_status_codes=inaccessible_status_codes,
        attempted_targets=attempted_targets,
        rejected_targets=rejected_targets,
    )


def _should_retry_with_fallback(
    resolution: RepositoryResolution,
    fallback_targets: list[GitHubTarget] | tuple[GitHubTarget, ...],
) -> bool:
    if not fallback_targets or resolution.repositories or resolution.attempted_targets <= 0:
        return False
    terminal_rejections = len(resolution.inaccessible_status_codes) + resolution.rejected_targets
    return terminal_rejections == resolution.attempted_targets and all(
        status == 404 for status in resolution.inaccessible_status_codes
    )


def _crawl_status_failure_reason(result: Any) -> str:
    status = str(getattr(getattr(result, "run", None), "status", "unknown"))
    failed_repositories = list(getattr(result, "failed_repositories", []) or [])
    if not failed_repositories:
        return f"crawl completed with status {status}"

    details: list[str] = []
    for failure in failed_repositories[:5]:
        full_name = getattr(failure, "full_name", getattr(failure, "repo", "repository"))
        error = getattr(failure, "error", "")
        details.append(f"{full_name}: {error}" if error else str(full_name))
    if len(failed_repositories) > len(details):
        details.append(f"{len(failed_repositories) - len(details)} more failed repositories")
    return redact_text(f"crawl completed with status {status}; failed repositories: {'; '.join(details)}")


def _has_reached_selected_repo_limit(
    repositories: list[Any],
    *,
    active_since: str | None,
    include_archived: bool,
    include_forks: bool,
    max_repos: int | None,
) -> bool:
    if max_repos is None:
        return False
    selected, _excluded = partition_repositories(
        [_repository_limit_view(repo) for repo in _dedupe_repositories(repositories)],
        active_since=active_since,
        include_archived=include_archived,
        include_forks=include_forks,
        max_repos=max_repos,
    )
    return len(selected) >= max_repos


def _append_unique_repositories(
    repositories: list[Any],
    candidates: list[Any],
    *,
    active_since: str | None,
    include_archived: bool,
    include_forks: bool,
    max_repos: int | None,
) -> None:
    seen = {_repository_key(repo) for repo in repositories}
    seen.discard("")
    for repo in candidates:
        key = _repository_key(repo)
        if not key or key in seen:
            continue
        repositories.append(repo)
        seen.add(key)
        # Count the same selected repository set that git-crawl will crawl; excluded
        # archived/fork/private/inactive repos should not consume --max-repos.
        if _has_reached_selected_repo_limit(
            repositories,
            active_since=active_since,
            include_archived=include_archived,
            include_forks=include_forks,
            max_repos=max_repos,
        ):
            break


def _dedupe_repositories(repositories: list[Any]) -> list[Any]:
    seen: set[str] = set()
    deduped: list[Any] = []
    for repo in repositories:
        key = _repository_key(repo)
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(repo)
    return deduped


def _repository_key(repo: Any) -> str:
    return str(getattr(repo, "full_name", getattr(repo, "name", ""))).lower()


def _repository_limit_view(repo: Any) -> _RepositoryLimitView:
    return _RepositoryLimitView(
        full_name=_repository_key(repo),
        pushed_at=getattr(repo, "pushed_at", None),
        archived=bool(getattr(repo, "archived", False)),
        fork=bool(getattr(repo, "fork", False)),
        private=bool(getattr(repo, "private", False)),
    )
