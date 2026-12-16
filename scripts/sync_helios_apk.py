#!/usr/bin/env python3
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Optional

if __package__:
    from .artifact_cache import artifact_path, digest, verified_artifact
else:
    from artifact_cache import artifact_path, digest, verified_artifact

try:
    import fcntl
except ImportError:  # Windows fallback for local syntax/help checks
    fcntl = None

APK_VARIANTS = ("all", "debug", "priv", "release")
DEFAULT_VARIANT = "all"
ALL_SYNC_VARIANTS = ("debug", "release")
DEFAULT_BASE_DIR = "~/artifacts/helios"
DEFAULT_PRIORITY_LOCK = "~/artifacts/.android_sync_priority.lock"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Check adrive find-latest-apk for a newer APK build, download it into "
            "~/artifacts/helios/<variant>/, verify file size, and record state/logs."
        )
    )
    # Flags matching `adrive find-latest-apk`
    parser.add_argument(
        "--variant",
        choices=APK_VARIANTS,
        default=DEFAULT_VARIANT,
        help=f"APK build variant under android/ ('all' syncs debug & release; default: {DEFAULT_VARIANT})",
    )
    parser.add_argument(
        "--app-path",
        default=None,
        help="Base subpath inside apps repo (forwarded to adrive find-latest-apk)",
    )
    parser.add_argument(
        "--pattern",
        default=None,
        help="APK filename glob pattern (forwarded to adrive find-latest-apk)",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Artifactory base URL (forwarded to adrive)",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Artifactory repository (forwarded to adrive)",
    )
    parser.add_argument(
        "--android-version",
        default=None,
        help="Android version folder (forwarded to adrive)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=True,
        help="Accepted for parity with adrive find-latest-apk (JSON is always used internally)",
    )
    parser.add_argument(
        "--text",
        dest="as_json",
        action="store_false",
        help="Accepted for parity with adrive find-latest-apk; also prints a human summary",
    )

    # Watcher-specific flags
    parser.add_argument(
        "--base-dir",
        default=DEFAULT_BASE_DIR,
        help=f"Root directory for artifacts, state JSON, and logs (default: {DEFAULT_BASE_DIR})",
    )
    parser.add_argument(
        "--adrive-bin",
        default=None,
        help="Explicit path to the adrive executable (auto-detected if omitted)",
    )
    parser.add_argument(
        "--priority-lock",
        default=DEFAULT_PRIORITY_LOCK,
        help=f"Shared Android build priority lock file (default: {DEFAULT_PRIORITY_LOCK})",
    )
    parser.add_argument(
        "--cron",
        action="store_true",
        default=False,
        help="Mark this run as automatic/scheduled (defers if Android build sync is active)",
    )

    # Device provisioning feature flags (enabled by default; opt out with --no-provision)
    prov_group = parser.add_mutually_exclusive_group()
    prov_group.add_argument(
        "--provision",
        dest="provision",
        action="store_true",
        default=True,
        help="Install new Helios APK(s) on an ADB Farm device (default)",
    )
    prov_group.add_argument(
        "--no-provision",
        dest="provision",
        action="store_false",
        help="Download APKs only without provisioning a device",
    )
    build_group = parser.add_mutually_exclusive_group()
    build_group.add_argument(
        "--skip-build-check",
        dest="check_build",
        action="store_false",
        default=False,
        help="Skip Android OS build check during provisioning (default)",
    )
    build_group.add_argument(
        "--check-build",
        dest="check_build",
        action="store_true",
        help="Enable Android OS build check & fastboot flash during provisioning",
    )
    parser.add_argument(
        "--skip-apk-install",
        action="store_true",
        default=False,
        help="Forward --skip-apk-install to provision_device.py (also skips benchmarks)",
    )
    parser.add_argument(
        "--device",
        action="append",
        default=None,
        help="Target ADB Farm device(s) forwarded to provision_device.py (wukong/zeus, makalu/parker, leap/orion)",
    )
    parser.add_argument(
        "--farm-url",
        default=None,
        help="ADB Farm base URL forwarded to provision_device.py",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        default=False,
        help="Forward --insecure to provision_device.py and run_qira_benchmark.py",
    )
    parser.add_argument(
        "--devices-file",
        default=None,
        help="Path to JSON device priority config (forwarded to provision_device.py)",
    )

    # Qira-Benchmarks feature flags (enabled by default; opt out with --no-benchmark)
    bench_group = parser.add_mutually_exclusive_group()
    bench_group.add_argument(
        "--benchmark",
        dest="benchmark",
        action="store_true",
        default=True,
        help="Run Qira-Benchmarks after a new APK is installed on a device (default)",
    )
    bench_group.add_argument(
        "--no-benchmark",
        dest="benchmark",
        action="store_false",
        help="Skip Qira-Benchmarks after provisioning",
    )
    parser.add_argument(
        "--force-benchmark",
        action="store_true",
        default=False,
        help="Run provisioning/benchmarks even if no new APK was downloaded on this run",
    )
    parser.add_argument(
        "--profile-id",
        default=None,
        help="Qira-Benchmarks profile ID forwarded to run_qira_benchmark.py",
    )
    parser.add_argument(
        "--qira-url",
        default=None,
        help="Qira-Benchmarks base URL forwarded to run_qira_benchmark.py",
    )
    parser.add_argument(
        "--keep-lease",
        action="store_true",
        default=False,
        help="Keep ADB Farm device lease after the final benchmark completes",
    )
    consent_group = parser.add_mutually_exclusive_group()
    consent_group.add_argument(
        "--auto-approve-consent",
        dest="auto_approve_consent",
        action="store_true",
        default=True,
        help="Run without operator input; stop if verified consent is unavailable (default)",
    )
    consent_group.add_argument(
        "--no-auto-approve-consent",
        dest="auto_approve_consent",
        action="store_false",
        help="Wait for manual Farm-viewer approval in a supervised session",
    )
    return parser.parse_args(argv)


