#!/usr/bin/env python3
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Optional

if __package__:
    from .artifact_cache import artifact_path, digest, verified_artifact
else:
    from artifact_cache import artifact_path, digest, verified_artifact

try:
    import fcntl
except ImportError:  # Windows fallback for local syntax/help checks
    fcntl = None

DEVICES = (
    {"name": "makalu", "alias": "parker", "repo": "makalu_US"},
    {"name": "leap", "alias": "Orion", "repo": "leap_US"},
    {"name": "wukong", "alias": "Zeus", "repo": "wukong_US"},
)

DEFAULT_BASE_DIR = "~/artifacts/android"
DEFAULT_PRIORITY_LOCK = "~/artifacts/.android_sync_priority.lock"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Check adrive find-latest for newer Android fastboot builds across "
            "makalu (parker), leap (Orion), and wukong (Zeus), download them into "
            "~/artifacts/android/<device>/<variant>/, verify size, and delete old builds."
        )
    )
    # Flags matching `adrive find-latest`
    parser.add_argument(
        "--variant",
        default=None,
        help="Build variant to match (e.g. userdebug, user, secure; default: adrive userdebug/user fallback)",
    )
    parser.add_argument(
        "--pattern",
        default=None,
        help="Filename glob pattern (forwarded to adrive find-latest)",
    )
    parser.add_argument(
        "--path",
        default=None,
        help="Subpath under Android version folder (forwarded to adrive find-latest)",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Artifactory base URL (forwarded to adrive)",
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
        help="Accepted for parity with adrive find-latest (JSON is always used internally)",
    )
    parser.add_argument(
        "--text",
        dest="as_json",
        action="store_false",
        help="Accepted for parity with adrive find-latest; also prints a human summary",
    )

    # Multi-device & watcher-specific flags
    parser.add_argument(
        "--device",
        action="append",
        default=None,
        help="Device name, alias, or repo to sync (repeatable or comma-separated; defaults to all 3)",
    )
    parser.add_argument(
        "--base-dir",
        default=DEFAULT_BASE_DIR,
        help=f"Root directory for Android artifacts, state JSON, and logs (default: {DEFAULT_BASE_DIR})",
    )
    parser.add_argument(
        "--priority-lock",
        default=DEFAULT_PRIORITY_LOCK,
        help=f"Shared priority lock file path (default: {DEFAULT_PRIORITY_LOCK})",
    )
    parser.add_argument(
        "--adrive-bin",
        default=None,
        help="Explicit path to the adrive executable (auto-detected if omitted)",
    )
    return parser.parse_args(argv)


def create_formatter() -> logging.Formatter:
    return logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def setup_logger(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("android_build_sync")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = create_formatter()

    file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger


def resolve_devices(selected: Optional[list[str]]) -> list[dict]:
    if not selected:
        return list(DEVICES)

    tokens: list[str] = []
    for item in selected:
        for part in item.split(","):
            tok = part.strip().lower()
            if tok:
                tokens.append(tok)

    matched: list[dict] = []
    for tok in tokens:
        found = None
        for dev in DEVICES:
            if tok in (dev["name"].lower(), dev["alias"].lower(), dev["repo"].lower()):
                found = dev
                break
        if found is None:
            valid = ", ".join(f"{d['name']} ({d['alias']} / {d['repo']})" for d in DEVICES)
            raise ValueError(f"Unknown device '{tok}'. Valid devices: {valid}")
        if found not in matched:
            matched.append(found)
    return matched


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
    repo: str,
) -> list[str]:
    cmd = [*adrive_cmd]
    if args.url:
        cmd.extend(["--url", args.url])
    cmd.extend(["--repo", repo])
    if args.android_version:
        cmd.extend(["--android-version", args.android_version])

    cmd.extend(["find-latest", "--json"])
    if args.variant:
        cmd.extend(["--variant", args.variant])
    if args.pattern:
        cmd.extend(["--pattern", args.pattern])
    if args.path:
        cmd.extend(["--path", args.path])
    return cmd


def build_download_cmd(
    adrive_cmd: list[str],
    args: argparse.Namespace,
    repo: str,
    out_dir: Path,
) -> list[str]:
    cmd = [*adrive_cmd]
    if args.url:
        cmd.extend(["--url", args.url])
    cmd.extend(["--repo", repo])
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


