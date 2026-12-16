#!/usr/bin/env python3
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Optional
from urllib.parse import quote

import requests
import urllib3

if __package__:
    from . import qira_setup
else:
    import qira_setup

DEFAULT_DEVICES = (
    {"name": "roadstr", "aliases": ("roadstr",), "farm_ids": ("phone-f-02",)},
    {"name": "wukong", "aliases": ("wukong", "zeus"), "farm_ids": ("master-0139",)},
    {"name": "makalu", "aliases": ("makalu", "parker"), "farm_ids": ("master-0129", "master-0126", "master-0111")},
    {"name": "vantage", "aliases": ("vantage",), "farm_ids": ("phone-a-11", "phone-c-04")},
    {"name": "marvel", "aliases": ("marvel",), "farm_ids": ("phone-c-06",)},
)
DEFAULT_DEVICES_CONFIG = Path(__file__).resolve().parent / "devices.json"


def load_devices_config(config_path: str | Path | None = None) -> tuple[dict, ...]:
    explicit = config_path or os.getenv("DEVICES_CONFIG_FILE")
    path = Path(str(explicit)).expanduser() if explicit else DEFAULT_DEVICES_CONFIG
    if not path.is_file():
        if explicit:
            raise FileNotFoundError(f"Devices config file not found: {path}")
        return DEFAULT_DEVICES
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Devices config {path} must be a non-empty JSON array")
    loaded = []
    used_aliases, used_slots = set(), set()

    def normalized(value):
        if not isinstance(value, str) or not value.strip() or "," in value:
            raise ValueError(f"Device identifiers in {path} must be nonempty strings without commas")
        return value.strip().lower()

    def identifiers(values, field):
        if not isinstance(values, list) or not values:
            raise ValueError(f"Devices config {path}: '{field}' must be a non-empty array")
        items = tuple(normalized(value) for value in values)
        if len(set(items)) != len(items):
            raise ValueError(f"Devices config {path}: duplicate identifiers in '{field}'")
        return items

    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Devices config {path} entry #{idx} must be a JSON object")
        name = normalized(entry.get("name"))
        aliases = identifiers(entry.get("aliases", [name]), "aliases")
        farm_ids = identifiers(entry.get("farm_ids"), "farm_ids")
        selectors = {name, *aliases}
        if selectors & used_aliases or set(farm_ids) & used_slots:
            raise ValueError(f"Devices config {path}: conflicting family, alias, or Farm slot for '{name}'")
        used_aliases.update(selectors)
        used_slots.update(farm_ids)
        loaded.append({"name": name, "aliases": aliases, "farm_ids": farm_ids})
    if used_aliases & used_slots:
        raise ValueError(f"Devices config {path}: Farm IDs and family selectors overlap")
    return tuple(loaded)


DEFAULT_ANDROID_BASE_DIR = "~/artifacts/android"
DEFAULT_HELIOS_BASE_DIR = "~/artifacts/helios"
DEFAULT_PROVISION_LOG = "~/artifacts/provision/provision.log"
DEFAULT_PROVISION_STATE = "~/artifacts/provision/last_provision.json"
DEFAULT_LEASE_TTL_SEC = 3600


