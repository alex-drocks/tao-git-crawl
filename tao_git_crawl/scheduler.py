"""Long-running scheduler that periodically crawls all Bittensor subnets.

Usage::

    docker compose up --build

Environment variables (all have defaults):
    GITHUB_TOKEN                    GitHub personal access token (required)
    TAO_CRAWL_INTERVAL_SECONDS      Seconds between crawl runs (default: 86400)
    TAO_CRAWL_IDENTITY_CHECK_SECONDS
                                    Poll live subnet identities while idle (default: 900; 0 disables)
    TAO_CRAWL_NETWORK               Bittensor network preset (default: finney)
    TAO_CRAWL_OUTPUT_DIR            Output directory (default: /data/output)
    TAO_CRAWL_CACHE_DIR             Git mirror cache (default: /data/cache)
    TAO_CRAWL_INCREMENTAL           Use git-crawl incremental state (default: false)
    TAO_CRAWL_STATE_DB              SQLite state path when incremental mode is enabled
    TAO_CRAWL_WORKERS               Concurrent repo workers (default: 4)
    TAO_CRAWL_WINDOW_DAYS           Rolling score/activity window (default: 365)
    TAO_CRAWL_SINCE                 Fixed commit since date override (default: unset)
    TAO_CRAWL_COMMIT_CHANGES_FILTRATION_LEVEL
                                    all | non_binary | source_like (default: source_like)
    TAO_CRAWL_REGISTRY_URL          Optional remote JSON registry URL
    TAO_CRAWL_REGISTRY              Optional local JSON registry path
    TAO_CRAWL_CONFIG                Optional user Python config path
    TAO_CRAWL_LOG_DIR               Directory for per-run log files (default: /data/logs)
    TAO_CRAWL_RUN_ON_START          Run immediately on container start (default: true)
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import NamedTuple, TextIO

from .atomic_io import write_json_atomic
from .cli import EXIT_SUBNET_FAILURES
from .identity_epochs import IDENTITY_RECONCILIATION_FILENAME, identity_epoch
from .models import GITHUB_DISCOVERY_FIELDS, SubnetIdentityRecord
from .providers import DEFAULT_NETWORK_ENDPOINTS, SubstrateSubnetIdentityProvider
from .publication import output_writer, verify_scores

logger = logging.getLogger("tao-git-crawl.scheduler")
DEFAULT_CRAWL_WINDOW_DAYS = 365
DEFAULT_IDENTITY_CHECK_SECONDS = 900
MAX_IDENTITY_GUARD_RUNS = 3
# Crawls are expensive. Each early one that fails doubles the wait from here.
OWED_CRAWL_BACKOFF_SECONDS = 1800
SNAPSHOT_READ_ATTEMPTS = 3
GUARD_WRITE_ATTEMPTS = 3
# Exit 3 also publishes a complete generation and participates in identity retries.
COMPLETED_CRAWL_EXIT_CODES = frozenset({0, EXIT_SUBNET_FAILURES})
IDENTITY_CHANGED_MESSAGE = "Live subnet identity changed; starting crawl before the normal interval"
type IdentityFingerprint = tuple[tuple[int, int | None, str, tuple[str, ...]], ...]


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    return int(value)


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in {"1", "true", "yes", "on"}


def _today_utc() -> date:
    return datetime.now(UTC).date()


def _crawl_since_from_env(today: date | None = None) -> str:
    explicit_since = os.environ.get("TAO_CRAWL_SINCE", "").strip()
    if explicit_since:
        return explicit_since

    window_days = _env_int("TAO_CRAWL_WINDOW_DAYS", DEFAULT_CRAWL_WINDOW_DAYS)
    if window_days <= 0:
        raise ValueError("TAO_CRAWL_WINDOW_DAYS must be greater than 0")
    anchor_date = today if today is not None else _today_utc()
    return (anchor_date - timedelta(days=window_days)).isoformat()


# ---------------------------------------------------------------------------
# CLI invocation
# ---------------------------------------------------------------------------

def build_crawl_command() -> list[str]:
    """Construct the tao-git-crawl crawl CLI from env vars."""
    cmd = [
        sys.executable, "-m", "tao_git_crawl.cli", "crawl",
        "--network", _env("TAO_CRAWL_NETWORK", "finney"),
        "--output-dir", _env("TAO_CRAWL_OUTPUT_DIR", "/data/output"),
        "--cache-dir", _env("TAO_CRAWL_CACHE_DIR", "/data/cache"),
        "--workers", _env("TAO_CRAWL_WORKERS", "4"),
        "--since", _crawl_since_from_env(),
        "--commit-changes-filtration-level", _env("TAO_CRAWL_COMMIT_CHANGES_FILTRATION_LEVEL", "source_like"),
    ]

    if _env_int("TAO_CRAWL_IDENTITY_CHECK_SECONDS", DEFAULT_IDENTITY_CHECK_SECONDS) > 0:
        cmd.append("--verify-identities")

    if _env_bool("TAO_CRAWL_INCREMENTAL", False):
        cmd += ["--state-db", _env("TAO_CRAWL_STATE_DB", "/data/state/db.sqlite")]

    registry_url = os.environ.get("TAO_CRAWL_REGISTRY_URL")
    if registry_url:
        cmd += ["--registry-url", registry_url]

    registry = os.environ.get("TAO_CRAWL_REGISTRY")
    if registry:
        cmd += ["--registry", registry]

    config = os.environ.get("TAO_CRAWL_CONFIG")
    if config:
        cmd += ["--config", config]

    return cmd


def run_crawl(log_dir: Path) -> int:
    """Execute one crawl run. Return exit code."""
    cmd = build_crawl_command()
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"crawl_{timestamp}.log"

    logger.info("Starting crawl run — log: %s", log_file)
    logger.info("Command: %s", " ".join(cmd))

    header = f"# crawl run started at {datetime.now(UTC).isoformat()}\n# command: {' '.join(cmd)}\n"
    log = _open_crawl_log(log_file, header)
    try:
        # Without a log file, the output goes to the scheduler's own.
        returncode = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT).returncode
    except OSError as exc:
        logger.error("Could not start the crawl: %s", exc)
        returncode = 1
    if log is not None:
        with suppress(OSError), log:
            log.write(f"# exit code: {returncode}\n")

    if returncode == 0:
        logger.info("Crawl run completed successfully — log: %s", log_file)
    elif returncode == EXIT_SUBNET_FAILURES:
        logger.warning("Crawl run completed with per-subnet failures — log: %s", log_file)
    else:
        logger.error("Crawl run failed with exit code %d — log: %s", returncode, log_file)

    return returncode


def _open_crawl_log(log_file: Path, header: str) -> TextIO | None:
    """A log that cannot be written, e.g. on a full disk, must not stop the scheduler or its crawls."""
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(header, encoding="utf-8")
        return log_file.open("a", encoding="utf-8")
    except OSError as exc:
        logger.error("Could not write the crawl log, so the crawl output follows here: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Live identity change detection
# ---------------------------------------------------------------------------

def _identity_fingerprint(records: list[SubnetIdentityRecord]) -> IdentityFingerprint:
    """Capture the on-chain identity fields that can change subnet attribution."""
    return tuple(
        sorted(
            (
                record.netuid,
                record.registered_at,
                record.subnet_name,
                tuple(getattr(record, field) for field in GITHUB_DISCOVERY_FIELDS),
            )
            for record in records
        )
    )


def _fetch_live_identity_fingerprint() -> IdentityFingerprint:
    network = _env("TAO_CRAWL_NETWORK", "finney")
    try:
        endpoint = DEFAULT_NETWORK_ENDPOINTS[network]
    except KeyError as exc:
        raise ValueError(f"unsupported TAO_CRAWL_NETWORK {network!r}") from exc
    records = list(SubstrateSubnetIdentityProvider(endpoint=endpoint).fetch_active())
    return _identity_fingerprint(records)


def _fetch_live_identity_fingerprint_safely() -> IdentityFingerprint | None:
    try:
        return _fetch_live_identity_fingerprint()
    except Exception as exc:  # noqa: BLE001 - a transient RPC failure must not stop scheduled crawls
        logger.warning("Could not check live subnet identities: %s", exc)
        return None


def _wait_for_crawl_trigger(
    interval: int,
    identity_check_interval: int,
    baseline: IdentityFingerprint | None,
    owed_delay: int | None = None,
) -> tuple[bool, IdentityFingerprint | None]:
    """Wait for the normal deadline, or return early when a crawl is owed or subnet identity changes.

    An owed crawl starts at the first successful poll after owed_delay seconds.
    The first value tells whether the crawl is early.
    """
    started = time.monotonic()
    deadline = started + interval
    latest = baseline
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, latest

        wait_seconds = remaining
        if identity_check_interval > 0:
            wait_seconds = min(wait_seconds, identity_check_interval)
        time.sleep(wait_seconds)

        if identity_check_interval <= 0:
            continue
        if owed_delay is not None and latest is not None:
            _hide_replaced_ranking(latest)
        current = _fetch_live_identity_fingerprint_safely()
        if current is None:
            continue
        if time.monotonic() >= deadline:
            return False, current
        if owed_delay is not None and time.monotonic() - started >= owed_delay:
            logger.warning("The last crawl failed or was interrupted; retrying before the normal interval")
            return True, current
        if latest is None:
            # Nothing to compare with after an outage except the retained ranking.
            output = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
            snapshot = _snapshot_state(output, current)
            if snapshot is _Snapshot.UNREADABLE:
                continue  # Compare with the ranking again on the next poll.
            if snapshot is _Snapshot.MISMATCH:
                logger.warning(IDENTITY_CHANGED_MESSAGE)
                return True, current
        elif current != latest:
            logger.warning(IDENTITY_CHANGED_MESSAGE)
            return True, current
        latest = current


class _Snapshot(Enum):
    ABSENT = auto()
    UNREADABLE = auto()
    VERIFIED = auto()
    MISMATCH = auto()


def _snapshot_state(output: Path, fingerprint: IdentityFingerprint | None) -> _Snapshot:
    """Retry metadata and content reads together. Only a missing aggregate proves absence."""
    for attempt in range(1, SNAPSHOT_READ_ATTEMPTS + 1):
        try:
            try:
                (output / "subnet-scores.json").stat()
            except FileNotFoundError:
                return _Snapshot.ABSENT
            return _Snapshot.VERIFIED if _verify_snapshot(output, fingerprint) else _Snapshot.MISMATCH
        except OSError as exc:
            logger.warning("Could not read the published ranking: %s", exc)
            if attempt < SNAPSHOT_READ_ATTEMPTS:
                time.sleep(1)
    return _Snapshot.UNREADABLE


def _verify_snapshot(output: Path, fingerprint: IdentityFingerprint | None) -> bool:
    scores = verify_scores(output)
    if scores is None or fingerprint is None:
        return scores is not None
    if {row["netuid"] for row in scores["scores"]} != {row[0] for row in fingerprint}:
        return False
    try:
        for netuid, block, name, fields in fingerprint:
            discovery = dict(zip(GITHUB_DISCOVERY_FIELDS, fields, strict=True))
            record = SubnetIdentityRecord(netuid, block, name, **discovery)
            marker = output / "subnets" / str(netuid) / "identity-epoch.json"
            if json.loads(marker.read_text(encoding="utf-8")) != identity_epoch(record).to_dict():
                return False
    except (FileNotFoundError, ValueError):
        return False
    return True


class _Marker(Enum):
    ABSENT = auto()
    UNREADABLE = auto()
    PUBLISHING = auto()
    RECONCILING = auto()
    IDENTITY_CHANGED = auto()
    FAILED = auto()

    @property
    def needs_recovery(self) -> bool:
        return self in {_Marker.PUBLISHING, _Marker.RECONCILING, _Marker.UNREADABLE}


def _read_marker(output: Path) -> _Marker:
    """Read once per decision. An I/O error proves neither presence nor absence."""
    try:
        marker = json.loads((output / IDENTITY_RECONCILIATION_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _Marker.ABSENT
    except (OSError, ValueError) as exc:
        logger.warning("Could not read the identity reconciliation marker: %s", exc)
        return _Marker.UNREADABLE
    match marker:
        case {"status": "publishing"}:
            return _Marker.PUBLISHING
        case {"status": "in_progress"}:
            return _Marker.RECONCILING
        case {"status": "failed", "identity_changed": True}:
            return _Marker.IDENTITY_CHANGED
        case {"status": "failed"}:
            return _Marker.FAILED
        case _:
            return _Marker.UNREADABLE


def _stopped_without_ranking(output: Path) -> bool:
    """Tell a crawl that stopped before publishing a first or replacement ranking from an unused directory."""
    try:
        return (output / "crawl-report.json").exists() and not (output / "subnet-scores.json").exists()
    except OSError as exc:
        logger.warning("Could not check for an interrupted crawl: %s", exc)
        return True


def _run_crawl_with_identity_guard(
    log_dir: Path,
    baseline: IdentityFingerprint | None,
) -> tuple[int | None, IdentityFingerprint | None, bool]:
    """Run until attribution is stable, then fail closed after a bounded number of attempts.

    Return the exit code, the identities to compare later polls with, and whether
    a crawl is owed after a chain outage, killed crawl, interrupted publication or
    failed guard write. The exit code is None if the guard failed before any crawl ran.
    """
    before = baseline if baseline is not None else _fetch_live_identity_fingerprint_safely()
    exit_code = 1
    owed = False
    after = before
    output = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
    for attempt in range(1, MAX_IDENTITY_GUARD_RUNS + 1):
        mismatch = before is not None and _snapshot_state(output, before) is _Snapshot.MISMATCH
        if mismatch and not _write_identity_guard_failure("published population or identity changed"):
            return None if attempt == 1 else 1, before, True
        exit_code = run_crawl(log_dir)
        observed_after = _fetch_live_identity_fingerprint_safely()
        failed = exit_code not in COMPLETED_CRAWL_EXIT_CODES
        marker = _read_marker(output) if failed else _Marker.ABSENT
        killed = exit_code < 0  # By a signal, e.g. when the machine runs out of memory.
        owed = failed and (observed_after is None or marker.needs_recovery or killed)
        # An unreachable chain says nothing about a change. Fall back to the last
        # known identities, or to the snapshot's own bindings if there are none.
        known = observed_after if observed_after is not None else before
        snapshot = _snapshot_state(output, known)
        # The CLI can see a different attribution even when the two polls agree.
        detected = marker is _Marker.IDENTITY_CHANGED
        changed = detected or (
            observed_after is not None
            and (
                (before is not None and observed_after != before)
                or (not failed and snapshot is _Snapshot.MISMATCH)
            )
        )
        if not changed and snapshot is _Snapshot.UNREADABLE:
            # Do not retire the ranking or adopt an unverified baseline.
            # The next live poll must compare against the files again.
            return exit_code, None, owed
        if not changed and failed:
            if snapshot is _Snapshot.VERIFIED:
                logger.warning(
                    "Crawl failed. Retaining the verified snapshot: %s.",
                    "identities are unchanged" if observed_after is not None else "live identities are unavailable",
                )
                return exit_code, known, owed
            reason = f"guarded crawl exited with status {exit_code}"
            guarded = _write_identity_guard_failure(reason, level=logging.ERROR)
            return exit_code, known, owed or not guarded
        if not changed:
            # The crawl verified its own identities, which can be newer than the last
            # poll. Without a poll to settle it, compare the next one with the ranking.
            unsettled = observed_after is None and snapshot is _Snapshot.MISMATCH
            return exit_code, None if unsettled else known, owed
        after = known
        if attempt < MAX_IDENTITY_GUARD_RUNS:
            must_hide = detected or snapshot is _Snapshot.MISMATCH
            if must_hide and not _write_identity_guard_failure("subnet identity changed during crawl"):
                return 1, known, True
            logger.warning(
                "Subnet identity changed during crawl; starting immediate reconciliation crawl %d/%d",
                attempt + 1,
                MAX_IDENTITY_GUARD_RUNS,
            )
            before = known
            continue

        guarded = _write_identity_guard_failure(
            "subnet identity changed during every bounded reconciliation crawl", level=logging.ERROR
        )
        return 1, after, owed or not guarded
    return exit_code, after, owed


def _hide_replaced_ranking(fingerprint: IdentityFingerprint) -> None:
    """Try again to hide a ranking that no longer matches the last known identities.

    This is cheap, so it does not wait for the owed crawl, its backoff or the chain.
    """
    output = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
    if _read_marker(output) not in {_Marker.ABSENT, _Marker.UNREADABLE}:
        return
    if _snapshot_state(output, fingerprint) is _Snapshot.MISMATCH:
        _write_identity_guard_failure("published population or identity changed")


def _write_identity_guard_failure(reason: str, *, level: int = logging.WARNING) -> bool:
    """Confirm a guard is in place. The old ranking stays visible until then, so retry brief errors at once."""
    for attempt in range(1, GUARD_WRITE_ATTEMPTS + 1):
        try:
            _install_identity_guard(reason)
        except OSError as exc:
            if attempt == GUARD_WRITE_ATTEMPTS:
                logger.error("Could not confirm that scores are hidden (%s). Will retry: %s", reason, exc)
                return False
            time.sleep(1)
        else:
            break
    logger.log(level, "%s. Score publication is disabled until reconciliation.", reason)
    return True


def _install_identity_guard(reason: str) -> None:
    """Write the marker that hides scores, preserving the CLI's recovery information."""
    output_dir = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
    with output_writer(output_dir):
        marker = _read_marker(output_dir)
        if marker not in {_Marker.PUBLISHING, _Marker.RECONCILING}:
            # Install a missing guard even when lookup failed. Only replace a
            # known failure, e.g. to consume the CLI's identity change.
            write_json_atomic(
                output_dir / IDENTITY_RECONCILIATION_FILENAME,
                {
                    "status": "failed",
                    "detected_at": datetime.now(UTC).isoformat(),
                    "reason": reason,
                },
                if_absent=marker in {_Marker.ABSENT, _Marker.UNREADABLE},
            )