def load_state(state_file: Path) -> Optional[dict]:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        raise ValueError(f"Expected a JSON object in {state_file}")
    except FileNotFoundError:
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
                raise ValueError("Current build is missing or damaged; refusing older remote build")
            return False, f"remote build ({remote_ts_raw}) is not newer than recorded ({prev_ts_raw})"
    elif remote_ts_raw != prev_ts_raw:
        raise ValueError("Cannot safely compare remote and cached build timestamps")

    remote_sha1 = (remote.get("sha1") or "").lower()
    prev_sha1 = (previous.get("sha1") or "").lower()
    if remote_sha1 and prev_sha1 and remote_sha1 != prev_sha1:
        return True, f"sha1 changed ({prev_sha1} -> {remote_sha1})"

    remote_folder = remote.get("build_folder")
    prev_folder = previous.get("build_folder")
    if remote_folder and prev_folder and remote_folder != prev_folder:
        return True, f"build_folder changed ({prev_folder} -> {remote_folder})"

    if any(remote.get(key) != previous.get(key) for key in ("filename", "download_url", "size", "sha1", "sha2")):
        return True, "artifact identity changed"
    if not verified_artifact(variant_dir, previous):
        return True, "cached build missing or checksum mismatch"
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


def cleanup_previous_build(
    previous_state: Optional[dict],
    new_file: Path,
    variant_dir: Path,
    logger: logging.Logger,
) -> None:
    if not previous_state:
        return

    candidate = artifact_path(variant_dir, previous_state.get("filename"))
    recorded = previous_state.get("local_path")
    if recorded and Path(recorded).resolve() != candidate.resolve():
        raise ValueError("Previous build path does not match its variant cache")
    if candidate == new_file:
        return
    try:
        old_size = candidate.stat().st_size
        if not candidate.is_file() or old_size != int(previous_state.get("size") or 0):
            raise ValueError(f"Previous build no longer matches recorded size: {candidate}")
        candidate.unlink()
    except FileNotFoundError:
        return
    logger.info("Deleted previous build %s (freed %d bytes).", candidate, old_size)


def log_subprocess_output(label: str, output: str, logger: logging.Logger) -> None:
    for line in output.splitlines():
        stripped = line.strip()
        if stripped:
            logger.info("[%s] %s", label, stripped)