def _parse_env_file_fallback(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


def load_env_files() -> None:
    repo_env = Path(__file__).resolve().parent.parent / ".env"
    cwd_env = Path.cwd() / ".env"
    try:
        from dotenv import load_dotenv
    except ImportError:
        _parse_env_file_fallback(repo_env)
        _parse_env_file_fallback(cwd_env)
        return
    if repo_env.is_file():
        load_dotenv(dotenv_path=repo_env, override=False)
    load_dotenv(override=False)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Allocate a free wukong (Zeus), makalu (Parker), or leap (Orion) device "
            "from ADB Farm, optionally check/flash Android 17 build, install Helios APK, "
            "and disconnect ADB while keeping the lease on success (releasing only on error)."
        )
    )
    parser.add_argument(
        "--farm-url",
        default=None,
        help="ADB Farm base URL (overrides FARM_URL)",
    )
    parser.add_argument(
        "--farm-api-key",
        default=None,
        help="ADB Farm API key (overrides FARM_API_KEY)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        default=False,
        help="Disable TLS certificate verification for lab self-signed certs (or set FARM_TLS_INSECURE=true)",
    )
    parser.add_argument(
        "--lease-ttl",
        type=int,
        default=DEFAULT_LEASE_TTL_SEC,
        help=f"Device lease TTL in seconds (default: {DEFAULT_LEASE_TTL_SEC})",
    )
    parser.add_argument(
        "--device",
        action="append",
        default=None,
        help="Preferred device(s) or farm IDs (repeatable or comma-separated; defaults to scripts/devices.json order)",
    )
    parser.add_argument(
        "--devices-file",
        default=None,
        help="Path to JSON device priority config (overrides DEVICES_CONFIG_FILE and scripts/devices.json)",
    )
    parser.add_argument(
        "--exclude-device-id",
        action="append",
        default=None,
        help="ADB Farm device_id(s) to skip during priority selection (repeatable)",
    )
    parser.add_argument(
        "--device-id",
        default=None,
        help="Reuse an already-allocated ADB Farm device_id (skips /api/devices search and /alloc)",
    )
    parser.add_argument(
        "--helios-package",
        default=None,
        help="Android package name for Helios/ActionCore (env: HELIOS_PACKAGE; auto-detected if omitted)",
    )
    parser.add_argument(
        "--qira-package",
        default=None,
        help="Android package name for Qira app (env: QIRA_PACKAGE; auto-detected if omitted)",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_PROVISION_STATE,
        help=f"Output JSON file recording last provisioned device/versions (default: {DEFAULT_PROVISION_STATE})",
    )
    parser.add_argument("--managed-lease", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--lease-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--qira-setup", action="store_true",
                        help="Verify the Qira test account and finish sign-in if needed (automatic for managed benchmarks)")
    parser.add_argument("--setup-status-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--variant",
        default=None,
        help="Android build variant folder under ~/artifacts/android/<device>/ (auto-detected if omitted)",
    )
    parser.add_argument(
        "--android-base-dir",
        default=DEFAULT_ANDROID_BASE_DIR,
        help=f"Root directory for downloaded Android builds (default: {DEFAULT_ANDROID_BASE_DIR})",
    )
    parser.add_argument(
        "--helios-variant",
        default="release",
        help="Helios APK variant folder under ~/artifacts/helios/ (default: release)",
    )
    parser.add_argument(
        "--helios-base-dir",
        default=DEFAULT_HELIOS_BASE_DIR,
        help=f"Root directory for downloaded Helios APKs (default: {DEFAULT_HELIOS_BASE_DIR})",
    )
    parser.add_argument(
        "--apk-path",
        default=None,
        help="Explicit path to APK to install (defaults to latest_build.json under helios/<variant>/)",
    )
    parser.add_argument(
        "--log-file",
        default=DEFAULT_PROVISION_LOG,
        help=f"Append-only log file path (default: {DEFAULT_PROVISION_LOG})",
    )

    # Feature flags
    build_group = parser.add_mutually_exclusive_group()
    build_group.add_argument(
        "--skip-build-check",
        dest="check_build",
        action="store_false",
        default=False,
        help="Skip Android OS build check & fastboot flash (default)",
    )
    build_group.add_argument(
        "--check-build",
        dest="check_build",
        action="store_true",
        help="Check device Android 17 build props against latest_build.json and flash if older",
    )
    parser.add_argument(
        "--skip-apk-install",
        action="store_true",
        default=False,
        help="Skip installing the Helios APK",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Inspect device and build metadata without flashing or installing",
    )
    parser.add_argument(
        "--flash-cmd",
        default=None,
        help="Custom flash command to run inside the extracted fastboot directory",
    )
    return parser.parse_args(argv)


