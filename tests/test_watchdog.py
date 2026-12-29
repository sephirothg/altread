"""Offline unit and integration tests for watchdog.py (zero live side effects)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import watchdog as wd


class _TrackingSleepPreventer(wd.SleepPreventer):
    """Test wrapper that records enable/disable calls alongside real Win32 API calls."""

    def __init__(self) -> None:
        super().__init__()
        self.enable_results: list[int] = []
        self.disable_results: list[int] = []

    def enable(self) -> int:
        res = super().enable()
        self.enable_results.append(res)
        return res

    def disable(self) -> int:
        res = super().disable()
        self.disable_results.append(res)
        return res


class TestWatchdog(unittest.TestCase):
    def test_sleep_preventer_enable_and_disable_return_nonzero(self) -> None:
        """Win32 SetThreadExecutionState enable/disable succeed with non-zero state and restore on exit."""
        sp = wd.SleepPreventer()
        self.assertFalse(sp.active)
        prev_on = sp.enable()
        self.assertGreater(prev_on, 0)
        self.assertTrue(sp.active)
        prev_off = sp.disable()
        self.assertGreater(prev_off, 0)
        self.assertFalse(sp.active)

        # Context manager always releases even if an exception occurs inside the block.
        with self.assertRaises(RuntimeError):
            with sp:
                self.assertTrue(sp.active)
                raise RuntimeError("simulated error")
        self.assertFalse(sp.active)

    def test_compute_backoff_schedule_10_20_40_60(self) -> None:
        """Default exponential backoff follows 10 -> 20 -> 40 -> 60 -> 60s."""
        delays = [wd.compute_backoff_seconds(i) for i in range(1, 7)]
        self.assertEqual(delays, [10.0, 20.0, 40.0, 60.0, 60.0, 60.0])

    def test_extract_python_script_path_handles_relative_flags_and_inline(self) -> None:
        cwd = r"C:\Users\Demo\altcoin_monitor"
        self.assertEqual(
            wd.extract_python_script_path(["python.exe", "main.py"], cwd),
            Path(cwd) / "main.py",
        )
        self.assertEqual(
            wd.extract_python_script_path(["python.exe", "-u", "-X", "utf8", "main.py", "--once"], cwd),
            Path(cwd) / "main.py",
        )
        self.assertIsNone(
            wd.extract_python_script_path(["python.exe", "-c", "print('main.py')"], cwd)
        )
        self.assertIsNone(
            wd.extract_python_script_path(["python.exe", "-m", "unittest"], cwd)
        )

    def test_crash_auto_restart_backoff_and_stable_reset_logged(self) -> None:
        """Simulated child crashes trigger escalating backoff, stable-run reset, and logs/watchdog.log entries."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_file = base / "runs.txt"
            target = base / "dummy_monitor.py"
            # Run 1: crash code 3 immediately (fail #1 -> backoff 0.1s)
            # Run 2: crash code 5 immediately (fail #2 -> backoff 0.2s)
            # Run 3: run stably for 0.85s (> stable_reset 0.70s), then crash code 7 (resets -> fail #1 -> backoff 0.1s)
            # Run 4: exit 0 cleanly (watchdog stops without further restart)
            target.write_text(
                "import pathlib, sys, time\n"
                "p = pathlib.Path('runs.txt')\n"
                "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "if n == 1:\n"
                "    sys.exit(3)\n"
                "elif n == 2:\n"
                "    sys.exit(5)\n"
                "elif n == 3:\n"
                "    time.sleep(0.85)\n"
                "    sys.exit(7)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            sleep_tracker = _TrackingSleepPreventer()
            cfg = wd.WatchdogConfig(
                base_dir=base,
                target_script=target,
                initial_backoff_seconds=0.1,
                max_backoff_seconds=0.3,
                stable_reset_seconds=0.7,
                prevent_sleep=True,
            )
            logger = wd.WatchdogLogger(cfg.resolved_log_path, echo=False)
            watchdog = wd.MonitorWatchdog(
                cfg,
                sleep_preventer=sleep_tracker,
                logger=logger,
                install_signal_handlers=False,
            )

            rc = watchdog.run()
            self.assertEqual(rc, wd.EXIT_OK)
            self.assertEqual(int(state_file.read_text().strip()), 4)
            # Anti-sleep enabled once and cleanly disabled in finally.
            self.assertEqual(len(sleep_tracker.enable_results), 1)
            self.assertEqual(len(sleep_tracker.disable_results), 1)
            self.assertFalse(sleep_tracker.active)
            # Lockfile removed on exit.
            self.assertFalse(cfg.resolved_lock_path.exists())

            # Verify logs/watchdog.log captured exit codes, backoff escalation, and reset.
            log_text = cfg.resolved_log_path.read_text(encoding="utf-8")
            self.assertIn("exit_code=3", log_text)
            self.assertIn("exit_code=5", log_text)
            self.assertIn("exit_code=7", log_text)
            self.assertIn("连续异常=1 次 | 将在 0.1s 后自动重启", log_text)
            self.assertIn("连续异常=2 次 | 将在 0.2s 后自动重启", log_text)
            self.assertIn("退避计数已重置", log_text)
            self.assertIn("将在 0.1s 后自动重启", log_text.split("退避计数已重置", 1)[1])
            self.assertIn("防休眠已释放", log_text)

    def test_graceful_stop_signal_terminates_child_without_restart(self) -> None:
        """Requesting stop terminates child gracefully, does not restart, and releases lock/sleep."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "long_runner.py"
            target.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

            sleep_tracker = _TrackingSleepPreventer()
            cfg = wd.WatchdogConfig(
                base_dir=base,
                target_script=target,
                initial_backoff_seconds=0.05,
                graceful_shutdown_timeout_seconds=3.0,
            )
            logger = wd.WatchdogLogger(cfg.resolved_log_path, echo=False)
            watchdog = wd.MonitorWatchdog(
                cfg,
                sleep_preventer=sleep_tracker,
                logger=logger,
                install_signal_handlers=False,
            )

            def _stop_soon() -> None:
                time.sleep(0.4)
                watchdog.request_stop("unit-test")

            stopper = threading.Thread(target=_stop_soon, daemon=True)
            stopper.start()
            rc = watchdog.run()
            stopper.join(timeout=5.0)

            self.assertEqual(rc, wd.EXIT_OK)
            self.assertFalse(cfg.resolved_lock_path.exists())
            self.assertEqual(len(sleep_tracker.disable_results), 1)
            log_text = cfg.resolved_log_path.read_text(encoding="utf-8")
            self.assertIn("用户主动退出", log_text)

    def test_duplicate_launch_blocked_without_killing_existing_legacy_process(self) -> None:
        """A running same-dir script without a lockfile blocks duplicate start and stays alive."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "main.py"
            target.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

            # Launch a standalone target process directly (no lockfile, mimicking legacy .bat launch).
            existing_proc = subprocess.Popen([sys.executable, "main.py"], cwd=str(base))
            try:
                time.sleep(0.3)
                self.assertIsNone(existing_proc.poll())

                cfg = wd.WatchdogConfig(
                    base_dir=base,
                    target_script=target,
                    wait_existing_seconds=0.0,
                )
                logger = wd.WatchdogLogger(cfg.resolved_log_path, echo=False)
                watchdog = wd.MonitorWatchdog(
                    cfg,
                    logger=logger,
                    install_signal_handlers=False,
                )
                rc = watchdog.run()
                self.assertEqual(rc, wd.EXIT_ALREADY_RUNNING)
                # Critical safety invariant: existing process MUST still be alive!
                self.assertIsNone(existing_proc.poll())
                log_text = cfg.resolved_log_path.read_text(encoding="utf-8")
                self.assertIn(f"PID={existing_proc.pid}", log_text)
                self.assertFalse(cfg.resolved_lock_path.exists())
            finally:
                existing_proc.terminate()
                try:
                    existing_proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    existing_proc.kill()

    def test_duplicate_launch_blocked_via_lockfile_and_isolated_across_dirs(self) -> None:
        """Duplicate start in same dir is blocked by lockfile; a different dir starts cleanly."""
        with tempfile.TemporaryDirectory() as tmp_a, tempfile.TemporaryDirectory() as tmp_b:
            dir_a = Path(tmp_a)
            dir_b = Path(tmp_b)
            target_a = dir_a / "main.py"
            target_b = dir_b / "main.py"
            target_a.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            target_b.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

            watchdog_script = Path(wd.__file__).resolve()
            proc_wd = subprocess.Popen(
                [
                    sys.executable,
                    str(watchdog_script),
                    "--base-dir",
                    str(dir_a),
                    "--target",
                    "main.py",
                    "--no-prevent-sleep",
                ],
                cwd=str(dir_a),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                lock_a = dir_a / "data" / "monitor_watchdog.lock"
                deadline = time.monotonic() + 5.0
                while not lock_a.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(lock_a.exists(), "First watchdog did not create lockfile")

                # Duplicate launch in dir_a must be rejected with EXIT_ALREADY_RUNNING without killing proc_wd.
                cfg_dup = wd.WatchdogConfig(
                    base_dir=dir_a,
                    target_script=target_a,
                    prevent_sleep=False,
                    wait_existing_seconds=0.0,
                )
                dup_wd = wd.MonitorWatchdog(
                    cfg_dup,
                    logger=wd.WatchdogLogger(cfg_dup.resolved_log_path, echo=False),
                    install_signal_handlers=False,
                )
                self.assertEqual(dup_wd.run(), wd.EXIT_ALREADY_RUNNING)
                self.assertIsNone(proc_wd.poll())

                # Launch in separate directory dir_b must NOT collide with dir_a!
                cfg_b = wd.WatchdogConfig(base_dir=dir_b, target_script=target_b, prevent_sleep=False)
                other_wd = wd.MonitorWatchdog(
                    cfg_b,
                    logger=wd.WatchdogLogger(cfg_b.resolved_log_path, echo=False),
                    install_signal_handlers=False,
                )
                self.assertEqual(other_wd.run(), wd.EXIT_OK)
            finally:
                pids_to_kill: set[int] = set()
                if lock_a.exists():
                    try:
                        cpid = json.loads(lock_a.read_text(encoding="utf-8")).get("child_pid")
                        if isinstance(cpid, int) and cpid > 0:
                            pids_to_kill.add(cpid)
                    except (OSError, json.JSONDecodeError):
                        pass
                for inst in wd.scan_running_same_dir_instances(dir_a, target_a):
                    if inst.pid > 0 and inst.pid != os.getpid():
                        pids_to_kill.add(inst.pid)
                proc_wd.terminate()
                try:
                    proc_wd.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc_wd.kill()
                    proc_wd.wait(timeout=5.0)
                # Re-scan once after watchdog exits in case child spawned right before terminate
                for inst in wd.scan_running_same_dir_instances(dir_a, target_a):
                    if inst.pid > 0 and inst.pid != os.getpid():
                        pids_to_kill.add(inst.pid)
                for pid in list(pids_to_kill):
                    if wd.is_pid_alive(pid):
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
                deadline_kill = time.monotonic() + 5.0
                while any(wd.is_pid_alive(pid) for pid in pids_to_kill) and time.monotonic() < deadline_kill:
                    time.sleep(0.05)
                time.sleep(0.2)

    def test_stale_zombie_lockfile_is_detected_and_cleaned(self) -> None:
        """Stale lockfiles from dead or PID-recycled processes are automatically cleared."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "main.py"
            target.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            lock_path = base / "data" / "monitor_watchdog.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)

            # Case 1: Dead PID in lockfile.
            lock_path.write_text(
                json.dumps(
                    {
                        "watchdog_pid": 999999,
                        "watchdog_creation_time": 12345,
                        "child_pid": 999998,
                        "child_creation_time": 12346,
                    }
                ),
                encoding="utf-8",
            )
            guard = wd.InstanceGuard(
                base_dir=base,
                target_script=target,
                lock_path=lock_path,
                pid_alive_fn=lambda pid: False,
                process_scanner_fn=lambda *a, **kw: [],
            )
            acquired, conflict, stale_note = guard.acquire()
            self.assertTrue(acquired)
            self.assertIsNone(conflict)
            self.assertIsNotNone(stale_note)
            self.assertIn("999999", stale_note or "")
            guard.release()

            # Case 2: Recycled PID (alive, but creation_time mismatches recorded timestamp).
            lock_path.write_text(
                json.dumps(
                    {
                        "watchdog_pid": 4242,
                        "watchdog_creation_time": 11111111,
                        "child_pid": None,
                        "child_creation_time": None,
                    }
                ),
                encoding="utf-8",
            )
            guard2 = wd.InstanceGuard(
                base_dir=base,
                target_script=target,
                lock_path=lock_path,
                pid_alive_fn=lambda pid: pid == 4242,
                creation_time_fn=lambda pid: 99999999 if pid == 4242 else 55555555,
                process_scanner_fn=lambda *a, **kw: [],
            )
            acquired2, conflict2, stale_note2 = guard2.acquire()
            self.assertTrue(acquired2)
            self.assertIsNone(conflict2)
            self.assertIsNotNone(stale_note2)
            guard2.release()

    def test_check_only_cli_reports_status_without_creating_files(self) -> None:
        """--check-only performs a pure read-only check without creating lock or log files."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "main.py"
            target.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

            rc_clear = wd.main(["--base-dir", str(base), "--target", "main.py", "--check-only"])
            self.assertEqual(rc_clear, wd.EXIT_OK)
            self.assertFalse((base / "data" / "monitor_watchdog.lock").exists())
            self.assertFalse((base / "logs" / "watchdog.log").exists())

            proc = subprocess.Popen([sys.executable, "main.py"], cwd=str(base))
            try:
                time.sleep(0.3)
                rc_busy = wd.main(["--base-dir", str(base), "--target", "main.py", "--check-only"])
                self.assertEqual(rc_busy, wd.EXIT_ALREADY_RUNNING)
                self.assertIsNone(proc.poll())
                self.assertFalse((base / "data" / "monitor_watchdog.lock").exists())
                self.assertFalse((base / "logs" / "watchdog.log").exists())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def test_quick_restart_waits_for_exiting_old_instance_and_starts(self) -> None:
        """If an existing same-dir instance exits during wait_existing_seconds, watchdog starts cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ran_marker = base / "started_new.txt"
            old_script = base / "main.py"
            # Existing process runs for ~0.45s and exits cleanly; new run writes marker and exits 0.
            old_script.write_text(
                "import pathlib, sys, time\n"
                "if '--new-run' in sys.argv:\n"
                "    pathlib.Path('started_new.txt').write_text('ok', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "time.sleep(0.45)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            old_proc = subprocess.Popen([sys.executable, "main.py"], cwd=str(base))
            try:
                time.sleep(0.15)
                self.assertIsNone(old_proc.poll())

                cfg = wd.WatchdogConfig(
                    base_dir=base,
                    target_script=old_script,
                    target_args=("--new-run",),
                    wait_existing_seconds=2.5,
                    wait_poll_interval_seconds=0.1,
                    prevent_sleep=False,
                )
                logger = wd.WatchdogLogger(cfg.resolved_log_path, echo=False)
                watchdog = wd.MonitorWatchdog(cfg, logger=logger, install_signal_handlers=False)
                rc = watchdog.run()
                self.assertEqual(rc, wd.EXIT_OK)
                self.assertTrue(ran_marker.exists())
                log_text = cfg.resolved_log_path.read_text(encoding="utf-8")
                self.assertIn("继续正常拉起新监控", log_text)
            finally:
                if old_proc.poll() is None:
                    old_proc.terminate()
                    old_proc.wait(timeout=5.0)

    def test_quick_restart_rejects_after_wait_timeout_when_old_instance_persists(self) -> None:
        """If an existing same-dir instance stays alive beyond wait_existing_seconds, reject with exit code 2."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "main.py"
            target.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

            old_proc = subprocess.Popen([sys.executable, "main.py"], cwd=str(base))
            try:
                time.sleep(0.25)
                self.assertIsNone(old_proc.poll())

                cfg = wd.WatchdogConfig(
                    base_dir=base,
                    target_script=target,
                    wait_existing_seconds=0.5,
                    wait_poll_interval_seconds=0.1,
                    prevent_sleep=False,
                )
                logger = wd.WatchdogLogger(cfg.resolved_log_path, echo=False)
                watchdog = wd.MonitorWatchdog(cfg, logger=logger, install_signal_handlers=False)
                t0 = time.monotonic()
                rc = watchdog.run()
                elapsed = time.monotonic() - t0

                self.assertEqual(rc, wd.EXIT_ALREADY_RUNNING)
                self.assertGreaterEqual(elapsed, 0.45)
                self.assertIsNone(old_proc.poll())
                log_text = cfg.resolved_log_path.read_text(encoding="utf-8")
                self.assertIn("确认旧实例是否正在退出", log_text)
                self.assertIn("拒绝重复启动", log_text)
            finally:
                old_proc.terminate()
                try:
                    old_proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    old_proc.kill()


if __name__ == "__main__":
    unittest.main()
