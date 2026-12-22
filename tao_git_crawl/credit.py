"""The UTC author window and repository-scoped join shared by scores and public activity."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .activity_filter import has_valid_churn_metrics, noise_change_class
from .models import CreditExclusion

MOMENTUM_WINDOW_DAYS = 30
type CommitKey = tuple[str, str]


def utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value.strip())
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Window:
    since: datetime | None
    until: datetime
    inclusive: bool

    @classmethod
    def from_summary(cls, summary: dict) -> Window:
        since = utc_timestamp(summary.get("history_since"))
        until = utc_timestamp(summary.get("history_until"))
        if until is not None:
            return cls(since, until, True)
        anchor = utc_timestamp(summary.get("score_as_of")) or datetime.now(UTC)
        tomorrow = anchor.date() + timedelta(days=1)
        return cls(since, datetime.combine(tomorrow, datetime.min.time(), UTC), False)

    def contains(self, instant: datetime) -> bool:
        if self.since is not None and instant < self.since:
            return False
        return instant <= self.until if self.inclusive else instant < self.until

    def in_momentum(self, day: date) -> bool:
        end = self.until.date()
        return end - timedelta(days=MOMENTUM_WINDOW_DAYS) <= day < end


def _key(row: dict) -> CommitKey | None:
    def text(key: str) -> str:
        value = row.get(key)
        return value.strip() if isinstance(value, str) else ""

    repo, sha = text("repo"), text("sha") or text("commit_sha")
    return (repo, sha) if repo and sha else None


def _contributor(row: dict) -> str:
    for key in ("login", "email", "name"):
        value = row.get("author_" + key)
        if isinstance(value, str) and value.strip():
            value = value.strip()
            return f"{key}:{value if key == 'name' else value.lower()}"
    return "unknown"


@dataclass
class Commit:
    row: dict
    repo: str
    day: date
    contributor: str
    stats: dict = field(default_factory=lambda: {"file_changes": 0, "lines_added": 0, "lines_deleted": 0})


def json_rows(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row


def history_commits(directory: Path, window: Window) -> dict[CommitKey, Commit]:
    commits = {}
    for row in json_rows(directory / "commits.jsonl"):
        key = _key(row)
        if not key or key in commits:
            continue
        instant = utc_timestamp(row.get("authored_at"))
        if instant is not None and window.contains(instant):
            commits[key] = Commit(row, key[0], instant.date(), _contributor(row))
    return commits


def credited_changes(
    directory: Path,
    commits: dict[CommitKey, Commit],
    exclusions: tuple[CreditExclusion, ...],
    on_skip: Callable[[dict, str], None] | None = None,
) -> Iterator[dict]:
    seen: dict[CommitKey, set[str]] = {}
    for row in json_rows(directory / "file_changes.jsonl"):
        key = _key(row)
        if key not in commits or not has_valid_churn_metrics(row):
            continue
        reason = noise_change_class(row, exclusions)
        if reason is not None:
            if on_skip:
                on_skip(row, reason)
            continue
        path = row.get("path") or row.get("filename")
        paths = seen.setdefault(key, set())
        if not isinstance(path, str) or not path or path in paths:
            continue
        paths.add(path)
        stats = commits[key].stats
        stats["file_changes"] += 1
        stats["lines_added"] += row.get("additions", row.get("lines_added")) or 0
        stats["lines_deleted"] += row.get("deletions", row.get("lines_deleted")) or 0
        yield row


def credited_commits(
    directory: Path,
    window: Window,
    exclusions: tuple[CreditExclusion, ...],
    on_skip: Callable[[dict, str], None] | None = None,
) -> list[Commit]:
    commits = history_commits(directory, window)
    for _ in credited_changes(directory, commits, exclusions, on_skip):
        pass
    return [commit for commit in commits.values() if commit.stats["file_changes"]]