def setup_logger(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("provision_device")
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


def resolve_target_devices(
    selected: Optional[list[str]],
    devices: tuple[dict, ...] | None = None,
) -> list[dict]:
    if devices is None:
        devices = load_devices_config()
    if not selected:
        return list(devices)

    tokens: list[str] = []
    for item in selected:
        for part in item.split(","):
            tok = part.strip().lower()
            if tok:
                tokens.append(tok)

    matched: list[dict] = []
    for tok in tokens:
        found = None
        for dev in devices:
            if tok == dev["name"] or tok in dev["aliases"]:
                found = dev
                break
            if any(tok == fid.lower() for fid in dev.get("farm_ids", ())):
                found = {"name": dev["name"], "aliases": dev["aliases"], "farm_ids": (tok,)}
                break
        if found is None:
            valid = ", ".join(f"{d['name']} ({'/'.join(d['aliases'])})" for d in devices)
            raise ValueError(f"Unknown device '{tok}'. Valid devices: {valid}")
        if found not in matched:
            matched.append(found)
    return matched


def is_device_free(device_entry: dict) -> bool:
    if device_entry.get("allocated") or device_entry.get("leased") or device_entry.get("occupied"):
        return False
    if "allocated" not in device_entry and (
        device_entry.get("lease_owner") or device_entry.get("owner") or device_entry.get("lease_until")
    ):
        return False
    if device_entry.get("can_open") is False:
        return False
    state = str(device_entry.get("state") or device_entry.get("status") or "").strip().lower()
    if state in {"offline", "disconnected", "busy", "allocated", "leased", "reserved", "unavailable"}:
        return False
    if "online" in device_entry and not device_entry["online"]:
        return False
    return True


def _entry_ids(entry: dict) -> set[str]:
    return {
        str(entry.get(k)).strip().lower()
        for k in ("adb_id", "slot_id", "resource_id", "id")
        if entry.get(k)
    }


def summarize_farm_devices(devices_payload: object) -> str:
    items = (
        devices_payload.get("devices") or devices_payload.get("items") or []
        if isinstance(devices_payload, dict)
        else devices_payload
        if isinstance(devices_payload, list)
        else []
    )
    if not items:
        return "inventory empty (0 devices)"
    parts = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        parts.append(
            f"slot={entry.get('slot_id') or '-'} adb_id={entry.get('adb_id') or '-'} "
            f"resource_id={entry.get('resource_id') or '-'} codename={entry.get('codename') or '-'} "
            f"state={entry.get('state') or entry.get('status') or '-'} "
            f"allocated={bool(entry.get('allocated'))} free={is_device_free(entry)}"
        )
    return "; ".join(parts)


def canonical_slot(ids, devices=None, *, targets=None):
    if devices is None:
        devices = load_devices_config()
    ids = {value.strip().lower() for value in ids}
    matches = [(slot, dev["name"]) for dev in devices for slot in dev["farm_ids"] if slot in ids]
    matches = list(dict.fromkeys(matches))
    if len(matches) != 1:
        raise DeviceProvisionError("Farm entry does not resolve to exactly one registered slot")
    slot, family = matches[0]
    if targets is not None and not any(slot in dev["farm_ids"] for dev in targets):
        raise DeviceProvisionError("Farm entry does not resolve to a requested slot")
    return slot, family


def verify_slot_product(family, product, devices: tuple[dict, ...] | None = None):
    if devices is None:
        devices = load_devices_config()
    if any(dev["name"] == family and product in dev["aliases"] for dev in devices):
        return family
    raise DeviceProvisionError("ADB product does not match the registered Farm slot")


def match_farm_device(
    devices_payload: object,
    target_devices: list[dict],
    excluded_ids: Optional[set[str]] = None,
) -> Optional[tuple[dict, str]]:
    if isinstance(devices_payload, dict):
        items = devices_payload.get("devices") or devices_payload.get("items") or []
    elif isinstance(devices_payload, list):
        items = devices_payload
    else:
        return None

    blocked = {eid.strip().lower() for eid in (excluded_ids or set()) if eid and eid.strip()}

    for target in target_devices:
        farm_ids = target.get("farm_ids") or ()
        if farm_ids:
            for fid in farm_ids:
                fid_norm = fid.strip().lower()
                if fid_norm in blocked:
                    continue
                for entry in items:
                    if not isinstance(entry, dict) or not is_device_free(entry):
                        continue
                    eids = _entry_ids(entry)
                    if eids & blocked:
                        continue
                    if fid_norm in eids:
                        return entry, target["name"]
        else:
            aliases = target["aliases"]
            for entry in items:
                if not isinstance(entry, dict) or not is_device_free(entry):
                    continue
                if _entry_ids(entry) & blocked:
                    continue
                haystack = " ".join(
                    str(entry.get(k) or "")
                    for k in ("adb_id", "slot_id", "device", "product", "model", "codename", "name", "alias")
                ).lower()
                if any(alias in haystack for alias in aliases):
                    return entry, target["name"]
    return None


def extract_version_tokens(value: str) -> list[int]:
    return [int(num) for num in re.findall(r"\d+", value)]


def is_device_build_older(device_props: dict[str, str], local_meta: dict) -> tuple[bool, str]:
    local_folder = str(local_meta.get("build_folder") or "").strip()
    local_filename = str(local_meta.get("filename") or "").strip()

    prop_values = [
        device_props.get("ro.build.display.id", "").strip(),
        device_props.get("ro.build.id", "").strip(),
        device_props.get("ro.build.version.incremental", "").strip(),
    ]
    joined_props = " | ".join(v for v in prop_values if v)

    if not local_folder:
        return False, f"no local build_folder in latest_build.json (device props: {joined_props})"

    lower_folder = local_folder.lower()
    for val in prop_values:
        if val and lower_folder in val.lower():
            return False, f"device build '{val}' matches local '{local_folder}'"

    # Compare only the same build family and version format, never arbitrary digits.
    pattern = r"([a-z]\w*?)\.(\d+(?:\.\d+)*)"
    local = re.fullmatch(pattern, lower_folder)
    if local:
        versions = set()
        for value in prop_values:
            match = re.fullmatch(pattern, value.lower())
            if match and match[1] == local[1] and match[2].count(".") == local[2].count("."):
                versions.add(tuple(map(int, match[2].split("."))))
        if len(versions) == 1:
            installed, = versions
            expected = tuple(map(int, local[2].split(".")))
            return installed < expected, f"device build {installed} vs {expected} ({local_filename})"
    raise ValueError(f"Cannot safely order device build ({joined_props}) and '{local_folder}'")


def find_local_android_build(
    android_base_dir: Path,
    device_name: str,
    variant: Optional[str],
) -> Optional[tuple[Path, dict]]:
    device_dir = android_base_dir / device_name
    if not device_dir.is_dir():
        return None

    candidate_dirs: list[Path] = []
    if variant:
        candidate_dirs.append(device_dir / variant.strip().lower())
    else:
        for v in ("userdebug", "user", "secure"):
            p = device_dir / v
            if p.is_dir():
                candidate_dirs.append(p)
        for p in sorted(device_dir.iterdir()):
            if p.is_dir() and p not in candidate_dirs:
                candidate_dirs.append(p)

    for vdir in candidate_dirs:
        state_file = vdir / "latest_build.json"
        if state_file.is_file():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return state_file, data
    return None


def resolve_helios_apk(
    apk_path_arg: Optional[str],
    helios_base_dir: Path,
    helios_variant: str,
) -> Path:
    if apk_path_arg:
        p = Path(apk_path_arg).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Specified APK not found: {p}")
        return p

    variant_dir = helios_base_dir / helios_variant
    state_file = variant_dir / "latest_build.json"
    if state_file.is_file():
        meta = json.loads(state_file.read_text(encoding="utf-8"))
        local_path = meta.get("local_path")
        if local_path and Path(local_path).is_file():
            return Path(local_path)
        filename = meta.get("filename")
        if filename and (variant_dir / filename).is_file():
            return variant_dir / filename

    apks = sorted(variant_dir.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
    if apks:
        return apks[0]

    raise FileNotFoundError(f"No Helios APK found in {variant_dir}")


def run_adb(
    args: list[str],
    logger: logging.Logger,
    target: Optional[str] = None,
    timeout: int = 120,
    check: bool = True,
) -> subprocess.CompletedProcess:
    cmd = ["adb"]
    if target:
        cmd.extend(["-s", target])
    cmd.extend(args)
    logger.info("Running: %s", " ".join(cmd))
    routing = {"ADB_SERVER_SOCKET", "ADB_SERVER_PORT", "ANDROID_ADB_SERVER_ADDRESS",
               "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL"}
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in routing and not key.upper().startswith("QIRA_SECRET_")}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    if proc.stdout.strip():
        for line in proc.stdout.strip().splitlines():
            logger.info("[adb] %s", line)
    if proc.stderr.strip():
        for line in proc.stderr.strip().splitlines():
            logger.info("[adb] %s", line)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}")
    return proc