def setup_logger(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("helios_apk_sync")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger


def resolve_adrive_cmd(explicit_bin: Optional[str]) -> list[str]:
    if explicit_bin:
        return [explicit_bin]

    found = shutil.which("adrive")
    if found:
        return [found]

    user = os.getenv("USER", "")
    candidates = [
        Path.home() / ".local" / "bin" / "adrive",
        Path(f"/localrepo/{user}/.local/bin/adrive") if user else None,
        Path("/usr/local/bin/adrive"),
    ]
    for candidate in candidates:
        if candidate and candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]

    repo_entrypoint = Path(__file__).resolve().parent.parent / "adrive.py"
    if repo_entrypoint.is_file():
        return [sys.executable, str(repo_entrypoint)]

    return ["adrive"]


def build_find_cmd(
    adrive_cmd: list[str],
    args: argparse.Namespace,
    variant: str,
) -> list[str]:
    cmd = [*adrive_cmd]
    if args.url:
        cmd.extend(["--url", args.url])
    if args.repo:
        cmd.extend(["--repo", args.repo])
    if args.android_version:
        cmd.extend(["--android-version", args.android_version])

    cmd.extend(["find-latest-apk", "--variant", variant, "--json"])
    if args.app_path:
        cmd.extend(["--app-path", args.app_path])
    if args.pattern:
        cmd.extend(["--pattern", args.pattern])
    return cmd


def build_download_cmd(
    adrive_cmd: list[str], args: argparse.Namespace, out_dir: Path
) -> list[str]:
    cmd = [*adrive_cmd]
    if args.url:
        cmd.extend(["--url", args.url])
    if args.repo:
        cmd.extend(["--repo", args.repo])
    if args.android_version:
        cmd.extend(["--android-version", args.android_version])

    cmd.extend(
        [
            "download",
            "--from-json",
            "-",
            "--out-dir",
            str(out_dir),
            "--verify",
        ]
    )
    return cmd


