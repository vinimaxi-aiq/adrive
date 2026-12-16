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
import sys
import time
from typing import Optional
from urllib.parse import quote, urlsplit

import requests
import urllib3

if __package__:
    from . import farm_ui
    from .provision_device import atomic_write_json
    from .qira_setup import READY as QIRA_READY
else:
    import farm_ui
    from provision_device import atomic_write_json
    from qira_setup import READY as QIRA_READY

DEVICES = (
    {"name": "wukong", "aliases": ("wukong", "zeus"), "farm_ids": ("master-0139",)},
    {"name": "makalu", "aliases": ("makalu", "parker"), "farm_ids": ("master-0129", "master-0126", "master-0111")},
    {"name": "vantage", "aliases": ("vantage",), "farm_ids": ("phone-a-11", "phone-c-04")},
    {"name": "marvel", "aliases": ("marvel",), "farm_ids": ("phone-c-06",)},
)

DEFAULT_PROVISION_STATE = "~/artifacts/provision/last_provision.json"
DEFAULT_BENCHMARK_LOG = "~/artifacts/benchmarks/benchmark.log"
DEFAULT_LEASE_TTL_SEC = 3600
UNRESOLVED_STATES = {"connecting_unknown", "submitting", "running"}
OPERATOR_STATES = {"waiting_on_pairing", "waiting_on_capability_consent"}
SETUP_FAILURE_STATES = {
    "relay_start_failed", "adapter_device_mismatch", "pairing_failed", "pairing_rejected",
    "pairing_timeout", "capability_consent_failed", "capability_consent_timeout",
}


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
            "Run a Qira-Benchmarks Adapter Web benchmark on an ADB Farm device "
            "using /api/adapter/* and release the farm lease when finished."
        )
    )
    parser.add_argument(
        "--qira-url",
        default=None,
        help="Qira-Benchmarks base URL (overrides QIRA_BENCHMARKS_URL)",
    )
    parser.add_argument(
        "--user-api-key",
        default=None,
        help="Qira-Benchmarks X-User-Api-Key (overrides QIRA_BENCHMARKS_USER_API_KEY)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional app-wide X-API-Key (overrides QIRA_BENCHMARKS_API_KEY)",
    )
    parser.add_argument(
        "--profile-id",
        default=None,
        help="Benchmark profile ID (overrides QIRA_BENCHMARKS_PROFILE_ID)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        default=False,
        help="Disable TLS verification (or set QIRA_BENCHMARKS_TLS_INSECURE=true)",
    )

    # Farm / device options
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
        "--device-id",
        default=None,
        help="Pre-allocated ADB Farm device_id (falls back to last_provision.json or allocates a free device)",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Device name for run_name metadata (e.g. wukong, makalu, leap)",
    )
    parser.add_argument(
        "--variant",
        default=None,
        help="Helios variant for run_name/version metadata (e.g. debug, release)",
    )
    parser.add_argument(
        "--action-core-version",
        default=None,
        help="ActionCore/Helios app version for run_name (defaults to last_provision.json)",
    )
    parser.add_argument(
        "--qira-app-version",
        default=None,
        help="Qira app version for version field (defaults to last_provision.json or /api/adapter/runtime)",
    )
    parser.add_argument(
        "--android-build",
        default=None,
        help="Android build string for run_name (defaults to last_provision.json)",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_PROVISION_STATE,
        help=f"Provision state JSON path (default: {DEFAULT_PROVISION_STATE})",
    )
    parser.add_argument(
        "--log-file",
        default=DEFAULT_BENCHMARK_LOG,
        help=f"Append-only log file path (default: {DEFAULT_BENCHMARK_LOG})",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Benchmark repeats count (default: 1)",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=10,
        help="Seconds between run status polls (default: 10)",
    )
    parser.add_argument(
        "--timeout-sec",
        type=int,
        default=7200,
        help="Max seconds to wait for benchmark completion (default: 7200)",
    )
    parser.add_argument(
        "--keep-lease",
        action="store_true",
        default=False,
        help="Keep ADB Farm device lease after benchmark succeeds (still releases on error)",
    )
    consent_group = parser.add_mutually_exclusive_group()
    consent_group.add_argument(
        "--auto-approve-consent",
        dest="auto_approve_consent",
        action="store_true",
        default=True,
        help="Automatically approve Qira pairing & capability prompts via Farm /exec (default)",
    )
    consent_group.add_argument(
        "--no-auto-approve-consent",
        dest="auto_approve_consent",
        action="store_false",
        help="Wait for manual Farm-viewer approval instead of using Farm /exec",
    )
    parser.add_argument("--checkpoint", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if min(args.repeats, args.poll_interval, args.timeout_sec) <= 0:
        parser.error("repeats, poll interval and timeout must be positive")
    return args


def setup_logger(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("run_qira_benchmark")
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


def format_run_metadata(
    variant: str,
    action_core_version: str,
    device_name: str,
    android_build: str,
    qira_app_version: str,
    date_str: Optional[str] = None,
) -> tuple[str, str]:
    day = date_str or datetime.now().strftime("%Y-%m-%d")
    run_name = f"Helios {variant} {day} {action_core_version} {device_name} {android_build}"
    version = f"{qira_app_version} {variant}"
    return run_name, version


def load_provision_state(state_file: Path, logger: logging.Logger) -> dict:
    if not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("Failed to read provision state %s: %s", state_file, exc)
        return {}


def allocate_farm_device(
    farm_url: str,
    farm_api_key: str,
    insecure: bool,
    preferred_device: Optional[str],
    logger: logging.Logger,
) -> tuple[str, str]:
    sess = requests.Session()
    sess.verify = not insecure

    login_resp = sess.post(f"{farm_url}/api/login", json={"api_key": farm_api_key}, timeout=30)
    login_resp.raise_for_status()

    dev_resp = sess.get(f"{farm_url}/api/devices", timeout=30)
    dev_resp.raise_for_status()
    payload = dev_resp.json()
    items = payload.get("devices") or payload.get("items") or [] if isinstance(payload, dict) else payload

    targets = list(DEVICES)
    if preferred_device:
        tok = preferred_device.strip().lower()
        targets = [
            d for d in DEVICES
            if tok in d["aliases"] or tok in {fid.lower() for fid in d.get("farm_ids", ())}
        ] or [{"name": tok, "aliases": (tok,), "farm_ids": ()}]

    selected_entry = None
    selected_name = None
    for target in targets:
        farm_ids = target.get("farm_ids") or ()
        if farm_ids:
            for fid in farm_ids:
                fid_norm = fid.lower()
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("allocated") or entry.get("leased") or entry.get("lease_owner") or entry.get("owner"):
                        continue
                    state = str(entry.get("state") or entry.get("status") or "").strip().lower()
                    if state in {"offline", "disconnected", "busy", "allocated", "leased", "reserved"}:
                        continue
                    if "online" in entry and not entry["online"]:
                        continue
                    entry_ids = {str(entry.get(k)).strip().lower() for k in ("adb_id", "slot_id", "id") if entry.get(k)}
                    if fid_norm in entry_ids:
                        selected_entry = entry
                        selected_name = target["name"]
                        break
                if selected_entry:
                    break
        else:
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                if entry.get("allocated") or entry.get("leased") or entry.get("lease_owner") or entry.get("owner"):
                    continue
                state = str(entry.get("state") or entry.get("status") or "").strip().lower()
                if state in {"offline", "disconnected", "busy", "allocated", "leased", "reserved"}:
                    continue
                if "online" in entry and not entry["online"]:
                    continue
                haystack = " ".join(
                    str(entry.get(k) or "")
                    for k in ("adb_id", "slot_id", "device", "product", "model", "codename", "name", "alias")
                ).lower()
                if any(alias in haystack for alias in target["aliases"]):
                    selected_entry = entry
                    selected_name = target["name"]
                    break
        if selected_entry:
            break

    if not selected_entry:
        raise RuntimeError("No free matching device available on ADB Farm.")

    device_id = str(selected_entry.get("adb_id") or selected_entry.get("slot_id") or selected_entry.get("id"))
    alloc_resp = sess.post(
        f"{farm_url}/api/devices/{device_id}/alloc",
        json={"lease_ttl_sec": DEFAULT_LEASE_TTL_SEC},
        timeout=30,
    )
    alloc_resp.raise_for_status()
    logger.info("Allocated farm device '%s' (device_id=%s).", selected_name, device_id)
    return device_id, str(selected_name)


def release_farm_device(
    farm_url: str,
    farm_api_key: str,
    device_id: str,
    insecure: bool,
    logger: logging.Logger,
) -> None:
    if not (farm_url and farm_api_key and device_id):
        raise ValueError("Farm URL, key and device ID are required for lease release")
    with requests.Session() as sess:
        sess.verify = not insecure
        sess.post(f"{farm_url}/api/login", json={"api_key": farm_api_key}, timeout=30,
                  allow_redirects=False).raise_for_status()
        response = sess.post(f"{farm_url}/api/devices/{quote(device_id, safe='')}/release",
                             json={}, timeout=30, allow_redirects=False)
        raise_for_status_logged(response, "farm/release", logger)
    logger.info("Released ADB Farm lease for device_id=%s.", device_id)


def validate_environment(endpoint, profile, farm_url, user_key=None, farm_key=None):
    for label, url in (("QIRA_BENCHMARKS_URL", endpoint), ("FARM_URL", farm_url or os.getenv("FARM_URL", ""))):
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError(f"{label} must be a service URL without credentials, query or fragment")
    if not (profile and (user_key or os.getenv("QIRA_BENCHMARKS_USER_API_KEY"))
            and (farm_key or os.getenv("FARM_API_KEY"))):
        raise ValueError("Benchmark profile, benchmark user API key and Farm API key are required")


def lease_seconds(lease):
    expiry = lease.get("lease_until")
    if not isinstance(expiry, str):
        return 0
    try:
        until = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        return (until - datetime.now(timezone.utc)).total_seconds()
    except (ValueError, TypeError):
        return 0


def lease_valid(lease, margin):
    return lease.get("state") == "allocated" and lease_seconds(lease) > margin


def release_managed_lease(path, farm_url, insecure, logger):
    if not path.exists():
        return
    lease = json.loads(path.read_text(encoding="utf-8"))
    if lease.get("state") != "allocated":
        raise RuntimeError(f"Allocation outcome unknown; reconcile Farm ownership before clearing {path}")
    if lease_seconds(lease) <= 0 and lease.get("lease_until"):
        logger.warning("Recorded lease expired; not releasing a potentially reassigned device")
    else:
        endpoint = (farm_url or os.environ["FARM_URL"]).rstrip("/")
        if lease.get("farm_url", endpoint) != endpoint:
            raise RuntimeError("Farm URL changed since the lease was allocated; restore it before cleanup")
        release_farm_device(
            endpoint, os.environ["FARM_API_KEY"],
            lease["device_id"], insecure or os.getenv("FARM_TLS_INSECURE", "").lower() in {"1", "true", "yes"}, logger,
        )
    path.unlink()


def raise_for_status_logged(resp: requests.Response, label: str, logger: logging.Logger) -> None:
    logger.info("[%s] HTTP %d", label, resp.status_code)
    if not 200 <= resp.status_code < 300:
        resp.raise_for_status()
        raise RuntimeError(f"Unexpected HTTP response for {label}")


def poll_json(call, label, deadline, logger):
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"{label}: polling deadline reached")
        try:
            response = call(min(30, remaining))
            raise_for_status_logged(response, label, logger)
            return response.json()
        except requests.RequestException as exc:
            response = exc.response
            if response is not None and response.status_code not in {429, 502, 503, 504}:
                raise
            if response is None and not isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                raise
            logger.warning("[%s] transient polling error; retrying", label)
            time.sleep(min(2, max(0, deadline - time.monotonic())))


class AdapterSetupError(RuntimeError):
    def __init__(self, state):
        self.state = state
        super().__init__(state)


def validate_farm_runtime(runtime, device_id):
    reported_device = runtime.get("farm_device_id")
    if device_id is not None and reported_device and reported_device != device_id:
        raise AdapterSetupError("adapter_device_mismatch")
    if (runtime.get("bridge") == "error" or runtime.get("relay") == "error"
            or runtime.get("connection") in {"unauthorized", "offline", "error", "disconnected"}):
        raise AdapterSetupError("relay_start_failed")
    if device_id is not None and (runtime.get("mode") != "farm" or reported_device != device_id):
        raise AdapterSetupError("adapter_device_mismatch")


class FarmConsentApprover:
    def __init__(self, farm_url: str, farm_api_key: str, device_id: str, insecure: bool, logger: logging.Logger):
        self.farm_url = farm_url
        self.farm_api_key = farm_api_key
        self.device_id = device_id
        self.insecure = insecure
        self.logger = logger
        self._session: Optional[requests.Session] = None
        self.disabled = False

    def _get_session(self) -> requests.Session:
        if self._session is None:
            self._session = farm_ui.farm_login(self.farm_url, self.farm_api_key, self.insecure)
        return self._session

    def approve_pairing(self, pin: Optional[str]) -> bool:
        if self.disabled:
            return False
        try:
            return farm_ui.approve_pairing_prompt(self._get_session(), self.farm_url, self.device_id, pin, self.logger)
        except farm_ui.FarmExecForbidden as exc:
            self.logger.warning("%s; falling back to manual Farm viewer approval.", exc)
            self.disabled = True
            return False
        except Exception as exc:
            self.logger.warning("Auto-approve pairing attempt did not complete: %s", exc)
            return False

    def approve_capability(self) -> bool:
        if self.disabled:
            return False
        try:
            return farm_ui.approve_capability_prompt(self._get_session(), self.farm_url, self.device_id, self.logger)
        except farm_ui.FarmExecForbidden as exc:
            self.logger.warning("%s; falling back to manual Farm viewer approval.", exc)
            self.disabled = True
            return False
        except Exception as exc:
            self.logger.warning("Auto-approve capability attempt did not complete: %s", exc)
            return False

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None


def ensure_paired_and_ready(
    session: requests.Session,
    qira_url: str,
    logger: logging.Logger,
    notify=lambda state: None,
    deadline=float("inf"),
    device_id=None,
    consent_approver: Optional[FarmConsentApprover] = None,
) -> dict:
    runtime_call = lambda timeout: session.get(f"{qira_url}/api/adapter/runtime", timeout=timeout)
    relay_deadline = min(deadline, time.monotonic() + 45)
    try:
        while True:
            runtime = poll_json(runtime_call, "adapter/runtime", relay_deadline, logger)
            validate_farm_runtime(runtime, device_id)
            if runtime.get("bridge") == "ready" and runtime.get("relay") == "installed":
                break
            time.sleep(min(2, max(0, relay_deadline - time.monotonic())))
    except TimeoutError as exc:
        raise AdapterSetupError("relay_start_failed") from exc
    logger.info(
        "Adapter runtime initial state: connection=%s, readiness=%s, paired=%s, qira_package=%s, qira_version=%s",
        runtime.get("connection"),
        runtime.get("readiness"),
        runtime.get("paired"),
        runtime.get("qira_package"),
        runtime.get("qira_version"),
    )

    if runtime.get("paired") is not True:
        logger.info("Device is not paired with Qira-OS; calling POST /api/adapter/pair/start...")
        if time.monotonic() >= deadline:
            raise AdapterSetupError("pairing_timeout")
        start_resp = session.post(f"{qira_url}/api/adapter/pair/start", json={},
                                  timeout=min(30, deadline - time.monotonic()))
        raise_for_status_logged(start_resp, "adapter/pair/start", logger)
        pair_info = start_resp.json()
        req_id = pair_info.get("request_id")
        pin = str(pair_info.get("pin") or "").strip() or None
        start_state = pair_info.get("state") or pair_info.get("status")
        if start_state == "error" or not req_id:
            raise AdapterSetupError("pairing_failed")

        notify("waiting_on_pairing")
        logger.info("Open Farm viewer for %s and approve the Qira Adapter pairing prompt.", device_id)
        if consent_approver is not None:
            consent_approver.approve_pairing(pin)
        pair_deadline = min(deadline, time.monotonic() + 180)
        approved = False
        last_logged_status = None
        while time.monotonic() < pair_deadline:
            try:
                poll_data = poll_json(
                    lambda timeout: session.post(f"{qira_url}/api/adapter/pair/poll",
                                                 json={"request_id": req_id}, timeout=timeout),
                    "adapter/pair/poll", pair_deadline, logger,
                )
            except TimeoutError as exc:
                raise AdapterSetupError("pairing_timeout") from exc
            status = str(poll_data.get("status") or poll_data.get("state") or "").lower()
            if status != last_logged_status:
                logger.info("Pairing poll state=%s", status)
                last_logged_status = status

            if status == "approved":
                approved = True
                logger.info("Qira-OS pairing approved.")
                break
            if status in {"denied", "rejected"}:
                raise AdapterSetupError("pairing_rejected")
            if status in {"expired", "timeout"}:
                raise AdapterSetupError("pairing_timeout")
            if status in {"failed", "error", "reset"}:
                raise AdapterSetupError("pairing_failed")
            time.sleep(3)
        if not approved:
            raise AdapterSetupError("pairing_timeout")

    # Step 4 of pairing: declare/request capabilities & permissions via pair/prepare
    logger.info("Calling POST /api/adapter/pair/prepare to check/request Qira-OS capabilities...")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AdapterSetupError("capability_consent_timeout")
    prep_resp = session.post(f"{qira_url}/api/adapter/pair/prepare", json={}, timeout=min(30, remaining))
    raise_for_status_logged(prep_resp, "adapter/pair/prepare", logger)
    prep_data = prep_resp.json()
    if prep_data.get("status") in {"error", "denied", "rejected", "failed"}:
        raise AdapterSetupError("capability_consent_failed")
    logger.info(
        "pair/prepare response: state=%s, readiness=%s, permissions_ready=%s",
        prep_data.get("state"),
        prep_data.get("readiness"),
        prep_data.get("permissions_ready"),
    )

    ready_deadline = min(deadline, time.monotonic() + 150)
    last_readiness = None
    prompted = False
    cap_auto_attempted = False
    while time.monotonic() < ready_deadline:
        try:
            runtime = poll_json(runtime_call, "adapter/runtime", ready_deadline, logger)
        except TimeoutError as exc:
            raise AdapterSetupError("capability_consent_timeout") from exc
        validate_farm_runtime(runtime, device_id)
        readiness = str(runtime.get("readiness") or "").lower()
        if readiness != last_readiness:
            logger.info(
                "Adapter readiness transition: %s -> %s (paired=%s, qira_version=%s)",
                last_readiness,
                readiness,
                runtime.get("paired"),
                runtime.get("qira_version"),
            )
            last_readiness = readiness

        if (readiness == "ready" and runtime.get("paired") is True
                and runtime.get("permissions_ready") is True
                and runtime.get("bridge") == "ready" and runtime.get("relay") == "installed"):
            return runtime
        if readiness == "error" or runtime.get("paired") is not True:
            raise AdapterSetupError("capability_consent_failed")
        if not prompted and (readiness in {"capabilities_pending", "permissions_pending"}
                             or runtime.get("permissions_ready") is False):
            notify("waiting_on_capability_consent")
            logger.info("Open Farm viewer for %s and approve the Qira capability access prompt.", device_id)
            prompted = True
        if consent_approver is not None and not cap_auto_attempted and (
            readiness in {"capabilities_pending", "permissions_pending"} or runtime.get("permissions_ready") is False
        ):
            cap_auto_attempted = consent_approver.approve_capability()
        time.sleep(5)

    raise AdapterSetupError("capability_consent_timeout")


def main(argv: Optional[list[str]] = None) -> int:
    load_env_files()
    args = parse_args(argv)
    logger = setup_logger(Path(args.log_file).expanduser().resolve())

    qira_url = (args.qira_url or os.getenv("QIRA_BENCHMARKS_URL") or "").strip().rstrip("/")
    user_api_key = (args.user_api_key or os.getenv("QIRA_BENCHMARKS_USER_API_KEY") or "").strip()
    app_api_key = (args.api_key or os.getenv("QIRA_BENCHMARKS_API_KEY") or "").strip()
    profile_id = (args.profile_id or os.getenv("QIRA_BENCHMARKS_PROFILE_ID") or "").strip()
    insecure = args.insecure or (
        os.getenv("QIRA_BENCHMARKS_TLS_INSECURE", "").strip().lower() in {"1", "true", "yes"}
    )

    farm_url = (args.farm_url or os.getenv("FARM_URL") or "").strip().rstrip("/")
    farm_api_key = (args.farm_api_key or os.getenv("FARM_API_KEY") or "").strip()
    farm_insecure = args.insecure or (
        os.getenv("FARM_TLS_INSECURE", "").strip().lower() in {"1", "true", "yes"}
    )

    try:
        validate_environment(qira_url, profile_id, farm_url, user_api_key, farm_api_key)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    if insecure or farm_insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    prov_state = load_provision_state(Path(args.state_file).expanduser().resolve(), logger)
    if prov_state and (
        (args.device_id and args.device_id != prov_state.get("device_id"))
        or (args.variant and args.variant != prov_state.get("helios_variant"))
    ):
        logger.error("Provision receipt does not match the requested device or variant")
        return 1

    device_id = args.device_id or prov_state.get("device_id")
    device_name = args.device or prov_state.get("device_name") or "unknown"
    variant = args.variant or prov_state.get("helios_variant") or "release"
    action_core_version = args.action_core_version or prov_state.get("action_core_version") or "unknown"
    qira_app_version = args.qira_app_version or prov_state.get("qira_app_version") or "unknown"
    android_build = args.android_build or prov_state.get("android_build") or "unknown"

    session = requests.Session()
    session.max_redirects = 0
    session.verify = not insecure
    session.headers.update({"X-User-Api-Key": user_api_key})
    if app_api_key:
        session.headers.update({"X-API-Key": app_api_key})

    connected_adapter = False
    benchmark_succeeded = False
    managed = args.checkpoint is not None
    record = {}
    if args.checkpoint and args.checkpoint.exists():
        record = json.loads(args.checkpoint.read_text(encoding="utf-8"))
    else:
        # Standalone invocations also record ambiguous submissions for operator recovery.
        if not args.checkpoint:
            args.checkpoint = Path(args.log_file).expanduser().resolve().with_suffix(".run.json")
            if args.checkpoint.exists():
                record = json.loads(args.checkpoint.read_text(encoding="utf-8"))
    if (managed and record.get("state") not in UNRESOLVED_STATES and not record.get("adapter_connected")
            and (not prov_state.get("installed") or prov_state.get("qira_setup_state") not in QIRA_READY)):
        logger.error("Managed benchmark requires a verified installation and Qira account receipt")
        session.close()
        return 1
    run_id = record.get("run_id")
    lease_deadline = time.monotonic() + DEFAULT_LEASE_TTL_SEC - 90
    if managed:
        lease = json.loads(args.checkpoint.with_name("lease.json").read_text(encoding="utf-8"))
        if lease.get("device_id") != device_id or lease.get("farm_url", farm_url) != farm_url:
            logger.error("Lease checkpoint does not match the Farm or device")
            return 1
        lease_deadline = time.monotonic() + max(0, lease_seconds(lease) - 90)
    elif prov_state.get("lease_until"):
        lease_deadline = time.monotonic() + max(0, lease_seconds(prov_state) - 90)

    def save(state, **fields):
        record.update(state=state, **fields)
        atomic_write_json(args.checkpoint, record)

    def get_current():
        response = session.get(f"{qira_url}/api/adapter/run/current", timeout=30)
        raise_for_status_logged(response, "adapter/run/current", logger)
        return response.json()

    logger.info("=== Starting Qira-Benchmarks run (device_id=%s, variant=%s, profile_id=%s) ===", device_id, variant, profile_id)

    if record.get("adapter_connected") and record.get("state") not in UNRESOLVED_STATES:
        try:
            response = session.post(f"{qira_url}/api/adapter/disconnect", json={}, timeout=15)
            raise_for_status_logged(response, "adapter/disconnect", logger)
            save(record["state"], adapter_connected=False)
            if not managed and (record["state"] != "completed" or not args.keep_lease):
                release_farm_device(farm_url, farm_api_key, device_id, farm_insecure, logger)
            return 0 if record["state"] == "completed" else 1
        except Exception as exc:
            logger.error("Adapter cleanup retry failed: %s", exc)
            return 1
        finally:
            session.close()

    try:
        if record.get("state") == "connecting_unknown":
            raise RuntimeError("Adapter connect outcome unknown; confirm its connection in Adapter Web")
        if record.get("state") in {"submitting", "running"}:
            if record.get("device_id") != device_id or record.get("variant") != variant or record.get("endpoint") != qira_url:
                raise RuntimeError("Existing benchmark checkpoint does not match this invocation")
            if not run_id:
                current = get_current()
                run_id = (current or {}).get("run_id") or (current or {}).get("id")
                if (not run_id or run_id == record.get("previous_id")
                        or (current or {}).get("config") != record.get("config")):
                    raise RuntimeError("Benchmark submission outcome is ambiguous; no new run will be submitted")
                save("running", run_id=run_id)
            connected_adapter = True
        else:
            record.clear()
            if not device_id:
                device_id, device_name = allocate_farm_device(farm_url, farm_api_key, farm_insecure, args.device, logger)
            if lease_deadline <= time.monotonic():
                raise RuntimeError("Not enough time remains on the Farm lease")
            if any(not value or value == "unknown" for value in (action_core_version, device_name, android_build)):
                raise ValueError("Verified ActionCore version, device and Android build are required")
            approver = (
                FarmConsentApprover(farm_url, farm_api_key, device_id, farm_insecure, logger)
                if args.auto_approve_consent and farm_url and farm_api_key
                else None
            )
            try:
                run_id, connected_adapter = start_run(
                    session, qira_url, device_id, variant, profile_id, args.repeats, action_core_version,
                    device_name, android_build, qira_app_version, prov_state.get("qira_package"),
                    logger, save, get_current, lease_deadline, consent_approver=approver,
                )
            finally:
                if approver is not None:
                    approver.close()

        deadline = max(time.monotonic() + 1, min(time.monotonic() + args.timeout_sec, lease_deadline))
        while time.monotonic() < deadline:
            status_data = poll_json(
                lambda timeout: session.get(f"{qira_url}/api/adapter/run/{quote(str(run_id), safe='')}", timeout=timeout),
                "adapter/run/status", deadline, logger,
            )
            state = str(status_data.get("state") or "").lower()
            logger.info("Run %s state=%s (%s/%s queries)", run_id, state,
                        status_data.get("completed_queries"), status_data.get("total_queries"))
            if state == "completed":
                save("completed", result_batch_id=status_data.get("result_batch_id"),
                     result_url=status_data.get("result_url"))
                logger.info("Benchmark completed: %s", status_data.get("result_url"))
                benchmark_succeeded = True
                break
            if state in {"cancelled", "failed"}:
                save(state)
                return 1
            time.sleep(min(args.poll_interval, max(0, deadline - time.monotonic())))
        if not benchmark_succeeded:
            raise TimeoutError("Benchmark polling reached its run or lease deadline")
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, AdapterSetupError):
            save(exc.state)
        logger.error("Qira-Benchmarks stopped: %s", exc or type(exc).__name__)
        if run_id and record.get("state") == "running":
            cancel_and_confirm(session, qira_url, run_id, save, logger)
        return 1
    finally:
        cleanup_failed = False
        unresolved = record.get("state") in UNRESOLVED_STATES
        if not unresolved:
            if connected_adapter or record.get("adapter_connected"):
                try:
                    response = session.post(f"{qira_url}/api/adapter/disconnect", json={}, timeout=15)
                    raise_for_status_logged(response, "adapter/disconnect", logger)
                    if record.get("state"):
                        save(record["state"], adapter_connected=False)
                except Exception as exc:
                    logger.error("Failed to disconnect Adapter Web: %s", exc)
                    cleanup_failed = True
            if not managed and (not benchmark_succeeded or not args.keep_lease) and device_id:
                try:
                    release_farm_device(farm_url, farm_api_key, device_id, farm_insecure, logger)
                except Exception as exc:
                    logger.error("Failed to release ADB Farm lease: %s", exc)
                    cleanup_failed = True
        else:
            logger.warning("Remote outcome unresolved; leaving the adapter and lease untouched")
        session.close()
    return int(cleanup_failed)