def parse_dumpsys_version(output: str) -> Optional[str]:
    match = re.search(r"versionName=([^\s]+)", output)
    return match.group(1).strip() if match else None


def find_package_name(
    target: str,
    keywords: tuple[str, ...],
    explicit_pkg: Optional[str],
    logger: logging.Logger,
    variant_hint: Optional[str] = None,
) -> Optional[str]:
    if explicit_pkg:
        return explicit_pkg.strip()
    proc = run_adb(["shell", "pm", "list", "packages"], logger, target=target, timeout=20, check=False)
    if proc.returncode != 0:
        return None
    matches: list[str] = []
    for line in proc.stdout.splitlines():
        pkg = line.strip().removeprefix("package:").strip()
        lower = pkg.lower()
        if any(kw in lower for kw in keywords):
            matches.append(pkg)
    if not matches:
        return None
    if variant_hint:
        vh = variant_hint.strip().lower()
        for pkg in matches:
            if vh in pkg.lower():
                return pkg
    return matches[0]


def get_package_version(
    target: str,
    pkg_name: Optional[str],
    logger: logging.Logger,
) -> Optional[str]:
    if not pkg_name:
        return None
    proc = run_adb(["shell", "dumpsys", "package", pkg_name], logger, target=target, timeout=20, check=False)
    if proc.returncode != 0:
        return None
    return parse_dumpsys_version(proc.stdout)


def atomic_write_json(target_path: Path, data: dict) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".last_provision_",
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


def inspect_apk(path: Path) -> tuple[str, str, str]:
    tool = shutil.which("aapt2") or shutil.which("aapt")
    if not tool:
        raise RuntimeError("Managed provisioning requires aapt2 or aapt in PATH")
    proc = subprocess.run([tool, "dump", "badging", str(path)], capture_output=True,
                          text=True, timeout=30, check=True)
    match = re.search(r"^package: name='([\w.]+)' versionCode='(\d+)' versionName='([^']+)'",
                      proc.stdout, re.MULTILINE)
    if not match:
        raise ValueError("Cannot identify the APK package and version")
    return match.groups()


