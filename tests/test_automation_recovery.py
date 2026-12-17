# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

from adrive import transfer
from scripts import cron_manager as cron
from scripts import provision_device as provision
from scripts import qira_setup
from scripts import run_qira_benchmark as benchmark
from scripts import sync_android_builds as android
from scripts import sync_helios_apk as helios


LOG = logging.getLogger("test.automation")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.addCleanup(self.close_test_logs)

    @staticmethod
    def close_test_logs():
        for name in ("helios_apk_sync", "run_qira_benchmark", "provision_device", "android_build_sync"):
            logger = logging.getLogger(name)
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                handler.close()


class CronTests(Fixture):
    def test_default_migrates_existing_jobs_then_is_noop(self):
        rules = [
            ((cron.MASTER_HELIOS, *cron.LEGACY_HELIOS), "0 */2 * * * helios # adrive-managed-helios"),
            ((cron.ANDROID_MARKER,), None),
        ]
        unrelated = "15 9 * * * /bin/example # unrelated\n"
        initial = (unrelated + "0 */12 * * * android # android-build-sync\n"
                   "0 */2 * * * helios # helios-apk-sync:release\n"
                   "0 */2 * * * other # adrive-manual-helios:debug\n")
        rendered = cron.reconcile(initial, rules)
        self.assertIn(unrelated, rendered)
        self.assertIn("# adrive-manual-helios:debug", rendered)
        self.assertNotIn("# android-build-sync", rendered)
        self.assertNotIn("# helios-apk-sync:release", rendered)
        self.assertEqual(rendered, cron.reconcile(rendered, rules))
        self.assertFalse(cron.enabled(cron.load_config(cron.ROOT / "cron_jobs.conf")["ANDROID_CRON_ENABLED"]))

    @unittest.skipIf(helios.fcntl is None, "requires Linux flock")
    def test_crontab_read_error_and_noop_never_write(self):
        with patch.object(cron.Path, "home", return_value=self.root), patch.object(cron.subprocess, "run") as process:
            process.return_value = subprocess.CompletedProcess("crontab", 1, "", "permission denied")
            with self.assertRaises(RuntimeError):
                cron.install([])
            self.assertEqual(process.call_count, 1)
            process.reset_mock()
            process.return_value = subprocess.CompletedProcess("crontab", 0, "0 * * * * echo hi\n", "")
            cron.install([])
            self.assertEqual(process.call_count, 1)

    def test_space_and_percent_are_quoted(self):
        line = cron.cron_line("helios", cron.HELIOS_SCHEDULE, "all",
                              ["--pattern", "an app 20%.apk"], cron.MASTER_HELIOS)
        self.assertIn(r"'an app 20\%.apk'", line)

    @unittest.skipIf(helios.fcntl is None, "requires Linux shell and flock")
    def test_master_wrapper_uses_one_write_then_none(self):
        crontab = self.root / "crontab"
        crontab.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = -l ]; then cat \"$HOME/fake-tab\"; "
            "else cat > \"$HOME/fake-tab\"; echo write >> \"$HOME/writes\"; fi\n",
            encoding="utf-8",
        )
        crontab.chmod(0o755)
        table = self.root / "fake-tab"
        table.write_text("0 */12 * * * android # android-build-sync\n15 9 * * * /bin/example\n", encoding="utf-8")
        command = ["bash", str(cron.ROOT / "install_all_crons.sh")]
        env = {**os.environ, "HOME": str(self.root),
               "PATH": os.pathsep.join((str(self.root), str(Path(sys.executable).parent), os.environ["PATH"]))}
        subprocess.run(command, env=env, check=True, capture_output=True)
        subprocess.run(command, env=env, check=True, capture_output=True)
        self.assertEqual((self.root / "writes").read_text(encoding="utf-8"), "write\n")
        self.assertIn(cron.MASTER_HELIOS, table.read_text(encoding="utf-8"))
        self.assertNotIn(cron.ANDROID_MARKER, table.read_text(encoding="utf-8"))


class TransferTests(Fixture):
    def test_bad_same_name_transfer_preserves_verified_artifact(self):
        target = self.root / "build.apk"
        target.write_bytes(b"old")
        receipt = self.root / "metadata.json"
        receipt.write_text(json.dumps({
            "download_url": "https://artifactory.test/artifactory/apps/build.apk",
            "size": 3, "sha1": hashlib.sha1(b"new").hexdigest(),
        }), encoding="utf-8")
        head = Mock(headers={"Content-Length": "3"})
        with patch.object(transfer, "require_basic_auth", return_value=("user", "fake")), \
                patch.object(transfer.requests, "head", return_value=head), \
                patch.object(transfer, "_retrieve", side_effect=lambda url, auth, out, size: out.write_bytes(b"bad")):
            with self.assertRaises(SystemExit):
                transfer.download(None, None, False, None, str(target), from_json=str(receipt), verify=True)
        self.assertEqual(target.read_bytes(), b"old")

    def test_parallel_rejects_full_response_to_range_request(self):
        full = Mock(status_code=200)
        response = Mock()
        response.__enter__ = Mock(return_value=full)
        response.__exit__ = Mock(return_value=False)
        with patch.object(transfer.requests, "get", return_value=response):
            with self.assertRaises(SystemExit):
                transfer._retrieve("https://artifact.test/a", ("user", "fake"),
                                   self.root / "staged", 10 * 1024 * 1024)
        self.assertEqual(full.raw.stream.call_count, 0)

    def test_android_never_deletes_external_file_from_saved_state(self):
        outside = self.root / "outside.tar.gz"
        outside.write_bytes(b"old")
        folder = self.root / "variant"
        folder.mkdir()
        with self.assertRaises(ValueError):
            android.cleanup_previous_build({"filename": outside.name, "local_path": str(outside), "size": 3},
                                           folder / "new.tar.gz", folder, LOG)
        self.assertEqual(outside.read_bytes(), b"old")

    def test_older_remote_filename_does_not_trigger_downgrade(self):
        current = self.root / "new.bin"
        current.write_bytes(b"new")
        saved = {"filename": current.name, "lastModified": "2026-12-15T12:00:00Z",
                 "size": 3, "sha1": hashlib.sha1(b"new").hexdigest()}
        remote = {"filename": "old.bin", "lastModified": "2026-12-14T12:00:00Z"}
        for sync in (helios, android):
            self.assertFalse(sync.should_download(remote, saved, self.root)[0])
        current.write_bytes(b"bad")
        for sync in (helios, android):
            with self.assertRaisesRegex(ValueError, "refusing older"):
                sync.should_download(remote, saved, self.root)