def cancel_and_confirm(session, qira_url, run_id, save, logger):
    endpoint = f"{qira_url}/api/adapter/run/{quote(str(run_id), safe='')}"
    try:
        response = session.post(f"{endpoint}/cancel", json={}, timeout=10)
        raise_for_status_logged(response, "adapter/run/cancel", logger)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = poll_json(lambda timeout: session.get(endpoint, timeout=timeout),
                               "adapter/run/status", deadline, logger)
            if status.get("state") in {"completed", "failed", "cancelled"}:
                save(status["state"], result_url=status.get("result_url"),
                     result_batch_id=status.get("result_batch_id"))
                return
            time.sleep(2)
    except Exception as exc:
        logger.warning("Could not confirm cancellation of run %s: %s", run_id, exc)


def start_run(session, qira_url, device_id, variant, profile_id, repeats, action_core_version,
              device_name, android_build, qira_app_version, qira_package, logger, save,
              get_current, lease_deadline, consent_approver: Optional[FarmConsentApprover] = None):
    busy = {"starting", "running", "cancelling"}
    if (get_current() or {}).get("state") in busy:
        raise RuntimeError("User already has an active benchmark")

    logger.info("Calling POST /api/adapter/connect (mode=farm, device_id=%s)...", device_id)
    save("connecting_unknown", device_id=device_id, variant=variant, endpoint=qira_url)
    conn_resp = session.post(
        f"{qira_url}/api/adapter/connect",
        json={"mode": "farm", "device_id": device_id},
        timeout=60,
    )
    if 400 <= conn_resp.status_code < 500 and conn_resp.status_code not in {408, 429}:
        save("connection_rejected")
    raise_for_status_logged(conn_resp, "adapter/connect", logger)
    save("connecting", adapter_connected=True)

    runtime = ensure_paired_and_ready(
        session, qira_url, logger, save, lease_deadline,
        device_id=device_id, consent_approver=consent_approver,
    )
    if qira_package and runtime.get("qira_package") and runtime["qira_package"] != qira_package:
        raise RuntimeError("Adapter Qira package differs from the provisioning receipt")
    live_version = runtime.get("qira_version")
    if live_version and qira_app_version not in {"unknown", str(live_version)}:
        raise RuntimeError("Adapter Qira version differs from the provisioning receipt")
    if qira_app_version == "unknown":
        if not live_version:
            raise ValueError("Qira version could not be verified")
        qira_app_version = str(live_version)

    run_name, version = format_run_metadata(variant, action_core_version, device_name,
                                           android_build, qira_app_version)
    config = {
        "profile_id": profile_id, "run_name": run_name, "version": version, "repeats": repeats,
        "max_concurrent_requests": 1, "visibility": "everyone",
    }
    logger.info("Starting benchmark with config=%s", json.dumps(config))
    previous = get_current() or {}
    if previous.get("state") in busy:
        raise RuntimeError("User already has an active benchmark")
    if lease_deadline <= time.monotonic():
        raise TimeoutError("Lease budget expired before submitting benchmark")
    save("submitting", config=config, run_id=None, previous_id=previous.get("run_id") or previous.get("id"))
    run_resp = session.post(f"{qira_url}/api/adapter/run", json={"config": config}, timeout=30)
    if 400 <= run_resp.status_code < 500 and run_resp.status_code not in {408, 429}:
        save("rejected")
    raise_for_status_logged(run_resp, "adapter/run", logger)
    run_data = run_resp.json()
    run_id = run_data.get("run_id") or run_data.get("id")
    if not run_id:
        raise RuntimeError("POST /api/adapter/run did not return run_id")
    save("running", run_id=run_id)
    logger.info("Benchmark started (run_id=%s).", run_id)
    return run_id, True


if __name__ == "__main__":
    sys.exit(main())