def parse_iso_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def should_download(
    remote: dict,
    previous: Optional[dict],
    variant_dir: Path,
) -> tuple[bool, str]:
    filename = remote.get("filename")
    if not filename:
        raise ValueError("Remote metadata JSON is missing 'filename'.")

    if previous is None:
        return True, "no previous build state recorded"

    remote_ts_raw = remote.get("lastModified")
    prev_ts_raw = previous.get("lastModified")
    remote_ts = parse_iso_timestamp(remote_ts_raw)
    prev_ts = parse_iso_timestamp(prev_ts_raw)

    if remote_ts and prev_ts:
        if remote_ts > prev_ts:
            return True, f"newer lastModified ({remote_ts_raw} > {prev_ts_raw})"
        if remote_ts < prev_ts:
            if not verified_artifact(variant_dir, previous):
                raise ValueError("Current APK is missing or damaged; refusing older remote APK")
            return False, f"remote build ({remote_ts_raw}) is not newer than recorded ({prev_ts_raw})"
    elif remote_ts_raw != prev_ts_raw:
        raise ValueError("Cannot safely compare remote and cached APK timestamps")

    remote_sha1 = (remote.get("sha1") or "").lower()
    prev_sha1 = (previous.get("sha1") or "").lower()
    if remote_sha1 and prev_sha1 and remote_sha1 != prev_sha1:
        return True, f"sha1 changed ({prev_sha1} -> {remote_sha1})"

    remote_folder = remote.get("software_folder")
    prev_folder = previous.get("software_folder")
    if remote_folder and prev_folder and remote_folder != prev_folder:
        return True, f"software_folder changed ({prev_folder} -> {remote_folder})"

    if any(remote.get(key) != previous.get(key) for key in ("filename", "download_url", "size", "sha1", "sha2")):
        return True, "artifact identity changed"
    if not verified_artifact(variant_dir, previous):
        return True, "cached APK missing or checksum mismatch"
    return False, f"already up to date ({filename}, lastModified={remote_ts_raw})"


def atomic_write_json(target_path: Path, data: dict) -> None:
    payload = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".latest_build_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_provision_cmd(
    args: argparse.Namespace,
    variant: str,
    apk_path: Optional[Path] = None,
    device_id: Optional[str] = None,
    state_file: Optional[Path] = None,
    excluded_ids: Optional[list[str]] = None,
) -> list[str]:
    provision_script = Path(__file__).resolve().parent / "provision_device.py"
    cmd = [
        sys.executable,
        str(provision_script),
        "--helios-variant",
        variant,
    ]
    if apk_path is not None:
        cmd.extend(["--apk-path", str(apk_path)])
    if device_id:
        cmd.extend(["--device-id", device_id])
    if excluded_ids:
        for eid in excluded_ids:
            cmd.extend(["--exclude-device-id", eid])
    if state_file:
        cmd.extend(["--state-file", str(state_file), "--managed-lease"])
    if args.check_build:
        cmd.append("--check-build")
    else:
        cmd.append("--skip-build-check")
    if args.skip_apk_install:
        cmd.append("--skip-apk-install")
    if args.device:
        for dev in args.device:
            cmd.extend(["--device", dev])
    if getattr(args, "devices_file", None):
        cmd.extend(["--devices-file", args.devices_file])
    if args.farm_url:
        cmd.extend(["--farm-url", args.farm_url])
    if args.insecure:
        cmd.append("--insecure")
    return cmd


def build_benchmark_cmd(
    args: argparse.Namespace,
    variant: str,
    device_id: Optional[str] = None,
    keep_lease: bool = False,
    state_file: Optional[Path] = None,
    checkpoint: Optional[Path] = None,
) -> list[str]:
    bench_script = Path(__file__).resolve().parent / "run_qira_benchmark.py"
    cmd = [
        sys.executable,
        str(bench_script),
        "--variant",
        variant,
    ]
    if device_id:
        cmd.extend(["--device-id", device_id])
    if args.profile_id:
        cmd.extend(["--profile-id", args.profile_id])
    if args.qira_url:
        cmd.extend(["--qira-url", args.qira_url])
    if args.farm_url:
        cmd.extend(["--farm-url", args.farm_url])
    if args.insecure:
        cmd.append("--insecure")
    if keep_lease:
        cmd.append("--keep-lease")
    if not getattr(args, "auto_approve_consent", True):
        cmd.append("--no-auto-approve-consent")
    if state_file:
        cmd.extend(["--state-file", str(state_file)])
    if checkpoint:
        cmd.extend(["--checkpoint", str(checkpoint)])
    return cmd


