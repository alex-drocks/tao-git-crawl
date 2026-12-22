"""Publish the crawl tree and its ranking as one generation on the output filesystem."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .atomic_io import write_json_atomic
from .identity_epochs import IDENTITY_EPOCH_SCHEMA_VERSION, IDENTITY_RECONCILIATION_FILENAME


@contextmanager
def output_writer(output: Path) -> Iterator[None]:
    """Serialize CLI writers, including resolution and lifecycle reconciliation."""
    import fcntl

    output.mkdir(parents=True, exist_ok=True)
    with (output / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def published_scores(output: Path) -> dict | None:
    """Only accept a whole generation bound to the current population and registration markers."""
    if (output / IDENTITY_RECONCILIATION_FILENAME).exists():
        return None
    try:
        aggregate = json.loads((output / "subnet-scores.json").read_text(encoding="utf-8"))
        targets = json.loads((output / "subnet-targets.json").read_text(encoding="utf-8"))
        epochs = targets["identity_epochs"]
        rows = aggregate["scores"]
        run_id = aggregate["run_id"]
        if not run_id or aggregate["complete"] is not True or aggregate["pending_count"] != 0:
            return None
        if not rows or len(rows) != len(epochs):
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
            marker = json.loads((subnet / "identity-epoch.json").read_text(encoding="utf-8"))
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
                summary = json.loads((subnet / "crawl" / "summary.json").read_text(encoding="utf-8"))
                if summary["snapshot_id"] != run_id or summary["status"] != "success":
                    return None
        return aggregate
    except (OSError, KeyError, TypeError, ValueError):
        return None


def recover_publication(output: Path) -> None:
    """Recover an interrupted directory swap before reconciling a new set of epochs."""
    sentinel = output / IDENTITY_RECONCILIATION_FILENAME
    previous = output / ".previous-subnets"
    if not sentinel.exists():
        return
    marker = json.loads(sentinel.read_text(encoding="utf-8"))
    if marker.get("status") != "publishing":
        return
    scores = output / "subnet-scores.json"
    committed = scores.exists() and json.loads(scores.read_text(encoding="utf-8")).get("run_id") == marker["run_id"]
    if not committed and previous.exists():
        if (output / "subnets").exists():
            (output / "subnets").rename(output / ".pending-crawl" / "subnets")
        previous.rename(output / "subnets")
    sentinel.unlink()


def promote(output: Path, stage: Path, run_id: str) -> None:
    """Keep the old aggregate until the entire replacement tree is ready, then commit it last."""
    live = output / "subnets"
    previous = output / ".previous-subnets"
    sentinel = output / IDENTITY_RECONCILIATION_FILENAME
    if sentinel.exists():
        raise RuntimeError("identity reconciliation has not completed")
    if previous.exists():
        shutil.rmtree(previous)
    # Carry over the identity files and omitted subnet histories. A new crawl
    # directory always replaces a whole old one, including all its JSONL files.
    if live.exists():

        def replaced(directory: str, names: list[str]) -> set[str]:
            relative = Path(directory).relative_to(live)
            new = stage / "subnets" / relative
            return {name for name in names if name in {"score.json", "crawl"} and (new / name).exists()}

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
            sentinel.unlink()
            break
    if previous.exists():
        shutil.rmtree(previous, ignore_errors=True)
