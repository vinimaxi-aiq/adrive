# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

"""Run the pinned Qira readiness helper locally, with a sanitized process boundary."""

import asyncio
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote


PACKAGE = "com.lenovo.qira"
READY = frozenset({"ready", "already_ready"})
STATES = READY | {
    "setup_config_missing", "setup_config_invalid", "harness_unavailable", "portal_not_ready",
    "login_credentials_required", "login_challenge", "login_ui_unrecognized", "login_timeout",
    "login_failed", "identity_unverified", "account_mismatch", "credentials_transport_blocked",
    "portal_unresponsive", "portal_check_failed", "driver_bind_failed",
    "harness_driver_failed", "qira_launch_failed", "onboarding_failed",
    "onboarding_gate_stuck", "qira_pill_stuck", "focus_zone_unreachable",
    "harness_readiness_failed", "identity_check_failed", "worker_protocol_failed",
}
CHALLENGE = re.compile(
    r"verification code|one.time (?:password|code)|two.factor|two.step verification|"
    r"verify your identity|captcha|approve the sign.in|security key", re.I
)


def settings():
    raw_repo = os.environ.get("QIRA_TEST_REPO", "").strip()
    revision = os.environ.get("QIRA_TEST_REVISION", "").strip()
    python = os.environ.get("QIRA_TEST_PYTHON", "").strip()
    email = os.environ.get("QIRA_SECRET_LENOVO_ID_EMAIL", "").strip()
    password = os.environ.get("QIRA_SECRET_LENOVO_ID_PASSWORD", "")
    if not email or not password:
        return "login_credentials_required", None
    if not (raw_repo and revision and python):
        return "setup_config_missing", None
    try:
        dob = date.fromisoformat(os.environ["QIRA_TEST_ACCOUNT_DOB"])
        if not re.fullmatch(r"[a-fA-F0-9]{40}", revision) or "@" not in email:
            raise ValueError()
    except (ValueError, KeyError):
        return "setup_config_invalid", None
    repo = Path(raw_repo).expanduser().resolve()
    python_bin = Path(python).expanduser()
    # Keep a venv's executable path rather than resolving its symlink to system Python.
    if not python_bin.is_absolute() or not python_bin.is_file() or not repo.is_dir():
        return "harness_unavailable", None
    git = shutil.which("git")
    if not git:
        return "harness_unavailable", None
    try:
        def git_read(*args):
            return subprocess.check_output([git, "-C", str(repo), *args], text=True,
                                           stderr=subprocess.DEVNULL, timeout=15).strip()

        if (git_read("rev-parse", "HEAD").lower() != revision.lower()
                or git_read("status", "--porcelain", "--untracked-files=normal",
                            "--ignore-submodules=none")):
            return "setup_config_invalid", None
    except (OSError, subprocess.SubprocessError):
        return "harness_unavailable", None
    return None, (repo, python_bin, email, password, dob.isoformat())


def run_setup(config, target: str) -> str:
    repo, python, email, password, dob = config
    # Don't inherit other services' credentials or any ADB routing overrides.
    env = {key: value for key, value in os.environ.items() if key in {
        "PATH", "HOME", "USERPROFILE", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP",
        "TMPDIR", "LANG", "LC_ALL", "ADB_VENDOR_KEYS", "APPDATA", "LOCALAPPDATA",
    }}
    env.update(MOTORUN_DEVICE_SERIAL=target, ANDROID_SERIAL=target, DEVICE_SERIAL=target)
    with tempfile.TemporaryDirectory(prefix="adrive-qira-") as workdir:
        try:
            result = subprocess.run(
                [str(python), "-I", str(Path(__file__).resolve()), "--worker"],
                input=json.dumps({"repo": str(repo), "target": target, "email": email,
                                  "password": password, "dob": dob}),
                cwd=workdir, env=env, text=True, encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=150,
            )
        except subprocess.TimeoutExpired:
            return "login_timeout"
        except OSError:
            return "harness_unavailable"
    value = result.stdout.strip()
    return value if result.returncode == 0 and value in STATES else "worker_protocol_failed"