def log_subprocess_output(label: str, output: str, logger: logging.Logger) -> None:
    for line in output.splitlines():
        stripped = line.strip()
        if stripped:
            logger.info("[%s] %s", label, stripped)


def read_checkpoint(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def artifact_identity(base_dir: Path, variants: list[str]) -> dict:
    return {
        variant: {key: meta.get(key) for key in ("download_url", "sha1", "sha2", "size", "lastModified")}
        for variant in variants
        if (meta := read_checkpoint(base_dir / variant / "latest_build.json"))
    }


def run_step(cmd: list[str], label: str, logger: logging.Logger, observe=None, *, lock_fds=()) -> int:
    logger.info("Running %s", label)
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        pass_fds=lock_fds,
    ) as proc:
        try:
            for line in proc.stdout:
                log_subprocess_output(label, line, logger)
                if observe:
                    observe(line)
            code = proc.wait()
        except BaseException:
            proc.terminate()
            raise
    if code:
        logger.error("%s failed with exit code %d.", label, code)
    return code


def run_benchmark_pipeline(args, base_dir, variants, results, pipeline, journal, logger, report):
    # Import only for device work; download-only runs still work with the system Python.
    if __package__:
        from . import run_qira_benchmark as runner
        from . import qira_setup
    else:
        import run_qira_benchmark as runner
        import qira_setup

    identity = artifact_identity(base_dir, variants)
    profile = (args.profile_id or os.getenv("QIRA_BENCHMARKS_PROFILE_ID", "")).strip()
    endpoint = (args.qira_url or os.getenv("QIRA_BENCHMARKS_URL", "")).strip().rstrip("/")
    key = [identity, profile, endpoint]
    job = journal.get("job")
    if not job and identity == journal["baseline"] and not args.force_benchmark:
        return "no_change", 0
    runner.validate_environment(endpoint, profile, args.farm_url)
    if job and job.get("complete") and not job.get("keep_lease"):
        runner.release_managed_lease(base_dir / "runs" / job["id"] / "lease.json",
                                     args.farm_url, args.insecure, logger)
    if not job or (job.get("complete") and (job["key"] != key or args.force_benchmark)):
        job = {"id": uuid.uuid4().hex, "key": key}
        journal["job"] = job
        atomic_write_json(pipeline, journal)
    elif job.get("complete"):
        return "no_change", 0
    elif job["key"] != key:
        raise RuntimeError("Pending benchmark inputs changed; reconcile the previous job before replacing it")

    directory = base_dir / "runs" / job["id"]
    directory.mkdir(parents=True, exist_ok=True)
    lease_file = directory / "lease.json"
    lock_fds = getattr(args, "lock_fds", ())

    def verified_completion(record, variant, handoff):
        expected = read_checkpoint(handoff)
        return (record.get("state") == "completed" and bool(record.get("run_id"))
                and bool(expected.get("device_id")) and record.get("device_id") == expected["device_id"]
                and record.get("variant") == expected.get("helios_variant") == variant)

    remaining = []
    for variant in variants:
        checkpoint = directory / f"{variant}.benchmark.json"
        saved = read_checkpoint(checkpoint)
        if saved.get("state") == "completed" and not verified_completion(
            saved, variant, directory / f"{variant}.provision.json"
        ):
            raise RuntimeError(f"Completed checkpoint does not match the provisioning receipt for {variant}")
        if saved.get("state") not in {"completed", "skipped_signature_mismatch"} or saved.get("adapter_connected"):
            remaining.append((variant, checkpoint))
    for variant, _ in remaining:
        path = results[variant][2]
        if path is None or not path.is_file():
            raise RuntimeError(f"No verified APK for {variant}")

    global_setup_errors = frozenset({
        "setup_config_missing",
        "setup_config_invalid",
        "harness_unavailable",
        "login_credentials_required",
        "credentials_transport_blocked",
    })
    failed_devices: list[str] = []

    def abandon_attempt(variant, device, reason, *records):
        if not device or device in failed_devices:
            return False
        lease = read_checkpoint(lease_file)
        if lease.get("state") != "allocated" or lease.get("device_id") != device:
            return False
        atomic_write_json(directory / f"{variant}.attempt-{uuid.uuid4().hex}.json", {
            "variant": variant, "device_id": device, "reason": reason,
            "records": {path.name: read_checkpoint(path) for path in records},
        })
        runner.release_managed_lease(lease_file, args.farm_url, args.insecure, logger)
        failed_devices.append(device)
        logger.warning("Device %s failed (%s); trying the next priority slot for %s", device, reason, variant)
        return True

    try:
        for idx, (variant, checkpoint) in enumerate(remaining):
            failed_devices.clear()
            signature_mismatch_devices: list[str] = []
            handoff = directory / f"{variant}.provision.json"
            setup_status = directory / f"{variant}.setup.json"
            while True:
                state = read_checkpoint(checkpoint)
                lease = read_checkpoint(lease_file)
                if lease and lease.get("state") != "allocated":
                    raise RuntimeError(f"Allocation outcome unknown; reconcile {lease_file} before retrying")
                device = lease.get("device_id")
                is_unresolved = (
                    state.get("state") in runner.UNRESOLVED_STATES
                    or state.get("adapter_connected")
                )
                if state.get("state") != "completed" and not is_unresolved:
                    if device and not runner.lease_valid(lease, 300):
                        runner.release_managed_lease(lease_file, args.farm_url, args.insecure, logger)
                        device = None
                    cmd = build_provision_cmd(
                        args, variant, results[variant][2], device, handoff,
                        excluded_ids=None if device else failed_devices,
                    )
                    cmd.extend(["--lease-file", str(lease_file), "--lease-ttl", "18000",
                                "--setup-status-file", str(setup_status)])
                    setup_status.unlink(missing_ok=True)
                    handoff.unlink(missing_ok=True)

                    def observe_setup(line):
                        if line.rstrip().endswith("Qira setup: checking_qira_session"):
                            report("checking_qira_session", variant)

                    prov_rc = run_step(cmd, f"provision_device:{variant}", logger, observe_setup, lock_fds=lock_fds)
                    if prov_rc:
                        if prov_rc == 2:
                            has_release_fallback = any(v == "release" for v, _ in remaining[idx + 1:])
                            if variant == "debug" and signature_mismatch_devices and has_release_fallback:
                                logger.warning(
                                    "All available devices rejected 'debug' APK signature "
                                    "(INSTALL_FAILED_UPDATE_INCOMPATIBLE on %s); falling back to 'release'.",
                                    ", ".join(signature_mismatch_devices),
                                )
                                atomic_write_json(checkpoint, {
                                    "variant": variant,
                                    "state": "skipped_signature_mismatch",
                                    "failed_devices": list(signature_mismatch_devices),
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                })
                                break
                            return "no_device_available", 1
                        setup_info = read_checkpoint(setup_status)
                        setup_result = setup_info.get("state")
                        if setup_result in global_setup_errors:
                            return setup_result, 1
                        lease_after = read_checkpoint(lease_file)
                        if lease_after and lease_after.get("state") != "allocated":
                            return "allocation_unresolved", 1
                        if (setup_info.get("failure_class") == "device"
                                and setup_info.get("device_id") == lease_after.get("device_id")):
                            has_release_fallback = any(v == "release" for v, _ in remaining[idx + 1:])
                            if variant == "debug" and setup_result == "apk_signature_mismatch" and has_release_fallback:
                                logger.warning(
                                    "Device %s rejected 'debug' APK signature (INSTALL_FAILED_UPDATE_INCOMPATIBLE); "
                                    "keeping lease and falling back to 'release' on the same device.",
                                    lease_after["device_id"],
                                )
                                atomic_write_json(checkpoint, {
                                    "variant": variant,
                                    "state": "skipped_signature_mismatch",
                                    "failed_devices": [lease_after["device_id"]],
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                })
                                break
                            if abandon_attempt(variant, lease_after.get("device_id"),
                                               setup_result, setup_status, handoff):
                                if setup_result == "apk_signature_mismatch" and lease_after.get("device_id"):
                                    signature_mismatch_devices.append(lease_after["device_id"])
                                continue
                        return setup_result or "install_failed", 1

                    receipt = read_checkpoint(handoff)
                    device = read_checkpoint(lease_file).get("device_id")
                    if (not device or receipt.get("device_id") != device or receipt.get("helios_variant") != variant
                            or not receipt.get("installed") or receipt.get("qira_setup_state") not in qira_setup.READY):
                        raise RuntimeError(f"Invalid provisioning receipt for {variant}")

                cmd = build_benchmark_cmd(args, variant, device, state_file=handoff, checkpoint=checkpoint)
                def observe(line):
                    # The child commits pairing/consent state before logging its
                    # next step. Read its checkpoint instead of parsing API text.
                    if "Open Farm viewer for " in line:
                        phase = read_checkpoint(checkpoint).get("state")
                        if phase in runner.OPERATOR_STATES:
                            report(phase, variant)
                    elif "Benchmark started (run_id=" in line:
                        report("benchmark_running", variant)

                bench_rc = run_step(cmd, f"run_qira_benchmark:{variant}", logger, observe, lock_fds=lock_fds)
                bench_record = read_checkpoint(checkpoint)
                st = bench_record.get("state")
                if st == "completed":
                    if not verified_completion(bench_record, variant, handoff) or bench_record.get("device_id") != device:
                        return "completion_identity_mismatch", 1
                    if bench_record.get("adapter_connected"):
                        return "benchmark_cleanup_pending", 1
                    break
                if st in runner.UNRESOLVED_STATES or bench_record.get("adapter_connected"):
                    return (st if st in runner.UNRESOLVED_STATES else "benchmark_cleanup_pending"), 1
                if bench_rc:
                    if (st != "completed" and bench_record.get("failure_class") == "device"
                            and bench_record.get("device_id") == device
                            and abandon_attempt(variant, device, bench_record.get("failure_reason"),
                                                checkpoint, handoff, setup_status)):
                        checkpoint.unlink(missing_ok=True)
                        handoff.unlink(missing_ok=True)
                        continue
                    return bench_record.get("failure_reason") or "benchmark_failed", 1
                return "benchmark_completion_missing", 1
        job["complete"] = True
        job["keep_lease"] = args.keep_lease
        journal["baseline"] = identity
        atomic_write_json(pipeline, journal)
        return "completed", 0
    finally:
        unresolved = any(
            entry.get("state") in runner.UNRESOLVED_STATES or entry.get("adapter_connected")
            for variant in variants
            for entry in [read_checkpoint(directory / f"{variant}.benchmark.json")]
        )
        lease = read_checkpoint(lease_file)
        if unresolved or (lease and lease.get("state") != "allocated"):
            logger.warning("Retaining lease until the remote run is reconciled")
        elif not (job.get("complete") and args.keep_lease):
            original = sys.exc_info()[1]
            try:
                runner.release_managed_lease(lease_file, args.farm_url, args.insecure, logger)
            except Exception:
                logger.exception("Lease cleanup failed; retained the checkpoint for recovery")
                if original is None:
                    raise