def sync_device(
    device: dict,
    adrive_cmd: list[str],
    args: argparse.Namespace,
    base_dir: Path,
    logger: logging.Logger,
) -> bool:
    dev_name = device["name"]
    dev_alias = device["alias"]
    dev_repo = device["repo"]

    logger.info(
        "--- Checking device '%s' (alias=%s, repo=%s) ---",
        dev_name,
        dev_alias,
        dev_repo,
    )
    find_cmd = build_find_cmd(adrive_cmd, args, dev_repo)
    logger.info("Running discovery command: %s", " ".join(find_cmd))

    find_proc = subprocess.run(
        find_cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if find_proc.stderr:
        log_subprocess_output(f"adrive find-latest:{dev_name}", find_proc.stderr, logger)

    if find_proc.returncode != 0:
        logger.error(
            "adrive find-latest failed for %s (repo=%s) with exit code %d.",
            dev_name,
            dev_repo,
            find_proc.returncode,
        )
        return False

    raw_json = find_proc.stdout.strip()
    try:
        remote_meta = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse JSON for %s: %s", dev_name, exc)
        logger.error("Raw stdout: %s", raw_json)
        return False

    if not isinstance(remote_meta, dict):
        logger.error("Expected JSON object for %s, got %s.", dev_name, type(remote_meta).__name__)
        return False

    resolved_variant = (remote_meta.get("variant") or args.variant or "userdebug").strip().lower()
    variant_dir = artifact_path(base_dir / dev_name, resolved_variant)
    variant_dir.mkdir(parents=True, exist_ok=True)

    device_log_file = variant_dir / "sync.log"
    device_handler = logging.FileHandler(device_log_file, mode="a", encoding="utf-8")
    device_handler.setFormatter(create_formatter())
    logger.addHandler(device_handler)

    stage = None
    try:
        logger.info(
            "Latest remote build for %s (%s): filename=%s, folder=%s, variant=%s, size=%s, lastModified=%s, sha1=%s",
            dev_name,
            dev_alias,
            remote_meta.get("filename"),
            remote_meta.get("build_folder"),
            resolved_variant,
            remote_meta.get("size"),
            remote_meta.get("lastModified"),
            remote_meta.get("sha1"),
        )

        if not args.as_json:
            logger.info(
                "Summary (%s): %s (%s bytes) from %s",
                dev_name,
                remote_meta.get("filename"),
                remote_meta.get("size"),
                remote_meta.get("build_folder"),
            )

        state_file = variant_dir / "latest_build.json"
        previous_state = load_state(state_file)
        if previous_state and previous_state.get("pending_cleanup"):
            cleanup_previous_build(previous_state["pending_cleanup"],
                                   artifact_path(variant_dir, previous_state["filename"]), variant_dir, logger)
            del previous_state["pending_cleanup"]
            atomic_write_json(state_file, previous_state)
        target_file = artifact_path(variant_dir, remote_meta.get("filename"))
        if int(remote_meta.get("size") or 0) <= 0:
            raise ValueError("Discovery did not provide a positive artifact size")
        download_needed, reason = should_download(remote_meta, previous_state, variant_dir)
        if not download_needed:
            logger.info("No download needed for %s: %s.", dev_name, reason)
            return True

        logger.info("Download triggered for %s: %s.", dev_name, reason)
        stage = tempfile.TemporaryDirectory(prefix=".download-", dir=variant_dir)
        staging_dir = Path(stage.name)
        dl_cmd = build_download_cmd(adrive_cmd, args, dev_repo, staging_dir)
        logger.info("Running download command: %s", " ".join(dl_cmd))

        receipt = staging_dir / "download.json"
        receipt.write_text(raw_json, encoding="utf-8")
        dl_cmd[dl_cmd.index("--from-json") + 1] = str(receipt)
        with subprocess.Popen(dl_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", pass_fds=getattr(args, "lock_fds", ())) as proc:
            try:
                for line in proc.stdout:
                    log_subprocess_output(f"adrive download:{dev_name}", line, logger)
                download_code = proc.wait()
            except BaseException:
                proc.terminate()
                raise

        if download_code != 0:
            logger.error(
                "adrive download failed for %s with exit code %d. Old build and state JSON preserved.",
                dev_name,
                download_code,
            )
            return False

        staged = verified_artifact(staging_dir, remote_meta, allow_missing_digest=True)
        if not staged:
            logger.error(
                "Download reported success for %s, but %s does not exist. Old build and state JSON preserved.",
                dev_name,
                target_file,
            )
            return False

        expected_size = int(remote_meta.get("size") or 0)
        actual_size = staged.stat().st_size
        if expected_size > 0 and actual_size != expected_size:
            logger.error(
                "Size verification failed for %s: actual=%d bytes, expected=%d bytes. Old build and state JSON preserved.",
                target_file,
                actual_size,
                expected_size,
            )
            return False

        logger.info(
            "Download confirmed complete for %s: %s (%d bytes == expected %d bytes).",
            dev_name,
            target_file,
            actual_size,
            expected_size,
        )

        new_state = dict(remote_meta)
        if not (new_state.get("sha1") or new_state.get("sha2")):
            new_state["local_sha256"] = digest(staged)
        os.replace(staged, target_file)
        new_state["device_name"] = dev_name
        new_state["device_alias"] = dev_alias
        new_state["local_path"] = str(target_file)
        new_state["synced_at"] = datetime.now(timezone.utc).isoformat()
        if previous_state and previous_state.get("filename") != new_state["filename"]:
            new_state["pending_cleanup"] = previous_state
        atomic_write_json(state_file, new_state)
        logger.info("Updated state JSON for %s at %s.", dev_name, state_file)

        if "pending_cleanup" in new_state:
            cleanup_previous_build(new_state["pending_cleanup"], target_file, variant_dir, logger)
            del new_state["pending_cleanup"]
            atomic_write_json(state_file, new_state)
        return True
    finally:
        if stage:
            stage.cleanup()
        logger.removeHandler(device_handler)
        device_handler.close()


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    base_dir = Path(args.base_dir).expanduser().resolve()
    base_dir.mkdir(parents=True, exist_ok=True)

    logger = setup_logger(base_dir / "sync.log")
    devices = resolve_devices(args.device)

    priority_lock_path = Path(args.priority_lock).expanduser().resolve()
    priority_lock_path.parent.mkdir(parents=True, exist_ok=True)

    logger.info(
        "=== Starting Android build sync (devices=%s, base_dir=%s) ===",
        ", ".join(d["name"] for d in devices),
        base_dir,
    )

    lock_fd = None
    args.lock_fds = ()
    if fcntl is not None:
        lock_fd = open(priority_lock_path, "a", encoding="utf-8")
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            args.lock_fds = (lock_fd.fileno(),)
            logger.info("Acquired priority lock at %s.", priority_lock_path)
        except BlockingIOError:
            logger.warning("Artifact pipeline is busy (%s); deferring Android sync.", priority_lock_path)
            lock_fd.close()
            return 0

    try:
        adrive_cmd = resolve_adrive_cmd(args.adrive_bin)
        all_ok = True
        for device in devices:
            try:
                ok = sync_device(device, adrive_cmd, args, base_dir, logger)
            except Exception:
                logger.exception("Android sync failed for %s", device["name"])
                ok = False
            if not ok:
                all_ok = False

        if all_ok:
            logger.info("=== Android build sync finished (all devices succeeded) ===")
            return 0
        logger.error("=== Android build sync finished with errors ===")
        return 1
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fd.close()


if __name__ == "__main__":
    sys.exit(main())
