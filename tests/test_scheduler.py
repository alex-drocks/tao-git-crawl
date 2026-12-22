import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tao_git_crawl.cli import EXIT_SUBNET_FAILURES
from tao_git_crawl.models import SubnetIdentityRecord
from tao_git_crawl.scheduler import (
    _identity_fingerprint,
    _run_crawl_with_identity_guard,
    _wait_for_crawl_trigger,
    build_crawl_command,
    healthcheck,
    run_crawl,
)


class TestBuildCrawlCommand:
    def test_default_args(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_REGISTRY_URL", raising=False)
        monkeypatch.delenv("TAO_CRAWL_REGISTRY", raising=False)
        monkeypatch.delenv("TAO_CRAWL_CONFIG", raising=False)
        monkeypatch.delenv("TAO_CRAWL_INCREMENTAL", raising=False)
        monkeypatch.delenv("TAO_CRAWL_SINCE", raising=False)
        monkeypatch.delenv("TAO_CRAWL_WINDOW_DAYS", raising=False)
        monkeypatch.setattr("tao_git_crawl.scheduler._today_utc", lambda: date(2026, 5, 23))

        cmd = build_crawl_command()

        # sys.executable may be a full path in a venv
        assert cmd[1:4] == ["-m", "tao_git_crawl.cli", "crawl"]
        assert cmd[0].endswith("python") or cmd[0].endswith("python3")
        assert "--verify-identities" in cmd
        assert "--network" in cmd
        assert "finney" in cmd
        assert "--output-dir" in cmd
        assert "/data/output" in cmd
        assert "--cache-dir" in cmd
        assert "/data/cache" in cmd
        assert "--state-db" not in cmd
        assert "--workers" in cmd
        assert "4" in cmd
        assert "--since" in cmd
        assert "2025-05-23" in cmd
        assert "--commit-changes-filtration-level" in cmd
        assert "source_like" in cmd

    def test_window_days_controls_default_since_date(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_SINCE", raising=False)
        monkeypatch.setenv("TAO_CRAWL_WINDOW_DAYS", "90")
        monkeypatch.setattr("tao_git_crawl.scheduler._today_utc", lambda: date(2026, 5, 23))

        cmd = build_crawl_command()

        idx = cmd.index("--since")
        assert cmd[idx + 1] == "2026-02-22"

    def test_empty_window_days_uses_default_since_date(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_SINCE", raising=False)
        monkeypatch.setenv("TAO_CRAWL_WINDOW_DAYS", "")
        monkeypatch.setattr("tao_git_crawl.scheduler._today_utc", lambda: date(2026, 5, 23))

        cmd = build_crawl_command()

        idx = cmd.index("--since")
        assert cmd[idx + 1] == "2025-05-23"

    def test_explicit_since_overrides_rolling_window(self, monkeypatch):
        monkeypatch.setenv("TAO_CRAWL_SINCE", "2024-01-15")
        monkeypatch.setenv("TAO_CRAWL_WINDOW_DAYS", "90")
        monkeypatch.setattr("tao_git_crawl.scheduler._today_utc", lambda: date(2026, 5, 23))

        cmd = build_crawl_command()

        idx = cmd.index("--since")
        assert cmd[idx + 1] == "2024-01-15"

    def test_incremental_mode_explicitly_enables_state_db(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_REGISTRY_URL", raising=False)
        monkeypatch.delenv("TAO_CRAWL_REGISTRY", raising=False)
        monkeypatch.delenv("TAO_CRAWL_CONFIG", raising=False)
        monkeypatch.setenv("TAO_CRAWL_INCREMENTAL", "true")
        monkeypatch.setenv("TAO_CRAWL_STATE_DB", "/data/state/custom.sqlite")

        cmd = build_crawl_command()

        assert "--state-db" in cmd
        idx = cmd.index("--state-db")
        assert cmd[idx + 1] == "/data/state/custom.sqlite"

    def test_registry_url_appended(self, monkeypatch):
        monkeypatch.setenv("TAO_CRAWL_REGISTRY_URL", "https://example.com/registry.json")
        monkeypatch.delenv("TAO_CRAWL_REGISTRY", raising=False)
        monkeypatch.delenv("TAO_CRAWL_CONFIG", raising=False)

        cmd = build_crawl_command()

        assert "--registry-url" in cmd
        idx = cmd.index("--registry-url")
        assert cmd[idx + 1] == "https://example.com/registry.json"

    def test_registry_file_appended(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_REGISTRY_URL", raising=False)
        monkeypatch.setenv("TAO_CRAWL_REGISTRY", "/data/registry.json")
        monkeypatch.delenv("TAO_CRAWL_CONFIG", raising=False)

        cmd = build_crawl_command()

        assert "--registry" in cmd
        idx = cmd.index("--registry")
        assert cmd[idx + 1] == "/data/registry.json"

    def test_config_file_appended(self, monkeypatch):
        monkeypatch.delenv("TAO_CRAWL_REGISTRY_URL", raising=False)
        monkeypatch.delenv("TAO_CRAWL_REGISTRY", raising=False)
        monkeypatch.setenv("TAO_CRAWL_CONFIG", "/data/config.py")

        cmd = build_crawl_command()

        assert "--config" in cmd
        idx = cmd.index("--config")
        assert cmd[idx + 1] == "/data/config.py"

    def test_all_optional_env_vars_together(self, monkeypatch):
        monkeypatch.setenv("TAO_CRAWL_REGISTRY_URL", "https://example.com/registry.json")
        monkeypatch.setenv("TAO_CRAWL_REGISTRY", "/data/registry.json")
        monkeypatch.setenv("TAO_CRAWL_CONFIG", "/data/config.py")

        cmd = build_crawl_command()

        assert "--registry-url" in cmd
        assert "--registry" in cmd
        assert "--config" in cmd


class TestRunCrawl:
    def test_successful_run(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        calls = []

        def fake_run(cmd, stdout, stderr):
            calls.append(cmd)
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(subprocess, "run", fake_run)

        exit_code = run_crawl(log_dir)

        assert exit_code == 0
        assert len(calls) == 1
        assert calls[0][1:4] == ["-m", "tao_git_crawl.cli", "crawl"]
        assert log_dir.exists()
        log_files = list(log_dir.glob("crawl_*.log"))
        assert len(log_files) == 1

    def test_failed_run(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"

        def fake_run(cmd, stdout, stderr):
            return SimpleNamespace(returncode=1)

        monkeypatch.setattr(subprocess, "run", fake_run)

        exit_code = run_crawl(log_dir)

        assert exit_code == 1

    @pytest.mark.parametrize("fault", ["directory", "header"])
    def test_unwritable_log_does_not_stop_the_crawl(self, tmp_path, monkeypatch, capfd, caplog, fault):
        def disk_full(*args, **kwargs):
            raise OSError("no space left on device")

        monkeypatch.setattr(Path, {"directory": "mkdir", "header": "write_text"}[fault], disk_full)
        script = "import sys; print('output'); print('error', file=sys.stderr); sys.exit(3)"
        monkeypatch.setattr("tao_git_crawl.scheduler.build_crawl_command", lambda: [sys.executable, "-c", script])

        assert run_crawl(tmp_path / "logs") == 3
        assert sorted(capfd.readouterr().out.split()) == ["error", "output"]
        assert "no space left on device" in caplog.text

    def test_log_filling_the_disk_keeps_the_exit_code(self, tmp_path, monkeypatch):
        class FullLog:
            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                raise OSError("no space left on device")

            def write(self, text):
                raise OSError("no space left on device")

        monkeypatch.setattr("tao_git_crawl.scheduler._open_crawl_log", lambda *args: FullLog())
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
        assert run_crawl(tmp_path) == 0

    def test_crawl_that_cannot_start_counts_as_failed(self, tmp_path, monkeypatch):
        def out_of_memory(*args, **kwargs):
            raise OSError("cannot allocate memory")

        monkeypatch.setattr(subprocess, "run", out_of_memory)
        assert run_crawl(tmp_path) == 1


class TestIdentityChangeDetection:
    def test_identity_fingerprint_tracks_name_and_github_discovery_fields(self):
        baseline = _identity_fingerprint(
            [
                SubnetIdentityRecord(
                    netuid=80,
                    registered_at=6000000,
                    subnet_name="Old",
                    github_repo="opentensor/subtensor",
                )
            ]
        )
        replacement = _identity_fingerprint(
            [
                SubnetIdentityRecord(
                    netuid=80,
                    registered_at=7000000,
                    subnet_name="OpenRoboto",
                    github_repo="openroboto-ai/openroboto-subnet",
                )
            ]
        )

        assert baseline != replacement

    def test_identity_fingerprint_tracks_registration_epoch_even_when_metadata_is_reused(self):
        baseline = _identity_fingerprint(
            [SubnetIdentityRecord(netuid=80, registered_at=6000000, subnet_name="Same")]
        )
        replacement = _identity_fingerprint(
            [SubnetIdentityRecord(netuid=80, registered_at=7000000, subnet_name="Same")]
        )

        assert baseline != replacement

    def test_wait_returns_early_when_live_identity_changes(self, monkeypatch):
        baseline = ((80, 6000000, "Old", ("opentensor/subtensor", "", "", "", "")),)
        replacement = ((80, 7000000, "OpenRoboto", ("openroboto-ai/openroboto-subnet", "", "", "", "")),)
        clock = {"value": 0.0}

        monkeypatch.setattr("tao_git_crawl.scheduler.time.monotonic", lambda: clock["value"])
        monkeypatch.setattr(
            "tao_git_crawl.scheduler.time.sleep",
            lambda seconds: clock.__setitem__("value", clock["value"] + seconds),
        )
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: replacement,
        )

        changed, observed = _wait_for_crawl_trigger(86400, 900, baseline)

        assert changed is True
        assert observed == replacement
        assert clock["value"] == 900

    def test_crawl_repeats_once_when_identity_changes_during_run(self, monkeypatch, tmp_path):
        baseline = ((80, 6000000, "Old", ("opentensor/subtensor", "", "", "", "")),)
        replacement = ((80, 7000000, "OpenRoboto", ("openroboto-ai/openroboto-subnet", "", "", "", "")),)
        crawl_calls = []
        fingerprints = iter([replacement, replacement])

        monkeypatch.setattr(
            "tao_git_crawl.scheduler.run_crawl",
            lambda log_dir: crawl_calls.append(log_dir) or 0,
        )
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: next(fingerprints),
        )

        exit_code, observed, owed = _run_crawl_with_identity_guard(tmp_path, baseline)

        assert exit_code == 0 and not owed
        assert crawl_calls == [tmp_path, tmp_path]
        assert observed == replacement

    def test_repeated_identity_churn_fails_closed_after_bounded_reconciliation(
        self,
        monkeypatch,
        tmp_path,
    ):
        baseline = ((80, 6000000, "Old", ("old/repo", "", "", "", "")),)
        replacement_1 = ((80, 7000000, "New 1", ("new/repo-1", "", "", "", "")),)
        replacement_2 = ((80, 7000000, "New 2", ("new/repo-2", "", "", "", "")),)
        replacement_3 = ((80, 7000000, "New 3", ("new/repo-3", "", "", "", "")),)
        crawl_calls = []
        fingerprints = iter([replacement_1, replacement_2, replacement_3])
        output_dir = tmp_path / "output"
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output_dir))
        monkeypatch.setattr(
            "tao_git_crawl.scheduler.run_crawl",
            lambda log_dir: crawl_calls.append(log_dir) or 0,
        )
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: next(fingerprints),
        )

        exit_code, observed, owed = _run_crawl_with_identity_guard(tmp_path, baseline)

        assert exit_code == 1 and not owed
        assert observed == replacement_3
        assert crawl_calls == [tmp_path, tmp_path, tmp_path]
        sentinel = json.loads(
            (output_dir / "identity-reconciliation.json").read_text(encoding="utf-8")
        )
        assert sentinel["status"] == "failed"
        assert "changed during every bounded reconciliation crawl" in sentinel["reason"]

    @pytest.mark.parametrize("failed_exit_code", [1, 2])
    def test_failed_guarded_crawl_fails_closed_when_identity_is_stable(
        self,
        monkeypatch,
        tmp_path,
        failed_exit_code,
    ):
        fingerprint = ((80, 7000000, "Current", ("acme/current", "", "", "", "")),)
        output_dir = tmp_path / "output"
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output_dir))
        monkeypatch.setattr("tao_git_crawl.scheduler.run_crawl", lambda log_dir: failed_exit_code)
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: fingerprint,
        )

        exit_code, observed, owed = _run_crawl_with_identity_guard(tmp_path, fingerprint)

        assert exit_code == failed_exit_code and not owed
        assert observed == fingerprint
        sentinel = json.loads(
            (output_dir / "identity-reconciliation.json").read_text(encoding="utf-8")
        )
        assert sentinel["status"] == "failed"
        assert f"guarded crawl exited with status {failed_exit_code}" in sentinel["reason"]

    def test_per_subnet_failures_do_not_force_a_fatal_guard_sentinel(self, monkeypatch, tmp_path):
        fingerprint = ((80, 7000000, "Current", ("acme/current", "", "", "", "")),)
        output_dir = tmp_path / "output"
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output_dir))
        crawl_calls = []
        monkeypatch.setattr(
            "tao_git_crawl.scheduler.run_crawl",
            lambda log_dir: crawl_calls.append(log_dir) or EXIT_SUBNET_FAILURES,
        )
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: fingerprint,
        )

        exit_code, observed, owed = _run_crawl_with_identity_guard(tmp_path, fingerprint)

        assert exit_code == EXIT_SUBNET_FAILURES and not owed
        assert observed == fingerprint
        assert crawl_calls == [tmp_path]
        assert not (output_dir / "identity-reconciliation.json").exists()

    def test_per_subnet_failures_still_rerun_when_identity_changes_during_crawl(self, monkeypatch, tmp_path):
        baseline = ((80, 6000000, "Old", ("old/repo", "", "", "", "")),)
        replacement = ((80, 7000000, "New", ("new/repo", "", "", "", "")),)
        output_dir = tmp_path / "output"
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output_dir))
        exit_codes = iter([EXIT_SUBNET_FAILURES, 0])
        fingerprints = iter([replacement, replacement])
        monkeypatch.setattr("tao_git_crawl.scheduler.run_crawl", lambda log_dir: next(exit_codes))
        monkeypatch.setattr(
            "tao_git_crawl.scheduler._fetch_live_identity_fingerprint_safely",
            lambda: next(fingerprints),
        )

        exit_code, observed, owed = _run_crawl_with_identity_guard(tmp_path, baseline)

        assert exit_code == 0 and not owed
        assert observed == replacement
        assert not (output_dir / "identity-reconciliation.json").exists()