def detect_flash_command(extract_dir: Path, explicit_cmd: Optional[str]) -> list[str]:
    if explicit_cmd:
        return shlex.split(explicit_cmd)

    for name in ("flashall.sh", "flash_all.sh", "flash.sh"):
        matches = list(extract_dir.rglob(name))
        if matches:
            script = matches[0]
            script.chmod(script.stat().st_mode | 0o111)
            return ["bash", str(script)]

    sh_files = sorted(extract_dir.rglob("*flash*.sh"))
    if sh_files:
        script = sh_files[0]
        script.chmod(script.stat().st_mode | 0o111)
        return ["bash", str(script)]

    raise FileNotFoundError(
        f"No flash script (flashall.sh / flash_all.sh / *flash*.sh) found in {extract_dir}. "
        "Pass --flash-cmd to specify it explicitly."
    )


def perform_fastboot_flash(
    archive_path: Path,
    target: str,
    flash_cmd_override: Optional[str],
    logger: logging.Logger,
) -> None:
    if not archive_path.is_file():
        raise FileNotFoundError(f"Fastboot archive not found: {archive_path}")

    with tempfile.TemporaryDirectory(prefix="adrive_flash_") as tmp_dir:
        extract_dir = Path(tmp_dir)
        logger.info("Extracting %s into %s...", archive_path, extract_dir)
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if not (member.isfile() or member.isdir()) or not (
                    extract_dir / member.name
                ).resolve().is_relative_to(extract_dir):
                    raise ValueError("Fastboot archive contains an unsafe member")
            tf.extractall(extract_dir)

        flash_cmd = detect_flash_command(extract_dir, flash_cmd_override)
        work_dir = Path(flash_cmd[-1]).parent if flash_cmd[0] == "bash" else extract_dir

        logger.info("Rebooting %s into bootloader...", target)
        run_adb(["reboot", "bootloader"], logger, target=target, timeout=60, check=True)
        time.sleep(5)

        logger.info("Running flash command: %s (cwd=%s)", " ".join(flash_cmd), work_dir)
        proc = subprocess.run(
            flash_cmd,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        for line in (proc.stdout or "").splitlines():
            if line.strip():
                logger.info("[flash] %s", line.strip())
        for line in (proc.stderr or "").splitlines():
            if line.strip():
                logger.info("[flash] %s", line.strip())
        if proc.returncode != 0:
            raise RuntimeError(f"Flash command failed with exit code {proc.returncode}")

    logger.info("Waiting for %s to reconnect and finish booting...", target)
    deadline = time.time() + 600
    while time.time() < deadline:
        run_adb(["connect", target], logger, timeout=30, check=False)
        boot_proc = run_adb(
            ["shell", "getprop", "sys.boot_completed"],
            logger,
            target=target,
            timeout=15,
            check=False,
        )
        if boot_proc.returncode == 0 and boot_proc.stdout.strip() == "1":
            logger.info("Device %s finished booting.", target)
            return
        time.sleep(10)
    raise TimeoutError(f"Timed out waiting for {target} to complete boot after flashing.")


class DeviceProvisionError(RuntimeError):
    """A failure confirmed against the selected handset."""

    def __init__(self, message: str, state: str = "device_provision_failed") -> None:
        super().__init__(message)
        self.state = state


def main(argv: Optional[list[str]] = None) -> int:
    load_env_files()
    args = parse_args(argv)
    logger = setup_logger(Path(args.log_file).expanduser().resolve())

    farm_url = (args.farm_url or os.getenv("FARM_URL") or "").strip().rstrip("/")
    farm_api_key = (args.farm_api_key or os.getenv("FARM_API_KEY") or "").strip()
    insecure = args.insecure or (
        os.getenv("FARM_TLS_INSECURE", "").strip().lower() in {"1", "true", "yes"}
    )

    if not farm_url or not farm_api_key:
        logger.error("FARM_URL and FARM_API_KEY must be set (via .env, env vars, or CLI flags).")
        return 1

    if insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    if not shutil.which("adb"):
        logger.error("'adb' binary not found in PATH.")
        return 1

    try:
        devices_catalog = load_devices_config(args.devices_file)
        target_devices = resolve_target_devices(args.device, devices=devices_catalog)
    except (OSError, ValueError) as exc:
        logger.error("Invalid device configuration: %s", exc)
        return 1
    android_base_dir = Path(args.android_base_dir).expanduser().resolve()
    helios_base_dir = Path(args.helios_base_dir).expanduser().resolve()

    session = requests.Session()
    session.max_redirects = 0
    session.verify = not insecure

    allocated_device_id: Optional[str] = None
    adb_gateway_open = False
    connect_target: Optional[str] = None
    pipeline_succeeded = False
    lease_until = None
    setup_required = (args.managed_lease or args.qira_setup) and not args.dry_run
    login_state = "not_requested"
    slot_id = None

    def report_setup(state, device_id=None, classification="unknown"):
        logger.info("Qira setup: %s", state)
        if args.setup_status_file:
            atomic_write_json(args.setup_status_file, {
                "state": state, "device_id": device_id, "variant": args.helios_variant,
                "failure_class": classification,
            })

    logger.info(
        "=== Starting device provisioning (devices=%s, check_build=%s, skip_apk_install=%s, dry_run=%s) ===",
        ",".join(d["name"] for d in target_devices),
        args.check_build,
        args.skip_apk_install,
        args.dry_run,
    )

    try:
        if args.managed_lease != bool(args.lease_file):
            raise ValueError("Managed provisioning requires a lease checkpoint")
        if args.lease_ttl != 0 and not 60 <= args.lease_ttl <= 604800:
            raise ValueError("Lease TTL must be 0 or between 60 and 604800 seconds")
        apk_path = None if args.skip_apk_install else resolve_helios_apk(
            args.apk_path, helios_base_dir, args.helios_variant
        )
        expected = inspect_apk(apk_path) if setup_required and apk_path else None
        variant_env_pkg = os.getenv(f"HELIOS_{args.helios_variant.upper()}_PACKAGE")
        configured_pkg = args.helios_package or variant_env_pkg or os.getenv("HELIOS_PACKAGE")
        if expected and configured_pkg and expected[0] != configured_pkg.strip():
            raise ValueError("Configured Helios package does not match the APK manifest")
        if setup_required:
            if not expected or (args.qira_package or os.getenv("QIRA_PACKAGE") or qira_setup.PACKAGE) != qira_setup.PACKAGE:
                report_setup("setup_config_invalid", classification="configuration")
                return 1
            setup_error, setup_config = qira_setup.settings()
            if setup_error:
                report_setup(setup_error, classification="configuration")
                return 1

        # 1. Login
        login_resp = session.post(
            f"{farm_url}/api/login",
            json={"api_key": farm_api_key},
            timeout=30,
        )
        login_resp.raise_for_status()
        logger.info("Authenticated with ADB Farm (%s).", farm_url)

        # 2. Select or reuse device
        excluded_ids = {eid.strip().lower() for eid in (args.exclude_device_id or []) if eid and eid.strip()}
        if args.device_id:
            device_id = args.device_id.strip()
            allocated_device_id = device_id
            lease = json.loads(args.lease_file.read_text(encoding="utf-8")) if args.lease_file else {}
            if args.managed_lease and (lease.get("state") != "allocated" or lease.get("device_id") != device_id
                                      or lease.get("farm_url", farm_url) != farm_url):
                raise ValueError("Reuse does not match the managed Farm lease")
            lease_until = lease.get("lease_until")
            ids = {device_id.lower()}
            if lease.get("slot_id"):
                ids.add(lease["slot_id"])
            elif not any(ids.intersection(dev["farm_ids"]) for dev in devices_catalog):
                response = session.get(f"{farm_url}/api/devices", timeout=30)
                response.raise_for_status()
                payload = response.json()
                entries = payload if isinstance(payload, list) else payload.get("devices") or payload.get("items") or []
                matches = [entry for entry in entries if isinstance(entry, dict) and ids & _entry_ids(entry)]
                if len(matches) == 1:
                    ids.update(_entry_ids(matches[0]))
            slot_id, device_name = canonical_slot(ids, devices_catalog, targets=target_devices)
            logger.info("Reusing pre-allocated device_id=%s.", device_id)
        else:
            dev_resp = session.get(f"{farm_url}/api/devices", timeout=30)
            dev_resp.raise_for_status()
            devices_payload = dev_resp.json()
            while True:
                match = match_farm_device(devices_payload, target_devices, excluded_ids=excluded_ids)
                if not match:
                    logger.error("No free matching device found on ADB Farm for %s.", [d["name"] for d in target_devices])
                    logger.info("ADB Farm /api/devices inventory: %s", summarize_farm_devices(devices_payload))
                    report_setup("no_device_available", classification="unavailable")
                    return 2

                farm_dev, device_name = match
                slot_id, device_name = canonical_slot(_entry_ids(farm_dev), devices_catalog, targets=target_devices)
                device_id = farm_dev.get("adb_id") or farm_dev.get("slot_id") or farm_dev.get("id")
                if not isinstance(device_id, str) or not device_id.strip():
                    raise ValueError("Selected Farm device has no usable identifier")
                logger.info("Selected free device '%s' (device_id=%s).", device_name, device_id)

                # 3. Allocate device
                if args.lease_file:
                    atomic_write_json(args.lease_file, {"state": "allocating", "device_id": device_id,
                                                        "farm_url": farm_url})
                requested_at = datetime.now(timezone.utc)
                alloc_resp = session.post(
                    f"{farm_url}/api/devices/{quote(device_id, safe='')}/alloc",
                    json={"lease_ttl_sec": args.lease_ttl},
                    timeout=30,
                )
                if alloc_resp.status_code == 409:
                    logger.warning("Device %s could not be allocated (409 Conflict); trying next priority device.", device_id)
                    if args.lease_file:
                        args.lease_file.unlink(missing_ok=True)
                    excluded_ids.add(device_id.strip().lower())
                    continue
                if 400 <= alloc_resp.status_code < 500 and alloc_resp.status_code not in {408, 429} and args.lease_file:
                    args.lease_file.unlink(missing_ok=True)
                alloc_resp.raise_for_status()
                allocated_device_id = device_id
                lease_until = alloc_resp.json().get("device", {}).get("lease_until")
                if not lease_until and args.lease_ttl:
                    lease_until = (requested_at + timedelta(seconds=args.lease_ttl)).isoformat()
                if args.lease_file:
                    atomic_write_json(args.lease_file, {
                        "state": "allocated", "device_id": device_id, "lease_until": lease_until,
                        "farm_url": farm_url, "slot_id": slot_id,
                    })
                logger.info("Allocated device %s (lease_ttl_sec=%d).", device_id, args.lease_ttl)
                break

        # 4. Open ADB gateway
        device_url = f"{farm_url}/api/devices/{quote(device_id, safe='')}"
        adb_resp = session.post(
            f"{device_url}/adb",
            json={},
            timeout=30,
        )
        adb_resp.raise_for_status()
        adb_gateway_open = True
        endpoint = adb_resp.json().get("endpoint") or {}
        connect_target = endpoint.get("connect_target")
        if not connect_target:
            raise RuntimeError("ADB Farm did not return endpoint.connect_target")
        logger.info("Opened ADB gateway: %s", connect_target)

        # 5. Connect local ADB
        run_adb(["connect", connect_target], logger, timeout=30, check=True)
        run_adb(["wait-for-device"], logger, target=connect_target, timeout=60, check=True)
        product = run_adb(["shell", "getprop", "ro.product.device"], logger, target=connect_target,
                          timeout=20).stdout.strip().lower()
        verify_slot_product(device_name, product, devices=devices_catalog)

        # 6. Optional Android 17 build check + fastboot flash
        if args.check_build:
            props: dict[str, str] = {}
            for prop in ("ro.build.display.id", "ro.build.id", "ro.build.version.incremental"):
                res = run_adb(["shell", "getprop", prop], logger, target=connect_target, timeout=20, check=False)
                props[prop] = res.stdout.strip()

            local_build = find_local_android_build(android_base_dir, device_name, args.variant)
            if not local_build:
                logger.warning(
                    "No local latest_build.json found for %s under %s; skipping fastboot flash.",
                    device_name,
                    android_base_dir,
                )
            else:
                state_path, local_meta = local_build
                older, reason = is_device_build_older(props, local_meta)
                logger.info("Build comparison (%s): %s", state_path, reason)
                if older:
                    archive_path = Path(
                        local_meta.get("local_path") or (state_path.parent / local_meta["filename"])
                    )
                    if args.dry_run:
                        logger.info("[dry-run] Would flash %s onto %s.", archive_path, connect_target)
                    else:
                        raise RuntimeError(
                            "Farm exposes ADB, not device-specific fastboot transport; "
                            "refusing to reboot or flash"
                        )
        else:
            logger.info("Skipping Android OS build check (--skip-build-check is default).")

        # 7. Install Helios APK
        installed_apk_path: Optional[Path] = None
        if not args.skip_apk_install:
            installed_apk_path = apk_path
            if args.dry_run:
                logger.info("[dry-run] Would run: adb -s %s install -r -d %s", connect_target, apk_path)
            else:
                install = run_adb(["install", "-r", "-d", str(apk_path)], logger, target=connect_target, timeout=180, check=False)
                install_output = install.stdout + install.stderr
                if re.search(r"\bINSTALL_FAILED_UPDATE_INCOMPATIBLE\b", install_output):
                    raise DeviceProvisionError(
                        "APK installation rejected due to signature mismatch (INSTALL_FAILED_UPDATE_INCOMPATIBLE)",
                        state="apk_signature_mismatch",
                    )
                if re.search(r"\bINSTALL_FAILED_(?:INSUFFICIENT_STORAGE|OLDER_SDK|NO_MATCHING_ABIS)\b",
                             install_output):
                    raise DeviceProvisionError("APK installation rejected by this handset")
                if install.returncode or "Success" not in install.stdout.splitlines():
                    raise RuntimeError("ADB did not confirm APK installation")
                logger.info("Successfully installed Helios APK %s on %s.", apk_path, device_name)
        else:
            logger.info("Skipping Helios APK install (--skip-apk-install set).")

        # 8. Collect Android build & dumpsys package versions for downstream benchmark runs
        build_display = run_adb(
            ["shell", "getprop", "ro.build.display.id"],
            logger,
            target=connect_target,
            timeout=20,
            check=False,
        ).stdout.strip()
        build_id = run_adb(
            ["shell", "getprop", "ro.build.id"],
            logger,
            target=connect_target,
            timeout=20,
            check=False,
        ).stdout.strip()
        helios_pkg = find_package_name(
            connect_target,
            ("helios", "actioncore"),
            expected[0] if expected else configured_pkg,
            logger,
            variant_hint=args.helios_variant,
        )
        action_core_ver = get_package_version(connect_target, helios_pkg, logger) or "unknown"
        android_build = build_display or build_id or "unknown"
        if expected and not args.dry_run:
            dump = run_adb(["shell", "dumpsys", "package", expected[0]], logger,
                           target=connect_target, timeout=20).stdout
            installed_code = re.search(r"^\s*versionCode=(\d+)\b", dump, re.MULTILINE)
            if not installed_code or installed_code[1] != expected[1] or parse_dumpsys_version(dump) != expected[2]:
                raise RuntimeError("Installed package version differs from the APK manifest")

        if setup_required:
            report_setup("checking_qira_session", device_id)
            login_state = qira_setup.run_setup(setup_config, connect_target)
            classification = (
                "device" if login_state in {"portal_not_ready", "portal_unresponsive", "account_mismatch"}
                else "configuration" if login_state in {"setup_config_missing", "setup_config_invalid",
                                                        "login_credentials_required", "harness_unavailable",
                                                        "credentials_transport_blocked"}
                else "unknown"
            )
            report_setup(login_state, device_id, classification)
            if login_state not in qira_setup.READY:
                return 1
        qira_pkg = find_package_name(
            connect_target, ("qira",),
            qira_setup.PACKAGE if setup_required else args.qira_package or os.getenv("QIRA_PACKAGE"),
            logger,
        )
        qira_app_ver = get_package_version(connect_target, qira_pkg, logger) or "unknown"

        state_file = Path(args.state_file).expanduser().resolve()
        provision_state = {
            "device_id": device_id,
            "slot_id": slot_id,
            "lease_until": lease_until,
            "device_name": device_name,
            "helios_variant": args.helios_variant,
            "action_core_version": action_core_ver,
            "qira_app_version": qira_app_ver,
            "qira_package": qira_pkg,
            "qira_setup_state": login_state,
            "android_build": android_build,
            "apk_path": str(installed_apk_path) if installed_apk_path else None,
            "installed": bool(installed_apk_path and not args.dry_run),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if not args.dry_run:
            atomic_write_json(state_file, provision_state)
            logger.info("Saved provision state to %s.", state_file)

        pipeline_succeeded = not args.dry_run
        if args.dry_run:
            logger.info("Dry run complete; releasing any newly allocated device")
        else:
            logger.info("Provisioning steps complete for device_id=%s; closing ADB gateway", device_id)
    except Exception as exc:
        if isinstance(exc, DeviceProvisionError):
            report_setup(exc.state, allocated_device_id, "device")
        elif isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in {401, 403}:
            report_setup("farm_access_denied", allocated_device_id, "configuration")
        elif isinstance(exc, (requests.RequestException, TimeoutError)):
            report_setup("provision_service_unavailable", allocated_device_id, "shared")
        else:
            report_setup("install_failed", allocated_device_id)
        logger.error("Device provisioning failed: %s", exc)
        return 1
    finally:
        cleanup_failed = False
        if connect_target:
            try:
                run_adb(["disconnect", connect_target], logger, timeout=15, check=True)
            except Exception as exc:
                cleanup_failed = True
                logger.warning("Failed to disconnect adb %s: %s", connect_target, exc)
        if adb_gateway_open and allocated_device_id:
            try:
                session.delete(f"{device_url}/adb", timeout=15).raise_for_status()
                logger.info("Closed ADB gateway for %s.", allocated_device_id)
            except Exception as exc:
                cleanup_failed = True
                logger.warning("Failed to close ADB gateway for %s: %s", allocated_device_id, exc)
        if not args.managed_lease and allocated_device_id and (
            (not pipeline_succeeded and not (args.dry_run and args.device_id)) or cleanup_failed
        ):
            try:
                session.post(f"{farm_url}/api/devices/{quote(allocated_device_id, safe='')}/release",
                             json={}, timeout=15).raise_for_status()
                logger.info("Released allocation for %s due to pipeline error.", allocated_device_id)
            except Exception as exc:
                cleanup_failed = True
                logger.warning("Failed to release allocation for %s: %s", allocated_device_id, exc)
        session.close()
        if cleanup_failed:
            report_setup("provision_cleanup_pending", allocated_device_id, "cleanup")
    return int(cleanup_failed)


if __name__ == "__main__":
    sys.exit(main())
