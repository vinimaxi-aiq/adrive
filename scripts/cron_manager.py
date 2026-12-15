# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

"""Render and reconcile this repository's cron entries without touching other jobs."""

import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
VARIANTS = ("all", "debug", "priv", "release")
HELIOS_SCHEDULE = "0 */2 * * *"
ANDROID_SCHEDULE = "0 */12 * * *"
ANDROID_MARKER = "# android-build-sync"
MASTER_HELIOS = "# adrive-managed-helios"
LEGACY_HELIOS = tuple(f"# helios-apk-sync:{variant}" for variant in VARIANTS)
NO_CRONTAB = re.compile(r"no crontab for [^\r\n]+")
CONFIG_KEYS = {
    "HELIOS_CRON_ENABLED", "HELIOS_CRON_VARIANT", "HELIOS_CRON_SCHEDULE", "HELIOS_CRON_ARGS",
    "ANDROID_CRON_ENABLED", "ANDROID_CRON_SCHEDULE", "ANDROID_CRON_ARGS",
}


def load_config(path):
    settings = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.partition("=")
        if not sep or key not in CONFIG_KEYS or key in settings:
            raise ValueError(f"Unknown, duplicate or invalid cron setting: {key}")
        values = shlex.split(raw, comments=True)
        if len(values) != 1:
            raise ValueError(f"{key} must have one value (quote values with spaces)")
        settings[key] = values[0]
    return settings


def enabled(value):
    if value not in {"true", "false"}:
        raise ValueError("Cron enabled settings must be true or false")
    return value == "true"


def cron_line(job, schedule, variant, arguments, marker):
    fields = schedule.split()
    if len(fields) != 5 or any(not re.fullmatch(r"[a-zA-Z0-9*/,-]+", field) for field in fields):
        raise ValueError("Expected a five-field cron schedule")
    if variant not in VARIANTS:
        raise ValueError(f"Invalid Helios variant: {variant}")
    if any(arg == "--farm-api-key" or "api-key" in arg.partition("=")[0] for arg in arguments):
        raise ValueError("Put API keys in .env, not in scheduled arguments")
    if job == "helios":
        if any(arg == "--variant" or arg.startswith("--variant=") for arg in arguments):
            raise ValueError("Set the Helios cron variant separately from extra arguments")
        command = [sys.executable, str(ROOT / "sync_helios_apk.py"), "--cron", "--variant", variant]
        folder = Path.home() / "artifacts" / "helios"
    else:
        command = [sys.executable, str(ROOT / "sync_android_builds.py")]
        folder = Path.home() / "artifacts" / "android"
    # Cron treats % specially even inside shell quotes. Encode literal percent as an
    # escaped cron character, or reject backslash-percent (cron implementations differ).
    shell = (
        'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"; '
        f"mkdir -p {shlex.quote(str(folder))} && "
        f"{shlex.join(command + arguments)} >> {shlex.quote(str(folder / 'cron.log'))} 2>&1"
    )
    if any(char in shell for char in "\r\n\x00") or "\\%" in shell:
        raise ValueError("Cron command contains an unsupported control character or backslash-percent")
    return f"{' '.join(fields)} {shell.replace('%', chr(92) + '%')} {marker}"


def reconcile(current, rules):
    """Replace the first matching entry in place, remove duplicates, append missing jobs."""
    seen = set()
    result = []
    for line in current.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        for index, (markers, desired) in enumerate(rules):
            if not text.lstrip().startswith("#") and any(text.endswith(" " + marker) for marker in markers):
                if index not in seen and desired is not None:
                    result.append(line if text == desired else desired + "\n")
                seen.add(index)
                break
        else:
            result.append(line)
    for index, (_, desired) in enumerate(rules):
        if index not in seen and desired is not None:
            if result and not result[-1].endswith("\n"):
                result.append("\n")
            result.append(desired + "\n")
    return "".join(result)


def install(rules):
    import fcntl  # Linux only; do not silently operate without the shared lock.

    lock = Path.home() / ".adrive-crontab.lock"
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        env = {**os.environ, "LC_ALL": "C"}
        current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, env=env)
        if current.returncode != 0 and not (
            current.returncode == 1 and not current.stdout and NO_CRONTAB.fullmatch(current.stderr.strip())
        ):
            raise RuntimeError(f"Cannot read crontab (exit {current.returncode}): {current.stderr.strip()}")
        proposed = reconcile(current.stdout, rules)
        if proposed == current.stdout:
            print("Crontab unchanged.")
            return
        subprocess.run(["crontab", "-"], input=proposed, text=True, check=True, env=env)
        print("Updated managed crontab entries.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    dispatcher = argparse.ArgumentParser(description=__doc__)
    dispatcher.add_argument("job", choices=("all", "helios", "android"))
    job = dispatcher.parse_args(argv[:1]).job
    parser = argparse.ArgumentParser(description=f"Reconcile {job} scheduled jobs.")
    if job == "all":
        parser.add_argument("--config", type=Path, default=ROOT / "cron_jobs.conf")
        args = parser.parse_args(argv[1:])
    else:
        if job == "helios":
            parser.add_argument("--variant", choices=VARIANTS, default="all")
        parser.add_argument("--schedule", default=HELIOS_SCHEDULE if job == "helios" else ANDROID_SCHEDULE)
        parser.add_argument("--uninstall", action="store_true")
        args, extra = parser.parse_known_args(argv[1:])
        if "--" in extra:
            extra.remove("--")

    try:
        if job == "all":
            cfg = load_config(args.config)
            helios = cron_line("helios", cfg.get("HELIOS_CRON_SCHEDULE", HELIOS_SCHEDULE),
                               cfg.get("HELIOS_CRON_VARIANT", "all"),
                               shlex.split(cfg.get("HELIOS_CRON_ARGS", "")), MASTER_HELIOS) if enabled(
                                   cfg.get("HELIOS_CRON_ENABLED", "true")) else None
            android = cron_line("android", cfg.get("ANDROID_CRON_SCHEDULE", ANDROID_SCHEDULE), "all",
                                shlex.split(cfg.get("ANDROID_CRON_ARGS", "")), ANDROID_MARKER) if enabled(
                                    cfg.get("ANDROID_CRON_ENABLED", "false")) else None
            rules = [((MASTER_HELIOS, *LEGACY_HELIOS), helios), ((ANDROID_MARKER,), android)]
        else:
            variant = getattr(args, "variant", "all")
            marker = f"# adrive-manual-helios:{variant}" if job == "helios" else ANDROID_MARKER
            markers = (marker, f"# helios-apk-sync:{variant}") if job == "helios" else (marker,)
            rules = [(markers, None if args.uninstall else cron_line(job, args.schedule, variant, extra, marker))]
        install(rules)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Cron installation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