def sync_single_variant(
    variant: str,
    adrive_cmd: list[str],
    args: argparse.Namespace,
    base_dir: Path,
    logger: logging.Logger,
) -> tuple[bool, bool, Optional[Path]]:
    variant_dir = base_dir / variant
    variant_dir.mkdir(parents=True, exist_ok=True)

    state_file = variant_dir / "latest_build.json"
    variant_log_file = variant_dir / "sync.log"
    variant_handler = logging.FileHandler(variant_log_file, mode="a", encoding="utf-8")
    variant_handler.setFormatter(
        logging.Formatter(fmt="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(variant_handler)

    try:
        logger.info("--- Syncing Helios APK (variant=%s, dir=%s) ---", variant, variant_dir)
        find_cmd = build_find_cmd(adrive_cmd, args, variant)
        logger.info("Running discovery command: %s", " ".join(find_cmd))

        find_proc = subprocess.run(
            find_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if find_proc.stderr:
            log_subprocess_output(f"adrive find-latest-apk:{variant}", find_proc.stderr, logger)

        if find_proc.returncode != 0:
            logger.error(
                "adrive find-latest-apk (%s) failed with exit code %d. Aborting variant without state changes.",
                variant,
                find_proc.returncode,
            )
            return False, False, None

        raw_json = find_proc.stdout.strip()
        try:
            remote_meta = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            logger.error("Failed to parse JSON from adrive find-latest-apk (%s): %s", variant, exc)
            logger.error("Raw stdout: %s", raw_json)
            return False, False, None

        if not isinstance(remote_meta, dict):
            logger.error(
                "Expected JSON object from adrive find-latest-apk (%s), got %s.",
                variant,
                type(remote_meta).__name__,
            )
            return False, False, None

        logger.info(
            "Latest remote APK (%s): filename=%s, folder=%s, size=%s, lastModified=%s, sha1=%s",
            variant,
            remote_meta.get("filename"),
            remote_meta.get("software_folder"),
            remote_meta.get("size"),
            remote_meta.get("lastModified"),
            remote_meta.get("sha1"),
        )

        if not args.as_json:
            logger.info(
                "Summary (%s): %s (%s bytes) from %s",
                variant,
                remote_meta.get("filename"),
                remote_meta.get("size"),
                remote_meta.get("software_folder"),
            )

        previous_state = read_checkpoint(state_file) or None
        target_file = artifact_path(variant_dir, remote_meta.get("filename"))
        if remote_meta.get("variant") != variant or int(remote_meta.get("size") or 0) <= 0:
            raise ValueError("Discovery returned unexpected variant or missing APK size")
        download_needed, reason = should_download(remote_meta, previous_state, variant_dir)
        if not download_needed:
            logger.info("No download needed for %s: %s.", variant, reason)
            return True, False, verified_artifact(variant_dir, previous_state)

        logger.info("Download triggered for %s: %s.", variant, reason)
        new_state = dict(remote_meta)
        with tempfile.TemporaryDirectory(prefix=".download-", dir=variant_dir) as stage:
            dl_cmd = build_download_cmd(adrive_cmd, args, Path(stage))
            receipt = Path(stage) / "download.json"
            receipt.write_text(raw_json, encoding="utf-8")
            dl_cmd[dl_cmd.index("--from-json") + 1] = str(receipt)
            if run_step(dl_cmd, f"adrive download:{variant}", logger, lock_fds=getattr(args, "lock_fds", ())):
                return False, False, None
            staged = verified_artifact(Path(stage), remote_meta, allow_missing_digest=True)
            if staged is None:
                logger.error("Staged APK failed size or checksum verification for %s", variant)
                return False, False, None
            if not (new_state.get("sha1") or new_state.get("sha2")):
                new_state["local_sha256"] = digest(staged)
            os.replace(staged, target_file)
        new_state["local_path"] = str(target_file)
        new_state["synced_at"] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(state_file, new_state)
        logger.info("Updated state JSON for %s at %s.", variant, state_file)
        return True, True, target_file
    finally:
        logger.removeHandler(variant_handler)
        variant_handler.close()


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    base_dir = Path(args.base_dir).expanduser().resolve()
    base_dir.mkdir(parents=True, exist_ok=True)

    variants_to_sync = list(ALL_SYNC_VARIANTS) if args.variant == "all" else [args.variant]
    log_file = (
        base_dir / "sync.log"
        if args.variant == "all"
        else base_dir / args.variant / "sync.log"
    )
    log_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file = base_dir / ".sync.lock"
    logger = setup_logger(log_file)

    logger.info(
        "=== Starting Helios APK sync (variants=%s, base_dir=%s) ===",
        ",".join(variants_to_sync),
        base_dir,
    )

    is_automatic = args.cron or not sys.stdin.isatty()
    priority_lock_path = Path(args.priority_lock).expanduser().resolve()
    def finish(state, code=0):
        logger.log(logging.ERROR if code else logging.INFO, "Helios outcome: %s", state)
        atomic_write_json(base_dir / "last_run.json", {
            "state": state, "exit_code": code, "variant": args.variant,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        return code

    with ExitStack() as locks:
        args.lock_fds = ()
        if fcntl is None and is_automatic:
            return finish("locking_unavailable", 1)
        if fcntl is not None:
            try:
                root_lock = locks.enter_context(lock_file.open("a"))
                fcntl.flock(root_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                args.lock_fds += (root_lock.fileno(),)
            except BlockingIOError:
                logger.info("Helios deferred: another run holds the cache lock")
                return 0  # Do not overwrite the active run's status.
        try:
            if is_automatic:
                priority_lock_path.parent.mkdir(parents=True, exist_ok=True)
                priority = locks.enter_context(priority_lock_path.open("a"))
                try:
                    fcntl.flock(priority, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    args.lock_fds += (priority.fileno(),)
                except BlockingIOError:
                    return finish("deferred_android_sync")

            pipeline = base_dir / f"pipeline_{args.variant}.json"
            journal = read_checkpoint(pipeline)
            if not journal:
                baseline = artifact_identity(base_dir, variants_to_sync)
                journal = {"baseline": baseline, "install_baseline": baseline.copy()}
                atomic_write_json(pipeline, journal)
            job = journal.get("job", {})
            bench = args.provision and args.benchmark and not args.skip_apk_install
            if bench:
                if __package__:
                    from .provision_device import load_env_files
                else:
                    from provision_device import load_env_files
                load_env_files()
            for other in base_dir.glob("pipeline_*.json"):
                if other == pipeline:
                    continue
                pending = read_checkpoint(other).get("job", {})
                if pending and not pending.get("complete"):
                    logger.error("Resume the pending pipeline in %s before running a different variant scope", other)
                    return finish("blocked_pending_pipeline", 1)
            if job and not job.get("complete") and not bench:
                logger.error("Resume the pending benchmark before changing the pipeline mode")
                return finish("blocked_pending_pipeline", 1)
            atomic_write_json(base_dir / "last_run.json", {"state": "running", "variant": args.variant})
            if bench and job and not job.get("complete"):
                # Resume before discovery so a new publication cannot replace an unfinished pair.
                results = {}
                for variant in variants_to_sync:
                    directory = base_dir / variant
                    meta = read_checkpoint(directory / "latest_build.json")
                    results[variant] = (True, False, verified_artifact(directory, meta))
            else:
                adrive_cmd = resolve_adrive_cmd(args.adrive_bin)
                results = {
                    variant: sync_single_variant(variant, adrive_cmd, args, base_dir, logger)
                    for variant in variants_to_sync
                }
            if not all(ok for ok, _, _ in results.values()):
                return finish("sync_failed", 1)
            if bench:
                def report(state, variant):
                    atomic_write_json(base_dir / "last_run.json", {"state": state, "variant": variant})

                return finish(*run_benchmark_pipeline(
                    args, base_dir, variants_to_sync, results, pipeline, journal, logger, report
                ))
            if args.provision and (not args.skip_apk_install or args.check_build):
                installed = journal.setdefault("install_baseline", journal["baseline"].copy())
                current = artifact_identity(base_dir, variants_to_sync)
                for variant, (_, _, apk_path) in results.items():
                    if installed.get(variant) != current.get(variant):
                        if run_step(build_provision_cmd(args, variant, apk_path),
                                    f"provision_device:{variant}", logger, lock_fds=args.lock_fds):
                            return finish("install_failed", 1)
                        if not args.skip_apk_install:
                            installed[variant] = current[variant]
                            atomic_write_json(pipeline, journal)
            return finish("completed" if any(result[1] for result in results.values()) else "no_change")
        except (Exception, KeyboardInterrupt) as exc:
            logger.error("Helios stopped: %s", exc or type(exc).__name__)
            return finish("failed", 1)


if __name__ == "__main__":
    sys.exit(main())