# ---------------------------------------------------------------------------
# Scheduler loop
# ---------------------------------------------------------------------------

class _OwedCrawl(NamedTuple):
    """A crawl to start at the first successful poll after delay seconds."""

    delay: int = 0
    backoff: int = OWED_CRAWL_BACKOFF_SECONDS  # The next delay if this early crawl fails as well.


def _next_owed_crawl(previous: _OwedCrawl | None, *, owed: bool, early: bool) -> _OwedCrawl | None:
    """Back off after early crawls, but always give a scheduled crawl one prompt retry.

    A long outage must not delay the recovery because of earlier failures. Keeping
    the backoff limits a flapping chain to one extra crawl per normal interval.
    """
    if not owed:
        return None
    if previous is None:
        return _OwedCrawl()
    if early:
        return _OwedCrawl(delay=previous.backoff, backoff=previous.backoff * 2)
    return previous._replace(delay=0)


def main() -> int:  # noqa: D401
    interval = _env_int("TAO_CRAWL_INTERVAL_SECONDS", 86400)
    identity_check_interval = _env_int(
        "TAO_CRAWL_IDENTITY_CHECK_SECONDS",
        DEFAULT_IDENTITY_CHECK_SECONDS,
    )
    log_dir = Path(_env("TAO_CRAWL_LOG_DIR", "/data/logs"))
    run_on_start = _env_bool("TAO_CRAWL_RUN_ON_START", True)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    if not os.environ.get("GITHUB_TOKEN"):
        logger.error("GITHUB_TOKEN environment variable is required")
        return 1

    if interval <= 0:
        logger.error("TAO_CRAWL_INTERVAL_SECONDS must be greater than 0")
        return 1
    if identity_check_interval < 0:
        logger.error("TAO_CRAWL_IDENTITY_CHECK_SECONDS must be 0 or greater")
        return 1

    logger.info(
        "tao-git-crawl scheduler starting — interval=%ds, identity_check_interval=%ds, run_on_start=%s",
        interval,
        identity_check_interval,
        run_on_start,
    )

    # Without an immediate crawl, the first poll must be compared with the published
    # ranking: a registration may have changed while the scheduler was stopped.
    identity_fingerprint = (
        _fetch_live_identity_fingerprint_safely() if identity_check_interval > 0 and run_on_start else None
    )

    # A previous process may have left its ranking hidden or missing.
    output = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
    interrupted = identity_check_interval > 0 and (
        _read_marker(output).needs_recovery or _stopped_without_ranking(output)
    )
    owed_crawl = _OwedCrawl() if interrupted else None
    if run_on_start:
        if identity_check_interval > 0:
            _, identity_fingerprint, owed = _run_crawl_with_identity_guard(log_dir, identity_fingerprint)
            owed_crawl = _next_owed_crawl(owed_crawl, owed=owed, early=False)
        else:
            run_crawl(log_dir)

    while True:
        next_run = datetime.now(UTC).timestamp() + interval
        logger.info("Next crawl scheduled by %s", datetime.fromtimestamp(next_run, tz=UTC).isoformat())
        early, observed_fingerprint = _wait_for_crawl_trigger(
            interval,
            identity_check_interval,
            identity_fingerprint,
            owed_crawl.delay if owed_crawl else None,
        )
        if identity_check_interval > 0:
            exit_code, identity_fingerprint, owed = _run_crawl_with_identity_guard(log_dir, observed_fingerprint)
            # Only crawls are expensive. Do not back off when none could start.
            owed_crawl = _next_owed_crawl(owed_crawl, owed=owed, early=early and exit_code is not None)
        else:
            run_crawl(log_dir)


# ---------------------------------------------------------------------------
# Docker healthcheck
# ---------------------------------------------------------------------------

def healthcheck() -> None:
    """Lightweight check used by docker-compose healthcheck.

    Verifies the scheduler module is importable and the output directory is writable.
    """
    output_dir = Path(_env("TAO_CRAWL_OUTPUT_DIR", "/data/output"))
    if not output_dir.exists():
        output_dir.mkdir(parents=True, exist_ok=True)
    test_file = output_dir / ".healthcheck"
    try:
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)
    except OSError as exc:
        print(f"HEALTHCHECK FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
    print("HEALTHCHECK OK")


if __name__ == "__main__":
    raise SystemExit(main())