def portal_status(check, target: str) -> str:
    """Check configuration and the Portal provider without changing device settings."""
    try:
        if not check(target)[0]:
            return "portal_not_ready"
        result = subprocess.run(
            ["adb", "-s", target, "shell", "content", "query",
             "--uri", "content://com.mobilerun.portal/state"],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return "portal_unresponsive"
    except Exception:
        return "portal_check_failed"
    if result.returncode or not re.search(r'"status"\s*:\s*"success"', result.stdout):
        return "portal_unresponsive"
    return "ready"


class LoginChallenge(RuntimeError):
    pass


class LoginIdentityUnverified(RuntimeError):
    pass


async def verify_account(ui, email: str) -> str:
    # Use the same on-device Settings surface as qira-os-test's AIQ-222.
    for selector in ({"description": "Open navigation menu"}, {"text": "Settings"}):
        result = await ui.widget_click_by_selector(exact=True, **selector)
        if not result.startswith("Successfully tapped"):
            return "identity_unverified"
        await asyncio.sleep(0.5)

    try:
        for _ in range(6):
            if (PACKAGE in await ui.device_current_activity()
                    and await ui.widget_exists(text="Sign Out", exact=True)
                    and await ui.widget_exists(text="What are you looking for?", exact=True)):
                return ("ready" if await ui.widget_exists(text=email, exact=True) else "account_mismatch")
            await asyncio.sleep(0.5)
        return "identity_unverified"
    finally:
        if PACKAGE in await ui.device_current_activity():
            await ui.device_press(button="back")


async def ensure_session(ui, qira, portal_check, target, email, password, dob) -> str:
    if not portal_check(target)[0]:
        return "portal_not_ready"
    try:
        await ui.bind_device_serial(target)
    except Exception:
        return "driver_bind_failed"
    raw_ui = qira.device_ui
    type_text = qira.device_type
    challenged = False
    identity_blocked = False
    email_entered = False

    async def guarded_ui(*args, **kwargs):
        nonlocal challenged
        snapshot = await raw_ui(*args, **kwargs)
        if CHALLENGE.search(snapshot or ""):
            challenged = True
            raise LoginChallenge()
        return snapshot

    async def guarded_type(text, clear=False):
        nonlocal email_entered, identity_blocked
        if text in {email, password}:
            await guarded_ui()
            if text == password and not email_entered and not await ui.widget_exists(text=email, exact=True):
                # The password form may be prefilled for a different account.
                identity_blocked = True
                raise LoginIdentityUnverified()
        result = await type_text(text, clear=clear)
        if text == email and result.startswith("Typed text:"):
            email_entered = True
        return "Typed text: [redacted]" if result.startswith("Typed text:") else "Failed to type text."

    # Intercept the snapshots used by the readiness helper, not the Adapter
    # consent prompts. Unknown or challenged screens must not become success.
    qira.device_ui = guarded_ui
    qira.device_type = guarded_type
    try:
        result = await qira.qira_ensure_ready(
            preferred_account_label=f"Continue as {email}",
            lenovo_id_email=email, lenovo_id_password=password,
            dob_day=f"{dob.day:02}", dob_month=f"{dob.month:02}", dob_year=f"{dob.year:04}",
            timeout_seconds=105,
        )
        if challenged:
            return "login_challenge"
        if identity_blocked:
            return "identity_unverified"
        status = result.split(maxsplit=1)[0].split(":", 1)[0] if result.strip() else ""
        if status in {"READY", "ALREADY_READY"}:
            try:
                identity = await verify_account(ui, email)
            except Exception:
                return "identity_check_failed"
            return status.lower() if identity == "ready" else identity
        # Some harness paths wrap a NEEDS_INPUT result in a FAIL message.
        if "NEEDS_CREDENTIALS" in result:
            return "login_credentials_required"
        if "NEEDS_INPUT" in result or "VISUAL_COORDINATE_REQUEST" in result:
            return "login_ui_unrecognized"
        if "timed out" in result.lower():
            return "login_timeout"
        for marker, code in (
            ("could not get device driver", "harness_driver_failed"),
            ("never reached the foreground", "qira_launch_failed"),
            ("qira_onboarding did not reach", "onboarding_failed"),
            ("OOBE / DOB gate is still visible", "onboarding_gate_stuck"),
            ("GlassPillBarActivity still focused", "qira_pill_stuck"),
            ("could not reach a usable Focus Zone", "focus_zone_unreachable"),
        ):
            if marker in result:
                return code
        return "harness_readiness_failed"
    except LoginChallenge:
        return "login_challenge"
    except LoginIdentityUnverified:
        return "identity_unverified"
    except Exception:
        return "harness_readiness_failed"
    finally:
        qira.device_ui = raw_ui
        qira.device_type = type_text


def worker():
    if not ((3, 11) <= sys.version_info[:2] <= (3, 13)):
        return "harness_unavailable"
    data = json.load(sys.stdin)
    target, email, password = (data[key] for key in ("target", "email", "password"))
    if not target or target != os.environ.get("MOTORUN_DEVICE_SERIAL"):
        return "setup_config_invalid"
    repo = Path(data["repo"])
    sys.path[:0] = [str(repo / "motorunlib"), str(repo / "scripts"), str(repo)]
    # Do not let a future harness implementation put a credential in an OS
    # process command line. The pinned driver's normal ADB socket path remains usable.
    secrets = {variant for value in (email, password) for variant in (
        value, quote(value, safe=""), b64encode(value.encode()).decode(),
    )}
    transport_blocked = False

    def reject_secret_argv(event, args):
        nonlocal transport_blocked
        if event in {"subprocess.Popen", "os.exec", "os.posix_spawn", "os.system"}:
            command = args[0] if event == "os.system" else args[1]
            parts = command if isinstance(command, (list, tuple)) else (command,)
            if any(secret and secret in os.fsdecode(part) for part in parts for secret in secrets):
                transport_blocked = True
                raise LoginChallenge()

    sys.addaudithook(reject_secret_argv)
    with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
        # Libraries may report exception details or echo input. Only the
        # fixed outcome below is ever returned to the parent or its logs.
        try:
            import device_portal
            import motorun_library
            import qira_library
        except Exception:
            return "harness_unavailable"
        if qira_library.QIRA_PACKAGE != PACKAGE:
            return "setup_config_invalid"
        portal = portal_status(device_portal.check, target)
        if portal not in READY:
            return "credentials_transport_blocked" if transport_blocked else portal

        try:
            outcome = asyncio.run(ensure_session(motorun_library, qira_library, lambda _: (True, ""),
                                                 target, email, password, date.fromisoformat(data["dob"])))
        except Exception:
            outcome = "worker_protocol_failed"
    return "credentials_transport_blocked" if transport_blocked else outcome


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        sys.exit("This bridge is called by provision_device.py")
    try:
        print(worker())
    except Exception:
        print("worker_protocol_failed")
