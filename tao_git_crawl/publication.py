"""Publish the crawl tree and its ranking as one generation on the output filesystem."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from .atomic_io import write_json_atomic
from .identity_epochs import IDENTITY_EPOCH_SCHEMA_VERSION, IDENTITY_RECONCILIATION_FILENAME, epoch_scoped_target

PREVIOUS_SUBNETS_DIRNAME = ".previous-subnets"
STAGE_DIRNAME = ".pending-crawl"


@contextmanager
def output_writer(output: Path) -> Iterator[None]:
    """Serialize CLI writers, including resolution and lifecycle reconciliation."""
    import fcntl

    output.mkdir(parents=True, exist_ok=True)
    with (output / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def file_version(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=512)
def _read_binding(path: Path, version: tuple[int, ...]) -> dict:
    """Cache only private verification inputs. Never cache an error or a racing replacement."""
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
        if file_version(os.fstat(handle.fileno())) != version:
            raise OSError("publication changed while reading")
        return payload


def _binding(path: Path) -> dict:
    return _read_binding(path, file_version(path.stat()))


def published_scores(output: Path) -> dict | None:
    """The verified ranking, or nothing to serve if it is invalid or cannot be read."""
    try:
        return verify_scores(output)
    except OSError:
        return None


def verify_scores(output: Path) -> dict | None:
    """Only accept a whole generation bound to the current population and registration markers.

    None means there is no valid generation. A read error proves nothing about
    it and is raised, so callers never discard a good ranking because of one.
    """
    if (output / IDENTITY_RECONCILIATION_FILENAME).exists():
        return None
    try:
        aggregate = json.loads((output / "subnet-scores.json").read_text(encoding="utf-8"))
        targets = _binding(output / "subnet-targets.json")
        epochs = targets["identity_epochs"]
        rows = aggregate["scores"]
        run_id = aggregate["run_id"]
        if not run_id or aggregate["complete"] is not True or aggregate["pending_count"] != 0:
            return None
        if not rows or len(rows) != len(epochs) or aggregate["target"] != targets["target"]:
            return None
        seen = set()
        for row in rows:
            netuid = row["netuid"]
            if type(netuid) is not int or netuid in seen or row["snapshot_id"] != run_id:
                return None
            seen.add(netuid)
            if row["rank_total"] != len(rows) or row["status"] not in {
                "scored",
                "no_crawlable_repositories",
                "unresolved",
                "attribution_rejected",
                "crawl_failed",
            }:
                return None
            subnet = output / "subnets" / str(netuid)
            marker = _binding(subnet / "identity-epoch.json")
            if not (
                marker["schema_version"] == IDENTITY_EPOCH_SCHEMA_VERSION
                and marker["netuid"] == netuid
                and marker["epoch_id"] == row["epoch_id"] == epochs[str(netuid)]
                and marker["epoch_id"] == f"registration-{marker['registered_at']}"
                and type(marker["registered_at"]) is int
                and marker["registered_at"] > 0
            ):
                return None
            if row["status"] in {"scored", "no_crawlable_repositories"}:
                summary = _binding(subnet / "crawl" / "summary.json")
                expected_target = epoch_scoped_target(f"bittensor-subnet-{netuid}", row["epoch_id"])
                if (
                    summary["snapshot_id"] != run_id
                    or summary["status"] != "success"
                    or summary["org"] != expected_target
                ):
                    return None
        return aggregate
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return None


def recover_publication(output: Path, *, keep_guard: bool = False) -> bool:
    """Restore a whole generation and optionally leave its guard for identity reconciliation."""
    sentinel = output / IDENTITY_RECONCILIATION_FILENAME
    previous = output / PREVIOUS_SUBNETS_DIRNAME
    if not sentinel.exists():
        return False
    marker = json.loads(sentinel.read_text(encoding="utf-8"))
    if marker.get("status") != "publishing":
        return False
    scores = output / "subnet-scores.json"
    committed = scores.exists() and json.loads(scores.read_text(encoding="utf-8")).get("run_id") == marker["run_id"]
    if not committed and previous.exists():
        if (output / "subnets").exists():
            (output / "subnets").rename(output / STAGE_DIRNAME / "subnets")
        previous.rename(output / "subnets")
    if committed:
        _complete_report(output, marker["run_id"])
    if not keep_guard:
        sentinel.unlink()
    return True


def _complete_report(output: Path, run_id: str) -> None:
    """Match the progress report of an interrupted run to the generation it did commit."""
    path = output / "crawl-report.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if not isinstance(report, dict) or report.get("run_id") != run_id:
        return
    staged = str(output / STAGE_DIRNAME)

    def live(value: str) -> str:
        return str(output) + value.removeprefix(staged) if value.startswith(staged) else value

    for row in report.get("succeeded", []):
        row["output_dir"] = live(row["output_dir"])
        row["written_files"] = [live(name) for name in row["written_files"]]
    write_json_atomic(path, {**report, "status": "complete", "complete": True})


def promote(output: Path, stage: Path, run_id: str, *, on_commit: Callable[[], None]) -> None:
    """Keep the old aggregate until the entire replacement tree is ready, then commit it last."""
    live = output / "subnets"
    previous = output / PREVIOUS_SUBNETS_DIRNAME
    sentinel = output / IDENTITY_RECONCILIATION_FILENAME
    if sentinel.exists():
        raise RuntimeError("identity reconciliation has not completed")
    if previous.exists():
        shutil.rmtree(previous)
    # Carry over the identity files and omitted subnet histories. A new crawl
    # directory always replaces a whole old one, including all its JSONL files.
    if live.exists():

        def replaced(directory: str, _names: list[str]) -> set[str]:
            relative = Path(directory).relative_to(live)
            new = stage / "subnets" / relative
            # A staged score replaces *all* previous activity for that row,
            # including when a failure or skip produced no crawl directory.
            return {"score.json", "crawl"} if (new / "score.json").exists() else set()

        shutil.copytree(live, stage / "subnets", copy_function=os.link, dirs_exist_ok=True, ignore=replaced)
    # Verify the bindings before retiring a good tree. Library callers
    # without lifecycle markers can only produce offline files.
    if any((stage / "subnets").glob("*/identity-epoch.json")):
        shutil.copyfile(output / "subnet-targets.json", stage / "subnet-targets.json")
        if published_scores(stage) is None:
            raise ValueError("staged scores do not match the reconciled identities and crawl summaries")

    for attempt in range(2):
        try:
            write_json_atomic(sentinel, {"status": "publishing", "run_id": run_id})
            if live.exists():
                live.rename(previous)
            (stage / "subnets").rename(live)
            (stage / "subnet-scores.json").replace(output / "subnet-scores.json")
        except OSError:
            recover_publication(output)
            if attempt:
                raise
        else:
            # Once the aggregate is committed, never retry the swap. A crash
            # during the report write leaves the sentinel for recovery.
            on_commit()
            sentinel.unlink()
            break
    if previous.exists():
        shutil.rmtree(previous, ignore_errors=True)