class TestHealthcheck:
    def test_passes_when_writable(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(tmp_path / "output"))
        healthcheck()
        captured = capsys.readouterr()
        assert "HEALTHCHECK OK" in captured.out

    def test_fails_when_not_writable(self, tmp_path, monkeypatch, capsys):
        if os.getuid() == 0:
            pytest.skip("running as root; read-only restrictions are bypassed")

        output_dir = tmp_path / "output"
        output_dir.mkdir()
        output_dir.chmod(0o555)  # read-only
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(output_dir))

        with pytest.raises(SystemExit) as exc_info:
            healthcheck()

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "HEALTHCHECK FAIL" in captured.err

        output_dir.chmod(0o755)


class TestSchedulerMain:
    def test_exits_without_github_token(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", "false")

        from tao_git_crawl.scheduler import main

        exit_code = main()
        assert exit_code == 1

    def test_single_run_when_run_on_start_true(self, monkeypatch, tmp_path):
        monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
        monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", "true")
        monkeypatch.setenv("TAO_CRAWL_INTERVAL_SECONDS", "86400")
        monkeypatch.setenv("TAO_CRAWL_IDENTITY_CHECK_SECONDS", "0")
        monkeypatch.setenv("TAO_CRAWL_LOG_DIR", str(tmp_path / "logs"))

        calls = []

        def fake_run_crawl(log_dir):
            calls.append(log_dir)
            return 0

        def fake_sleep(seconds):
            raise KeyboardInterrupt("stop the loop")

        monkeypatch.setattr("tao_git_crawl.scheduler.run_crawl", fake_run_crawl)
        monkeypatch.setattr("tao_git_crawl.scheduler.time.sleep", fake_sleep)

        from tao_git_crawl.scheduler import main

        with pytest.raises(KeyboardInterrupt):
            main()

        assert len(calls) == 1

    def test_no_run_when_run_on_start_false(self, monkeypatch, tmp_path):
        monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
        monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", "false")
        monkeypatch.setenv("TAO_CRAWL_INTERVAL_SECONDS", "10")
        monkeypatch.setenv("TAO_CRAWL_IDENTITY_CHECK_SECONDS", "0")
        monkeypatch.setenv("TAO_CRAWL_LOG_DIR", str(tmp_path / "logs"))

        calls = []

        def fake_run_crawl(log_dir):
            calls.append(log_dir)
            return 0

        def fake_sleep(seconds):
            raise KeyboardInterrupt("stop the loop")

        monkeypatch.setattr("tao_git_crawl.scheduler.run_crawl", fake_run_crawl)
        monkeypatch.setattr("tao_git_crawl.scheduler.time.sleep", fake_sleep)

        from tao_git_crawl.scheduler import main

        with pytest.raises(KeyboardInterrupt):
            main()

        assert len(calls) == 0

    @pytest.mark.parametrize(
        ("crawls", "identity_check", "expected_gaps"),
        [
            # A chain that fails during every crawl but answers in between must not cause a crawl per poll.
            pytest.param(
                # Then each scheduled crawl gets one prompt retry.
                [(1, False)] * 13,
                900,
                [900, 1800, 3600, 7200, 14400, 28800, 57600, 86400, 900, 86400, 900, 86400],
                id="flapping_chain_backs_off",
            ),
            pytest.param(
                [(1, False)] * 3 + [(0, True)] + [(1, False)] * 2,
                900,
                [900, 1800, 3600, 86400, 900],
                id="success_resets_the_backoff",
            ),
            pytest.param([(1, False)] * 4, 10, [10, 1800, 3600], id="fast_polling_does_not_shorten_the_backoff"),
            pytest.param([(1, True)] * 3, 900, [86400, 86400], id="failure_with_reachable_chain"),
            pytest.param([(0, False)] * 3, 900, [86400, 86400], id="success_before_an_outage"),
            pytest.param([(1, False)] * 3, 0, [86400, 86400], id="polling_disabled"),
        ],
    )
    def test_time_between_crawls(self, monkeypatch, tmp_path, crawls, identity_check, expected_gaps):
        gaps = self._gaps(monkeypatch, tmp_path, crawls, identity_check, lambda elapsed: True)
        assert gaps == expected_gaps

    def test_scheduled_crawls_during_a_long_outage_do_not_delay_the_recovery(self, monkeypatch, tmp_path):
        # The chain stays down for more than three days, then returns an hour after the last scheduled crawl.
        gaps = self._gaps(
            monkeypatch, tmp_path, [(1, False)] * 4 + [(0, True)], 900, lambda elapsed: elapsed >= 3 * 86400 + 3600
        )
        assert gaps == [86400, 86400, 86400, 3600]

    @pytest.mark.parametrize("early_gaps", [[900, 1800], [900, 1800, 3600, 7200, 14400, 28800, 57600]])
    def test_earlier_backoff_does_not_delay_the_recovery_from_a_long_outage(self, monkeypatch, tmp_path, early_gaps):
        # Early crawls fail first. The chain then goes down until just after the next scheduled crawl.
        last_early = sum(early_gaps)
        gaps = self._gaps(
            monkeypatch,
            tmp_path,
            [(1, False)] * (len(early_gaps) + 2) + [(0, True)],
            900,
            lambda elapsed: elapsed <= last_early or elapsed > last_early + 86400,
        )
        assert gaps == [*early_gaps, 86400, 900]

    def test_poll_at_the_deadline_starts_a_scheduled_crawl(self, monkeypatch, tmp_path, caplog):
        gaps = self._gaps(
            monkeypatch, tmp_path, [(1, False)] * 2 + [(0, True)], 900, lambda elapsed: elapsed >= 86400
        )
        # A scheduled crawl does not use up the prompt retry.
        assert gaps == [86400, 900]
        assert caplog.text.count("before the normal interval") == 1

    @staticmethod
    def _gaps(monkeypatch, tmp_path, crawls, identity_check, reachable_while_idle):
        """Run main with (exit code, chain reachable right after) per crawl. Return the idle time between crawls."""
        from tao_git_crawl import scheduler

        fingerprint = ((80, 7000000, "Current", ("acme/current", "", "", "", "")),)
        clock, starts = [0], []
        just_crawled = [False]

        def sleep(seconds):
            just_crawled[0] = False
            clock[0] += seconds

        def fetch():
            up = crawls[len(starts) - 1][1] if just_crawled[0] else reachable_while_idle(clock[0])
            if not up:
                raise ConnectionError("rpc down")
            return fingerprint

        def crawl(log_dir):
            starts.append(clock[0])
            just_crawled[0] = True
            if len(starts) == len(crawls):
                raise KeyboardInterrupt("stop the loop")
            return crawls[len(starts) - 1][0]

        monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
        monkeypatch.setenv("TAO_CRAWL_RUN_ON_START", "true")
        monkeypatch.setenv("TAO_CRAWL_INTERVAL_SECONDS", "86400")
        monkeypatch.setenv("TAO_CRAWL_IDENTITY_CHECK_SECONDS", str(identity_check))
        monkeypatch.setenv("TAO_CRAWL_OUTPUT_DIR", str(tmp_path / "output"))
        monkeypatch.setenv("TAO_CRAWL_LOG_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(scheduler.time, "sleep", sleep)
        monkeypatch.setattr(scheduler, "_fetch_live_identity_fingerprint", fetch)
        monkeypatch.setattr(scheduler, "run_crawl", crawl)
        with pytest.raises(KeyboardInterrupt):
            scheduler.main()
        return [after - before for before, after in zip(starts, starts[1:], strict=False)]