class PipelineTests(Fixture):
    def test_benchmark_exit_is_not_the_completion_or_failover_contract(self):
        cases = [
            ({}, 0, "benchmark_completion_missing", False),
            ({"state": "rejected", "failure_class": "configuration", "failure_reason": "adapter_http_401"},
             1, "adapter_http_401", False),
            ({"state": "running", "adapter_connected": True}, 1, "running", True),
            ({"state": "completed", "adapter_connected": True}, 1, "benchmark_cleanup_pending", True),
            ({"state": "completed"}, 1, "completed", False),
        ]
        for index, (record, exit_code, outcome, retained) in enumerate(cases):
            with self.subTest(outcome=outcome):
                root = self.root / str(index)
                folder = root / "debug"
                folder.mkdir(parents=True)
                apk = folder / "debug.apk"
                apk.write_bytes(b"debug")
                helios.atomic_write_json(folder / "latest_build.json", {"sha1": "debug"})
                journal = {"baseline": {}}
                args = helios.parse_args(["--variant", "debug"])

                def step(cmd, label, *_args, **_kwargs):
                    if label.startswith("provision"):
                        helios.atomic_write_json(Path(cmd[cmd.index("--lease-file") + 1]), {
                            "device_id": "master-0139", "state": "allocated",
                        })
                        helios.atomic_write_json(Path(cmd[cmd.index("--state-file") + 1]), {
                            "device_id": "master-0139", "helios_variant": "debug",
                            "installed": True, "qira_setup_state": "ready",
                        })
                        return 0
                    if record:
                        helios.atomic_write_json(Path(cmd[cmd.index("--checkpoint") + 1]), {
                            "device_id": "master-0139", "variant": "debug", "run_id": "r1", **record,
                        })
                    return exit_code

                with patch.object(helios, "run_step", side_effect=step) as steps, \
                        patch.object(benchmark, "validate_environment"), \
                        patch.object(benchmark, "release_managed_lease", side_effect=lambda path, *_: path.unlink()):
                    self.assertEqual(helios.run_benchmark_pipeline(
                        args, root, ["debug"], {"debug": (True, True, apk)},
                        root / "pipeline_debug.json", journal, LOG, Mock(),
                    ), (outcome, int(outcome != "completed")))
                self.assertEqual(steps.call_count, 2)
                run = root / "runs" / journal["job"]["id"]
                self.assertEqual((run / "lease.json").exists(), retained)
                if record.get("state") == "completed":
                    self.assertEqual(helios.read_checkpoint(run / "debug.benchmark.json")["state"], "completed")

    def test_release_retry_does_not_repeat_debug_and_failed_install_cannot_benchmark(self):
        args = helios.parse_args(["--base-dir", str(self.root)])
        journal = {"baseline": {}}
        variants = ["debug", "release"]
        results = {}
        for variant in variants:
            folder = self.root / variant
            folder.mkdir()
            path = folder / "app.apk"
            path.write_bytes(variant.encode())
            helios.atomic_write_json(folder / "latest_build.json", {"filename": path.name, "sha1": variant})
            results[variant] = (True, True, path)
        steps = []
        release_failure = "install"
        devices = iter(["first-phone", "challenge-phone", "replacement-phone"])

        def fake_step(command, label, logger, observe=None, *, lock_fds=()):
            steps.append(label)
            script, variant = label.split(":")
            if script == "provision_device":
                if "--exclude-device-id" in command:
                    # Simulate no remaining free devices on fallback within the same run.
                    return 2
                if variant == "release" and release_failure == "install":
                    return 1
                lease = Path(command[command.index("--lease-file") + 1])
                prior = helios.read_checkpoint(lease)
                device = prior.get("device_id") or next(devices)
                helios.atomic_write_json(lease, {"device_id": device, "state": "allocated", "lease_until":
                                         (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()})
                if variant == "release" and release_failure == "login":
                    status_file = Path(command[command.index("--setup-status-file") + 1])
                    helios.atomic_write_json(status_file, {"state": "login_challenge", "device_id": device})
                    return 1
                receipt = Path(command[command.index("--state-file") + 1])
                helios.atomic_write_json(receipt, {
                    "installed": True, "helios_variant": variant, "device_id": device, "qira_setup_state": "ready",
                })
            else:
                checkpoint = Path(command[command.index("--checkpoint") + 1])
                helios.atomic_write_json(checkpoint, {"state": "completed", "variant": variant, "run_id": variant, "device_id":
                                         command[command.index("--device-id") + 1]})
            return 0

        def execute():
            nonlocal journal
            pipeline = self.root / "pipeline_all.json"
            journal = helios.read_checkpoint(pipeline) or journal
            return helios.run_benchmark_pipeline(
                args, self.root, variants, results, pipeline,
                journal, LOG, Mock(),
            )

        with patch.object(helios, "run_step", side_effect=fake_step), \
                patch.object(benchmark, "validate_environment"), \
                patch.object(benchmark, "release_managed_lease", side_effect=lambda path, *_: path.unlink(missing_ok=True)):
            self.assertEqual(execute(), ("install_failed", 1))
            self.assertEqual(steps[:3], ["provision_device:debug", "run_qira_benchmark:debug", "provision_device:release"])
            release_failure = "login"
            self.assertEqual(execute(), ("login_challenge", 1))
            self.assertNotIn("run_qira_benchmark:release", steps)
            release_failure = None
            self.assertEqual(execute(), ("completed", 0))
            self.assertEqual(steps[-2:], ["provision_device:release", "run_qira_benchmark:release"])
            self.assertEqual(steps.count("run_qira_benchmark:debug"), 1)
            self.assertEqual(execute(), ("no_change", 0))
        run = self.root / "runs" / journal["job"]["id"]
        self.assertEqual(helios.read_checkpoint(run / "release.benchmark.json")["device_id"], "replacement-phone")

    def test_device_fallback_switches_on_benchmark_failure_and_completes(self):
        args = helios.parse_args(["--base-dir", str(self.root)])
        journal = {"baseline": {}}
        variants = ["debug", "release"]
        results = {}
        for variant in variants:
            folder = self.root / variant
            folder.mkdir()
            path = folder / "app.apk"
            path.write_bytes(variant.encode())
            helios.atomic_write_json(folder / "latest_build.json", {"filename": path.name, "sha1": variant})
            results[variant] = (True, True, path)

        released = []

        def fake_release(lease_path, *_):
            if lease_path.exists():
                released.append(helios.read_checkpoint(lease_path).get("device_id"))
                lease_path.unlink(missing_ok=True)

        def fake_step(command, label, logger, observe=None, *, lock_fds=()):
            script, variant = label.split(":")
            if script == "provision_device":
                excluded = {
                    command[i + 1]
                    for i, tok in enumerate(command)
                    if tok == "--exclude-device-id"
                }
                lease = Path(command[command.index("--lease-file") + 1])
                prior = helios.read_checkpoint(lease)
                device = prior.get("device_id") or ("master-0129" if "master-0139" in excluded else "master-0139")
                helios.atomic_write_json(lease, {"device_id": device, "state": "allocated", "lease_until":
                                         (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()})
                receipt = Path(command[command.index("--state-file") + 1])
                helios.atomic_write_json(receipt, {
                    "installed": True, "helios_variant": variant, "device_id": device, "qira_setup_state": "ready",
                })
                return 0
            dev_id = command[command.index("--device-id") + 1]
            checkpoint = Path(command[command.index("--checkpoint") + 1])
            if variant == "release" and dev_id == "master-0139":
                helios.atomic_write_json(checkpoint, {
                    "state": "device_offline", "device_id": dev_id, "failure_class": "device",
                    "failure_reason": "device_offline",
                })
                return 1
            helios.atomic_write_json(checkpoint, {
                "state": "completed", "device_id": dev_id, "variant": variant, "run_id": variant,
            })
            return 0

        with patch.object(helios, "run_step", side_effect=fake_step), \
                patch.object(benchmark, "validate_environment"), \
                patch.object(benchmark, "release_managed_lease", side_effect=fake_release):
            outcome = helios.run_benchmark_pipeline(
                args, self.root, variants, results, self.root / "pipeline_all.json",
                journal, LOG, Mock(),
            )
        self.assertEqual(outcome, ("completed", 0))
        self.assertIn("master-0139", released)
        run = self.root / "runs" / journal["job"]["id"]
        self.assertEqual(helios.read_checkpoint(run / "debug.benchmark.json")["device_id"], "master-0139")
        self.assertEqual(helios.read_checkpoint(run / "release.benchmark.json")["device_id"], "master-0129")
        self.assertEqual(len(list(run.glob("release.attempt-*.json"))), 1)

    def test_no_fallback_on_global_config_or_unresolved_run(self):
        args = helios.parse_args(["--base-dir", str(self.root), "--variant", "debug"])
        folder = self.root / "debug"
        folder.mkdir()
        path = folder / "app.apk"
        path.write_bytes(b"debug")
        helios.atomic_write_json(folder / "latest_build.json", {"filename": path.name, "sha1": "debug"})
        results = {"debug": (True, True, path)}

        def fail_config(command, label, logger, observe=None, *, lock_fds=()):
            status_file = Path(command[command.index("--setup-status-file") + 1])
            helios.atomic_write_json(status_file, {"state": "setup_config_missing"})
            return 1

        with patch.object(helios, "run_step", side_effect=fail_config) as step_mock, \
                patch.object(benchmark, "validate_environment"):
            out = helios.run_benchmark_pipeline(
                args, self.root, ["debug"], results, self.root / "pipeline_debug.json",
                {"baseline": {}}, LOG, Mock(),
            )
        self.assertEqual(out, ("setup_config_missing", 1))
        self.assertEqual(step_mock.call_count, 1)

    @unittest.skipIf(helios.fcntl is None, "requires Linux flock")
    def test_manual_single_variant_and_cron_all_share_one_cache_lock(self):
        with (self.root / ".sync.lock").open("a") as active:
            helios.fcntl.flock(active, helios.fcntl.LOCK_EX | helios.fcntl.LOCK_NB)
            with patch.object(helios, "sync_single_variant") as sync:
                self.assertEqual(helios.main(["--cron", "--base-dir", str(self.root)]), 0)
                self.assertEqual(helios.main(["--variant", "release", "--base-dir", str(self.root)]), 0)
                sync.assert_not_called()

    @unittest.skipIf(helios.fcntl is None, "requires Linux flock")
    def test_android_priority_defers_cron_but_allows_interactive_helios(self):
        priority_path = self.root / "android.lock"
        with priority_path.open("a") as active:
            helios.fcntl.flock(active, helios.fcntl.LOCK_EX | helios.fcntl.LOCK_NB)
            args = ["--base-dir", str(self.root), "--priority-lock", str(priority_path), "--no-provision"]
            with patch.object(helios, "sync_single_variant", return_value=(True, False, None)) as sync:
                self.assertEqual(helios.main([*args, "--cron"]), 0)
                self.assertEqual(helios.read_checkpoint(self.root / "last_run.json")["state"], "deferred_android_sync")
                sync.assert_not_called()
                with patch.object(helios.sys.stdin, "isatty", return_value=True):
                    self.assertEqual(helios.main(args), 0)
                self.assertEqual(sync.call_count, 2)


class QiraSetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ui = Mock()
        self.ui.bind_device_serial = AsyncMock()
        self.ui.widget_click_by_selector = AsyncMock(return_value="Successfully tapped")
        self.ui.widget_exists = AsyncMock(return_value=True)
        self.ui.device_current_activity = AsyncMock(return_value="com.lenovo.qira/.MainActivity")
        self.ui.device_press = AsyncMock()
        self.qira = Mock()
        self.qira.device_ui = AsyncMock(return_value="Qira Chat")
        self.qira.device_type = AsyncMock(return_value="Typed text: [sample]")
        self.portal = Mock(return_value=(True, "ready"))

    async def activate(self):
        return await qira_setup.ensure_session(
            self.ui, self.qira, self.portal, "phone:5555", "test@example.test", "fake-test-password",
            date(1995, 11, 5),
        )

    async def test_ready_session_requires_expected_email_in_qira_settings(self):
        self.qira.qira_ensure_ready = AsyncMock(return_value="ALREADY_READY: usable")
        with patch.object(qira_setup.asyncio, "sleep", new_callable=AsyncMock):
            self.assertEqual(await self.activate(), "already_ready")
            self.ui.widget_exists.side_effect = [True, True, False]
            self.assertEqual(await self.activate(), "account_mismatch")
        self.ui.bind_device_serial.assert_awaited_with("phone:5555")
        self.ui.widget_exists.assert_awaited_with(text="test@example.test", exact=True)

    async def test_fresh_sign_in_uses_only_configured_test_identity(self):
        async def readiness(**kwargs):
            self.assertEqual(kwargs["preferred_account_label"], "Continue as test@example.test")
            self.assertEqual(kwargs["lenovo_id_password"], "fake-test-password")
            await self.qira.device_type(kwargs["lenovo_id_email"], clear=True)
            await self.qira.device_type(kwargs["lenovo_id_password"], clear=True)
            return "READY: usable"

        self.qira.qira_ensure_ready = AsyncMock(side_effect=readiness)
        with patch.object(qira_setup.asyncio, "sleep", new_callable=AsyncMock):
            self.assertEqual(await self.activate(), "ready")

    async def test_password_is_not_typed_into_an_unidentified_account_form(self):
        self.ui.widget_exists.return_value = False
        typing = self.qira.device_type

        async def readiness(**kwargs):
            await self.qira.device_type(kwargs["lenovo_id_password"], clear=True)
            return "READY: usable"

        self.qira.qira_ensure_ready = AsyncMock(side_effect=readiness)
        self.assertEqual(await self.activate(), "identity_unverified")
        typing.assert_not_awaited()

    async def test_unexpected_challenge_never_proceeds_to_account_check(self):
        self.qira.device_ui.return_value = "Enter verification code"

        async def readiness(**kwargs):
            await self.qira.device_ui()

        self.qira.qira_ensure_ready = AsyncMock(side_effect=readiness)
        self.assertEqual(await self.activate(), "login_challenge")
        self.ui.widget_click_by_selector.assert_not_called()

    async def test_missing_portal_never_attempts_login(self):
        self.portal.return_value = (False, "missing")
        self.qira.qira_ensure_ready = AsyncMock()
        self.assertEqual(await self.activate(), "portal_not_ready")
        self.qira.qira_ensure_ready.assert_not_called()

    def test_worker_credentials_are_only_sent_over_stdin(self):
        config = (Path.cwd(), Path(sys.executable), "test@example.test", "fake-test-password", "1995-11-05")
        child = subprocess.CompletedProcess("worker", 0, "ready\n", "")
        with patch.dict(os.environ, {"FARM_API_KEY": "private", "ADB_SERVER_SOCKET": "not-local"}), \
                patch.object(qira_setup.subprocess, "run", return_value=child) as invoke:
            self.assertEqual(qira_setup.run_setup(config, "phone:5555"), "ready")
        call = invoke.call_args
        self.assertNotIn("fake-test-password", " ".join(call.args[0]))
        self.assertEqual(json.loads(call.kwargs["input"])["password"], "fake-test-password")
        self.assertEqual(call.kwargs["env"]["ANDROID_SERIAL"], "phone:5555")
        self.assertNotIn("FARM_API_KEY", call.kwargs["env"])
        self.assertNotIn("ADB_SERVER_SOCKET", call.kwargs["env"])

    def test_worker_never_logs_untrusted_output(self):
        config = (Path.cwd(), Path(sys.executable), "test@example.test", "fake-test-password", "1995-11-05")
        child = subprocess.CompletedProcess("worker", 0, "private account data", "fake-test-password")
        with patch.object(qira_setup.subprocess, "run", return_value=child) as invoke, \
                patch("builtins.print") as output:
            self.assertEqual(qira_setup.run_setup(config, "phone:5555"), "worker_protocol_failed")
        self.assertEqual(invoke.call_args.kwargs["stderr"], subprocess.DEVNULL)
        output.assert_not_called()

    async def test_harness_failure_returns_only_fixed_code(self):
        self.qira.qira_ensure_ready = AsyncMock(side_effect=RuntimeError("private account data"))
        self.assertEqual(await self.activate(), "harness_readiness_failed")
        self.qira.qira_ensure_ready.return_value = "FAIL: private account data"
        self.qira.qira_ensure_ready.side_effect = None
        self.assertEqual(await self.activate(), "harness_readiness_failed")
        self.qira.qira_ensure_ready.return_value = (
            "FAIL: could not reach a usable Focus Zone / chat surface. private account data"
        )
        self.assertEqual(await self.activate(), "focus_zone_unreachable")

    def test_portal_probe_is_read_only_and_requires_response(self):
        check = Mock(return_value=(False, "missing"))
        with patch.object(qira_setup.subprocess, "run") as invoke:
            self.assertEqual(qira_setup.portal_status(check, "phone:5555"), "portal_not_ready")
            invoke.assert_not_called()
            check.return_value = (True, "configured")
            invoke.return_value = subprocess.CompletedProcess("adb", 0, "No result", "")
            self.assertEqual(qira_setup.portal_status(check, "phone:5555"), "portal_unresponsive")
            invoke.return_value.stdout = 'Row: 0 {"status": "success"}'
            self.assertEqual(qira_setup.portal_status(check, "phone:5555"), "ready")
            self.assertEqual(invoke.call_args.args[0], [
                "adb", "-s", "phone:5555", "shell", "content", "query",
                "--uri", "content://com.mobilerun.portal/state",
            ])


class AdapterTests(Fixture):
    def test_unattended_blocks_pairing_without_supported_approval(self):
        session = Mock()
        session.get.return_value = self.runtime(paired=False)
        session.post.side_effect = [
            self.response({"status": "started", "request_id": "id", "pin": "654321"}),
            self.response({"status": "pending"}),
        ]
        notify = Mock()
        with self.assertRaisesRegex(benchmark.AdapterSetupError, "pairing_requires_supported_approval"):
            benchmark.ensure_paired_and_ready(session, "https://api.test", LOG, notify,
                                               device_id="phone", unattended=True)
        self.assertEqual(session.post.call_count, 2)
        notify.assert_not_called()

    def test_unattended_blocks_unverified_capabilities(self):
        session = Mock()
        session.get.side_effect = [
            self.runtime(paired=True),
            self.runtime(paired=True, readiness="permissions_pending", permissions_ready=False),
        ]
        session.post.return_value = self.response({"status": "approved"})
        with self.assertRaisesRegex(benchmark.AdapterSetupError, "capabilities_require_supported_approval"):
            benchmark.ensure_paired_and_ready(session, "https://api.test", LOG,
                                               device_id="phone", unattended=True)
        self.assertEqual(session.post.call_count, 1)

    def test_completion_racing_cancel_survives_cancel_conflict(self):
        session = Mock()
        session.get.side_effect = [
            self.response({"state": "running"}),
            self.response({"state": "completed", "result_batch_id": "batch1"}),
        ]
        session.post.return_value = self.response({}, 409)
        save = Mock()
        self.assertEqual(benchmark.cancel_and_confirm(session, "https://api.test", "r1", save, LOG), "completed")
        save.assert_called_once_with("completed", result_url=None, result_batch_id="batch1",
                                     failure_class=None, failure_reason=None)

    @staticmethod
    def response(data, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(data).encode()
        return response

    def runtime(self, **fields):
        return self.response({"mode": "farm", "farm_device_id": "phone", "connection": "connected",
                              "bridge": "ready", "relay": "installed", **fields})

    def test_consent_requires_paired_and_ready(self):
        session = Mock()
        session.get.side_effect = [
            self.runtime(paired=False),
            self.runtime(paired=True, readiness="ready", permissions_ready=False),
            self.runtime(paired=True, readiness="ready", permissions_ready=True),
        ]
        session.post.side_effect = [
            self.response({"status": "started", "request_id": "id", "pin": "654321"}),
            self.response({"status": "pending"}), self.response({"status": "approved"}),
            self.response({"permissions_ready": False}),
        ]
        notify = Mock()
        with patch.object(benchmark.time, "sleep"), self.assertLogs("test.automation", level="INFO") as logs:
            self.assertTrue(benchmark.ensure_paired_and_ready(
                session, "https://api.test", LOG, notify, device_id="phone",
            )["permissions_ready"])
        self.assertEqual([call.args[0] for call in notify.call_args_list],
                         ["waiting_on_pairing", "waiting_on_capability_consent"])
        self.assertIn("Open Farm viewer for phone", "\n".join(logs.output))
        self.assertNotIn("654321", "\n".join(logs.output))

    def test_pairing_rejection_never_requests_capability_or_launches_run(self):
        session = Mock()
        session.get.return_value = self.runtime(paired=False)
        session.post.side_effect = [
            self.response({"status": "started", "request_id": "id"}),
            self.response({"status": "denied"}),
        ]
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            benchmark.ensure_paired_and_ready(session, "https://api.test", LOG)
        self.assertEqual(session.post.call_count, 2)

    def test_relay_error_and_wrong_farm_device_never_start_pairing(self):
        for fields, state in (
            ({"bridge": "error"}, "relay_start_failed"),
            ({"connection": "disconnected", "farm_device_id": None}, "relay_start_failed"),
            ({"farm_device_id": "other-phone"}, "adapter_device_mismatch"),
        ):
            with self.subTest(state=state):
                session = Mock()
                session.get.return_value = self.runtime(**fields)
                with self.assertRaisesRegex(benchmark.AdapterSetupError, state):
                    benchmark.ensure_paired_and_ready(session, "https://api.test", LOG, device_id="phone")
                session.post.assert_not_called()

    def test_capability_wait_timeout_has_own_outcome(self):
        ready_bridge = self.runtime(paired=True).json()
        notify = Mock()
        session = Mock()
        session.post.return_value = self.response({"status": "approved"})
        with patch.object(benchmark.time, "sleep"), patch.object(benchmark, "poll_json", side_effect=[
            ready_bridge,
            {**ready_bridge, "readiness": "permissions_pending", "permissions_ready": False},
            TimeoutError(),
        ]):
            with self.assertRaisesRegex(benchmark.AdapterSetupError, "capability_consent_timeout"):
                benchmark.ensure_paired_and_ready(session, "https://api.test", LOG, notify, device_id="phone")
        notify.assert_called_once_with("waiting_on_capability_consent")

    def test_expired_lease_is_not_released_against_reassigned_phone(self):
        lease = self.root / "lease.json"
        provision.atomic_write_json(lease, {
            "state": "allocated", "device_id": "old-device", "lease_until": "2000-01-01T00:00:00Z",
        })
        with patch.object(benchmark, "release_farm_device") as release:
            benchmark.release_managed_lease(lease, None, False, LOG)
        release.assert_not_called()
        self.assertFalse(lease.exists())

    def test_unknown_submission_never_resubmits_or_releases(self):
        lease = self.root / "lease.json"
        receipt = self.root / "debug.provision.json"
        checkpoint = self.root / "debug.benchmark.json"
        provision.atomic_write_json(lease, {"state": "allocated", "device_id": "phone", "lease_until":
                                    (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})
        provision.atomic_write_json(receipt, {"installed": True, "device_id": "phone", "helios_variant": "debug"})
        saved = {"state": "submitting", "device_id": "phone", "variant": "debug", "endpoint": "https://qira.test",
                 "previous_id": "old", "config": {"profile_id": "profile"}, "adapter_connected": True}
        provision.atomic_write_json(checkpoint, saved)
        with patch.dict(os.environ, {"FARM_URL": "https://farm.test", "FARM_API_KEY": "fake",
                                     "QIRA_BENCHMARKS_USER_API_KEY": "fake"}), \
                patch.object(benchmark, "load_env_files"), patch.object(benchmark.requests, "Session") as factory:
            session = factory.return_value
            session.get.return_value = self.response({"run_id": "old", "config": saved["config"]})
            self.assertEqual(benchmark.main([
                "--qira-url", "https://qira.test", "--profile-id", "profile", "--device-id", "phone",
                "--variant", "debug", "--state-file", str(receipt), "--checkpoint", str(checkpoint),
                "--log-file", str(self.root / "bench.log"),
            ]), 1)
            session.post.assert_not_called()
        recovered = helios.read_checkpoint(checkpoint)
        self.assertEqual({key: recovered[key] for key in saved}, saved)
        self.assertEqual(recovered["failure_class"], "unknown")

    def test_submit_transport_failure_preserves_intent_before_request(self):
        session = Mock()
        session.post.side_effect = [self.response({}), requests.Timeout()]
        saved = {}

        def save(state, **fields):
            saved.update(state=state, **fields)

        with patch.object(benchmark, "ensure_paired_and_ready",
                          return_value={"qira_version": "3.0", "qira_package": "com.qira"}):
            with self.assertRaises(requests.Timeout):
                benchmark.start_run(
                    session, "https://qira.test", "device", "release", "profile", 1,
                    "1.0", "leap", "A170.3", "3.0", "com.qira", LOG, save,
                    lambda: {"run_id": "previous", "state": "completed"}, float("inf"),
                )
        self.assertEqual(saved["state"], "submitting")
        self.assertEqual(saved["previous_id"], "previous")
        self.assertEqual(saved["config"]["visibility"], "everyone")

    def test_dry_run_releases_new_lease_without_install(self):
        with patch.dict(os.environ, {"FARM_URL": "https://farm.test", "FARM_API_KEY": "fake"}), \
                patch.object(provision, "load_env_files"), patch.object(provision.shutil, "which", return_value="adb"), \
                patch.object(provision.requests, "Session") as factory, \
                patch.object(provision, "run_adb") as adb:
            session = factory.return_value
            session.post.side_effect = [self.response({}), self.response({"device": {"adb_id": "master-0139"}}),
                                        self.response({"endpoint": {"connect_target": "test:5555"}}),
                                        self.response({})]
            session.get.return_value = self.response({"devices": [{"adb_id": "master-0139", "product": "zeus"}]})
            session.delete.return_value = self.response({})
            adb.return_value = subprocess.CompletedProcess("adb", 0, "wukong\n", "")
            self.assertEqual(provision.main([
                "--dry-run", "--skip-apk-install", "--log-file", str(self.root / "provision.log"),
            ]), 0)
            self.assertTrue(session.post.call_args.args[0].endswith("/release"))
            self.assertTrue(session.delete.call_args.args[0].endswith("/adb"))
            self.assertFalse(any(call.args[0][0] == "install" for call in adb.call_args_list))


class FarmSelectionTests(Fixture):
    def test_device_priority_order_and_exclusions(self):
        payload = {"devices": [
            {"adb_id": "phone-c-06", "online": True},
            {"adb_id": "phone-a-11", "online": True},
            {"adb_id": "master-0126", "online": True},
            {"adb_id": "master-0129", "online": True},
            {"adb_id": "phone-f-02", "online": True},
            {"slot_id": "master-0139", "adb_id": "N0ZR1K0139", "state": "online",
             "allocated": False, "occupied": False, "can_open": True, "lease_owner": "-"},
        ]}
        targets = provision.resolve_target_devices(None)
        picked = []
        excluded = set()
        while True:
            match = provision.match_farm_device(payload, targets, excluded_ids=excluded)
            if not match:
                break
            entry, name = match
            picked.append((name, entry.get("slot_id") or entry["adb_id"]))
            excluded.add(entry.get("slot_id") or entry["adb_id"])
        self.assertEqual(picked, [
            ("roadstr", "phone-f-02"),
            ("wukong", "master-0139"),
            ("makalu", "master-0129"),
            ("makalu", "master-0126"),
            ("vantage", "phone-a-11"),
            ("marvel", "phone-c-06"),
        ])

    def test_reused_slot_rejects_conflicting_or_unidentified_product(self):
        slot, family = provision.canonical_slot({"master-0129", "transport-serial"})
        self.assertEqual(slot, "master-0129")
        self.assertEqual(provision.verify_slot_product(family, "parker"), "makalu")
        for product in ("zeus", "unrecognized"):
            with self.assertRaises(provision.DeviceProvisionError):
                provision.verify_slot_product(family, product)
        self.assertEqual(provision.verify_slot_product("roadstr", "roadstr"), "roadstr")
        with self.assertRaises(provision.DeviceProvisionError):
            provision.verify_slot_product("marvel", "internal-codename")
        with self.assertRaises(provision.DeviceProvisionError):
            provision.verify_slot_product("vantage", "parker")
        with self.assertRaises(provision.DeviceProvisionError):
            provision.canonical_slot({"phone-f-02", "master-0139"},
                                     targets=provision.resolve_target_devices(["phone-f-02"]))

    def test_debug_signature_mismatch_falls_back_to_release(self):
        apk_dir = self.root / "apks"
        apk_dir.mkdir(parents=True, exist_ok=True)
        debug_apk = apk_dir / "debug.apk"
        release_apk = apk_dir / "release.apk"
        debug_apk.write_bytes(b"debug")
        release_apk.write_bytes(b"release")
        (self.root / "debug").mkdir(exist_ok=True)
        (self.root / "release").mkdir(exist_ok=True)
        (self.root / "debug" / "latest_build.json").write_text(json.dumps({"sha256": "d1"}), encoding="utf-8")
        (self.root / "release" / "latest_build.json").write_text(json.dumps({"sha256": "r1"}), encoding="utf-8")

        args = helios.parse_args([
            "--profile-id", "prof-1",
            "--qira-url", "https://bench.test",
            "--farm-url", "https://farm.test",
        ])
        args.lock_fds = ()
        pipeline = self.root / "pipeline_all.json"
        journal = {"baseline": None}
        results = {
            "debug": ("downloaded", 0, debug_apk),
            "release": ("downloaded", 0, release_apk),
        }
        calls = []

        def fake_step(cmd, name, logger, on_line=None, lock_fds=()):
            calls.append((name, list(cmd)))
            if name == "provision_device:debug":
                setup_file = Path(cmd[cmd.index("--setup-status-file") + 1])
                lease_file = Path(cmd[cmd.index("--lease-file") + 1])
                lease_file.write_text(json.dumps({
                    "state": "allocated", "device_id": "phone-f-02", "lease_until": 9999999999,
                }), encoding="utf-8")
                setup_file.write_text(json.dumps({
                    "state": "apk_signature_mismatch",
                    "device_id": "phone-f-02",
                    "failure_class": "device",
                }), encoding="utf-8")
                return 1
            if name == "provision_device:release":
                handoff = Path(cmd[cmd.index("--state-file") + 1])
                setup_file = Path(cmd[cmd.index("--setup-status-file") + 1])
                lease_file = Path(cmd[cmd.index("--lease-file") + 1])
                # First release attempt reuses phone-f-02; simulate it failing there too,
                # so the pipeline releases phone-f-02 and switches to master-0139.
                if "--device-id" in cmd and cmd[cmd.index("--device-id") + 1] == "phone-f-02":
                    setup_file.write_text(json.dumps({
                        "state": "device_provision_failed",
                        "device_id": "phone-f-02",
                        "failure_class": "device",
                    }), encoding="utf-8")
                    return 1
                lease_file.write_text(json.dumps({
                    "state": "allocated", "device_id": "master-0139", "lease_until": 9999999999,
                }), encoding="utf-8")
                handoff.write_text(json.dumps({
                    "device_id": "master-0139", "helios_variant": "release",
                    "installed": True, "qira_setup_state": "ready",
                }), encoding="utf-8")
                return 0
            if name == "run_qira_benchmark:release":
                checkpoint = Path(cmd[cmd.index("--checkpoint") + 1])
                checkpoint.write_text(json.dumps({
                    "state": "completed", "run_id": "run-rel-1",
                    "device_id": "master-0139", "variant": "release",
                    "adapter_connected": False,
                }), encoding="utf-8")
                return 0
            raise AssertionError(f"Unexpected step: {name}")

        def fake_release(lease_file, *_, **__):
            Path(lease_file).unlink(missing_ok=True)

        with patch.object(helios, "run_step", side_effect=fake_step), \
                patch.object(benchmark, "validate_environment"), \
                patch.object(benchmark, "release_managed_lease", side_effect=fake_release), \
                patch.object(benchmark, "lease_valid", return_value=True):
            status, rc = helios.run_benchmark_pipeline(
                args, self.root, ["debug", "release"], results,
                pipeline, journal, logging.getLogger("test"), lambda *_: None,
            )

        self.assertEqual((status, rc), ("completed_release_only", 0))
        self.assertEqual([name for name, _ in calls], [
            "provision_device:debug",
            "provision_device:release",
            "provision_device:release",
            "run_qira_benchmark:release",
        ])
        # Second call (first release attempt) must reuse phone-f-02 directly without switching devices yet.
        self.assertIn("phone-f-02", calls[1][1])
        # Third call (after release also failed on phone-f-02) must exclude phone-f-02.
        self.assertIn("phone-f-02", calls[2][1])
        self.assertIn("--exclude-device-id", calls[2][1])
        run_dir = self.root / "runs" / journal["job"]["id"]
        debug_ckpt = json.loads((run_dir / "debug.benchmark.json").read_text(encoding="utf-8"))
        self.assertEqual(debug_ckpt["state"], "skipped_signature_mismatch")
        self.assertEqual(debug_ckpt["failed_devices"], ["phone-f-02"])

    def test_provision_reports_apk_signature_mismatch(self):
        apk = self.root / "debug.apk"
        apk.write_bytes(b"apk")
        setup_status = self.root / "setup.json"

        def resp(payload):
            r = Mock(status_code=200)
            r.json.return_value = payload
            return r

        with patch.dict(os.environ, {"FARM_URL": "https://farm.test", "FARM_API_KEY": "fake"}), \
                patch.object(provision, "load_env_files"), \
                patch.object(provision.shutil, "which", return_value="adb"), \
                patch.object(provision.requests, "Session") as factory, \
                patch.object(provision, "inspect_apk", return_value={"package": "com.lenovo.qira"}), \
                patch.object(provision, "run_adb") as adb:
            session = factory.return_value
            session.post.side_effect = [
                resp({}),
                resp({"device": {"adb_id": "master-0129"}}),
                resp({"endpoint": {"connect_target": "test:5555"}}),
                resp({}),
            ]
            session.get.return_value = resp({"devices": [{"adb_id": "master-0129", "product": "parker"}]})
            session.delete.return_value = resp({})
            adb.side_effect = [
                subprocess.CompletedProcess("adb", 0, "connected\n", ""),
                subprocess.CompletedProcess("adb", 0, "", ""),
                subprocess.CompletedProcess("adb", 0, "parker\n", ""),
                subprocess.CompletedProcess("adb", 1, "", "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]"),
                subprocess.CompletedProcess("adb", 0, "", ""),
            ]
            rc = provision.main([
                "--device", "makalu",
                "--apk-path", str(apk),
                "--setup-status-file", str(setup_status),
                "--log-file", str(self.root / "provision.log"),
            ])
        self.assertEqual(rc, 1)
        status = json.loads(setup_status.read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "apk_signature_mismatch")
        self.assertEqual(status["failure_class"], "device")

    def test_custom_devices_json_overrides_priority_order(self):
        cfg = self.root / "custom_devices.json"
        cfg.write_text(json.dumps([
            {"name": "marvel", "aliases": ["marvel"], "farm_ids": ["phone-c-06"]},
            {"name": "roadstr", "aliases": ["roadstr"], "farm_ids": ["phone-f-02"]},
        ]), encoding="utf-8")
        loaded = provision.load_devices_config(cfg)
        self.assertEqual([d["name"] for d in loaded], ["marvel", "roadstr"])
        self.assertEqual(loaded[0]["farm_ids"], ("phone-c-06",))
        resolved = provision.resolve_target_devices(None, devices=loaded)
        self.assertEqual([d["name"] for d in resolved], ["marvel", "roadstr"])

    def test_invalid_devices_json_does_not_create_ambiguous_slots(self):
        cfg = self.root / "custom_devices.json"
        for entries in (
            [{"name": "roadstr", "farm_ids": "phone-f-02"}],
            [{"name": "roadstr", "farm_ids": ["phone-f-02"]},
             {"name": "other", "farm_ids": [" PHONE-F-02 "]}],
            [{"name": "roadstr", "farm_ids": ["phone-f-02"], "aliases": ["other"]},
             {"name": "other", "farm_ids": ["phone-f-03"]}],
        ):
            with self.subTest(entries=entries):
                helios.atomic_write_json(cfg, entries)
                with self.assertRaises(ValueError):
                    provision.load_devices_config(cfg)

    def test_local_digest_identifies_bytes_and_preserves_legacy_pending_job(self):
        release = self.root / "release"
        release.mkdir()
        metadata = release / "latest_build.json"
        apk = release / "qira.apk"
        apk.write_bytes(b"abc")
        base_meta = {"download_url": "https://repo.test/qira.apk", "size": 3}
        helios.atomic_write_json(metadata, base_meta)
        legacy = helios.artifact_identity(self.root, ["release"])
        helios.atomic_write_json(metadata, dict(base_meta, local_sha256=hashlib.sha256(b"abc").hexdigest()))
        current = helios.artifact_identity(self.root, ["release"])
        self.assertNotEqual(legacy, current)
        journal = {"baseline": {}, "job": {"id": "existing", "key": [legacy, "profile", "https://bench.test"]}}
        pipeline = self.root / "pipeline_release.json"
        args = helios.parse_args(["--profile-id", "profile", "--qira-url", "https://bench.test"])
        with patch.object(benchmark, "validate_environment"), \
                patch.object(benchmark, "release_managed_lease"), \
                patch.object(helios, "run_step", return_value=2):
            def execute(state):
                return helios.run_benchmark_pipeline(args, self.root, ["release"], {"release": (True, True, apk)},
                                                     pipeline, state, LOG, Mock())
            self.assertEqual(execute(journal), ("no_device_available", 1))
            saved = helios.read_checkpoint(pipeline)
            self.assertEqual(saved["job"]["id"], "existing")
            self.assertEqual(saved["job"]["key"][0], current)
            apk.write_bytes(b"xyz")
            helios.atomic_write_json(metadata, dict(base_meta, local_sha256=hashlib.sha256(b"xyz").hexdigest()))
            with self.assertRaisesRegex(RuntimeError, "Pending benchmark inputs changed"):
                execute(saved)

    def test_version_matching_and_discovery_across_folders(self):
        from adrive import discovery

        self.assertTrue(discovery._matches_version(
            "beta_2026_12_15_421/android/debug/qira-android-beta_2026_12_15-421.apk", "421"
        ))
        self.assertFalse(discovery._matches_version(
            "beta_2026_12_15_421/android/debug/qira-android-beta_2026_12_15-421.apk", "42"
        ))
        self.assertFalse(discovery._matches_version(
            "beta_2026_12_15_4210/android/debug/qira-android-beta_2026_12_15-4210.apk", "421"
        ))
        self.assertFalse(discovery._matches_version(
            "beta_2026_12_15_1421/android/debug/qira-android-beta_2026_12_15-1421.apk", "421"
        ))

        listing = Mock(status_code=200)
        listing.json.return_value = {"files": [
            {
                "uri": "/beta_2026_12_16_423/android/debug/qira-android-beta_2026_12_16-423.apk",
                "folder": "false", "size": 100, "lastModified": "2026-12-16T10:00:00Z", "sha1": "s423",
            },
            {
                "uri": "/beta_2026_12_15_421/android/debug/qira-android-beta_2026_12_15-421.apk",
                "folder": "false", "size": 99, "lastModified": "2026-12-15T10:00:00Z", "sha1": "s421",
            },
        ]}
        with patch.dict(os.environ, {
            "ARTIFACTORY_USER": "u", "ARTIFACTORY_API_KEY": "k",
            "ARTIFACTORY_URL": "https://art.test", "ARTIFACTORY_APPS_REPO": "apps",
            "ARTIFACTORY_APPS_PATH": "helios/main",
        }), patch.object(discovery.requests, "get", return_value=listing):
            res = discovery.find_latest_apk(version="421", emit_output=False)
        self.assertEqual(res["filename"], "qira-android-beta_2026_12_15-421.apk")
        self.assertEqual(res["software_folder"], "beta_2026_12_15_421")
        self.assertEqual(res["sha1"], "s421")

    def test_download_by_version_resolves_and_downloads_apk(self):
        from adrive import discovery
        from unittest.mock import MagicMock

        listing = Mock(status_code=200)
        listing.json.return_value = {"files": [
            {
                "uri": "/beta_2026_12_16_423/android/release/qira-android-beta_2026_12_16-423.apk",
                "folder": "false", "size": 3, "lastModified": "2026-12-16T10:00:00Z", "sha1": "s423",
            },
            {
                "uri": "/beta_2026_12_15_421/android/release/qira-android-beta_2026_12_15-421.apk",
                "folder": "false", "size": 3, "lastModified": "2026-12-15T10:00:00Z",
                "sha1": hashlib.sha1(b"apk").hexdigest(),
            },
        ]}
        stream_resp = MagicMock(status_code=200, headers={"content-length": "3", "Content-Length": "3"})
        stream_resp.__enter__.return_value = stream_resp
        stream_resp.raw.read.side_effect = [b"apk", b""]
        out_dir = self.root / "dl"
        with patch.dict(os.environ, {
            "ARTIFACTORY_USER": "u", "ARTIFACTORY_API_KEY": "k",
            "ARTIFACTORY_URL": "https://art.test", "ARTIFACTORY_APPS_REPO": "apps",
            "ARTIFACTORY_APPS_PATH": "helios/main",
        }), patch.object(transfer.requests, "get", side_effect=[listing, stream_resp]), \
                patch.object(transfer.requests, "head", return_value=Mock(status_code=200, headers={"content-length": "3"})):
            transfer.download(
                path=None, name=None, last=False, _id=None, out=None,
                out_dir=str(out_dir), version="421", variant="release", verify=True,
            )
        downloaded = out_dir / "qira-android-beta_2026_12_15-421.apk"
        self.assertTrue(downloaded.is_file())
        self.assertEqual(downloaded.read_bytes(), b"apk")


if __name__ == "__main__":
    unittest.main()
