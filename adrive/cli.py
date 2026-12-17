# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import argparse
import json
import os
import sys
from pathlib import Path

import requests

from adrive.config import (
    APK_VARIANTS,
    DEFAULT_ANDROID_VERSION,
    DEFAULT_APK_PATTERN,
    DEFAULT_APK_VARIANT,
    DEFAULT_FASTBOOT_PATTERN,
)
from adrive.discovery import find_latest_apk, find_latest_build, list_files
from adrive.transfer import download, upload
from adrive.verify import verify_file


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Artifactory REST CLI")
    p.add_argument("--url", default=None, help="Artifactory base URL (required via --url or ARTIFACTORY_URL)")
    p.add_argument("--repo", default=None, help="Artifactory device repository (required via --repo or ARTIFACTORY_REPO)")
    p.add_argument(
        "--android-version",
        default=None,
        help=f"Android version folder inside repo (env: ARTIFACTORY_ANDROID_VERSION, default: {DEFAULT_ANDROID_VERSION})",
    )

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS, help="Artifactory base URL (required via --url or ARTIFACTORY_URL)")
    common.add_argument("--repo", default=argparse.SUPPRESS, help="Artifactory device repository (required via --repo or ARTIFACTORY_REPO)")
    common.add_argument(
        "--android-version",
        default=argparse.SUPPRESS,
        help=f"Android version folder inside repo (env: ARTIFACTORY_ANDROID_VERSION, default: {DEFAULT_ANDROID_VERSION})",
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    # upload
    up = sub.add_parser("upload", parents=[common], help="Upload (REST Deploy Artifact)")
    up.add_argument("--dest-path", required=False, help="Subpath under Android version folder")
    up.add_argument("--filename", help="Override filename in Artifactory")
    up.add_argument("file", help="Local file")
    up.set_defaults(func=lambda a: upload(
        a.dest_path,
        a.file,
        a.filename,
        base_url=a.url,
        repo=a.repo,
        android_version=a.android_version,
    ))

    # list
    ls = sub.add_parser("list", parents=[common], help="List files (REST File List)")
    ls.add_argument("--path", required=False, help="Subpath under Android version folder")
    ls.set_defaults(func=lambda a: list_files(
        a.path,
        base_url=a.url,
        repo=a.repo,
        android_version=a.android_version,
    ))

    # download
    dl = sub.add_parser("download", parents=[common], help="Download (REST Retrieve Artifact)")
    dl.add_argument("--path", required=False, help="Subpath under Android version folder")
    dl.add_argument("--name", help="Exact filename")
    dl.add_argument("--id", help="SHA1 id (resolve via REST Checksum Search across entire repo)")
    dl.add_argument("--last", action="store_true",
                    help="Download most recent file under Android version (and optional --path)")
    dl.add_argument("--version", help="Download artifact matching a version/build token (e.g. 421)")
    dl.add_argument("--app-path", default=None, help="Base subpath inside apps repo when downloading APK by --version")
    dl.add_argument("--variant", choices=list(APK_VARIANTS), default=None,
                    help="APK build variant under android/ when downloading by --version")
    dl.add_argument("--pattern", default=None, help="Filename glob filter when downloading by --version")
    dl.add_argument("--out", help="Output file path or directory")
    dl.add_argument("--out-dir", help="Designated output directory (keeps remote filename)")
    dl.add_argument("--download-url", help="Full Artifactory download_url (e.g. from find-latest JSON)")
    dl.add_argument("--item-path", help="Full path inside repository (e.g. path from find-latest JSON)")
    dl.add_argument("--from-json", help="Path to find-latest JSON file, or '-' to read from stdin")
    dl.add_argument("--extract", action="store_true", help="Extract downloaded file")
    dl.add_argument("--verify", action="store_true", help="Verify downloaded file SHA-256/SHA-1 against Artifactory")
    dl.add_argument("--if-newer", action="store_true", help="Skip download if local file SHA-1 matches remote artifact")
    dl.set_defaults(func=lambda a: download(
        a.path,
        a.name,
        a.last,
        a.id,
        a.out,
        a.extract,
        verify=a.verify,
        if_newer=a.if_newer,
        base_url=a.url,
        repo=a.repo,
        android_version=a.android_version,
        download_url=a.download_url,
        item_path_arg=a.item_path,
        from_json=a.from_json,
        out_dir=a.out_dir,
        version=a.version,
        variant=a.variant,
        app_path=a.app_path,
        pattern=a.pattern,
    ))

    # verify
    vf = sub.add_parser("verify", parents=[common], help="Verify local file checksum against Artifactory")
    vf.add_argument("file", help="Local file to verify")
    vf.add_argument("--path", required=False, help="Subpath under Android version folder")
    vf.add_argument("--name", help="Remote filename (defaults to local filename)")
    vf.add_argument("--id", help="SHA1 id (resolve via REST Checksum Search across entire repo)")
    vf.set_defaults(func=lambda a: verify_file(
        a.file,
        path=a.path,
        name=a.name,
        _id=a.id,
        base_url=a.url,
        repo=a.repo,
        android_version=a.android_version,
    ))

    # find-latest
    fl = sub.add_parser(
        "find-latest",
        parents=[common],
        help="Find the latest matching fastboot build across recent build folders",
    )
    fl.add_argument(
        "--pattern",
        default=DEFAULT_FASTBOOT_PATTERN,
        help=f"Filename glob pattern to match (default: {DEFAULT_FASTBOOT_PATTERN})",
    )
    fl.add_argument(
        "--variant",
        default=None,
        help="Build variant to match (e.g. userdebug, user, secure; default: userdebug with user fallback)",
    )
    fl.add_argument("--path", required=False, help="Subpath under Android version folder")
    fl.add_argument("--json", dest="as_json", action="store_true", default=True, help="Output result as JSON (default)")
    fl.add_argument("--text", dest="as_json", action="store_false", help="Output human-readable text instead of JSON")
    fl.set_defaults(func=lambda a: find_latest_build(
        pattern=a.pattern,
        path=a.path,
        base_url=a.url,
        repo=a.repo,
        android_version=a.android_version,
        as_json=a.as_json,
        variant=a.variant,
    ))

    # find-latest-apk
    apk = sub.add_parser(
        "find-latest-apk",
        parents=[common],
        help="Find an APK in the newest software folder under {repo}/{app_path}/android/{variant}",
    )
    apk.add_argument(
        "--app-path",
        default=None,
        help="Base subpath inside apps repo (required via --app-path or ARTIFACTORY_APPS_PATH)",
    )
    apk.add_argument(
        "--variant",
        choices=list(APK_VARIANTS),
        default=DEFAULT_APK_VARIANT,
        help=f"APK build variant under android/ (default: {DEFAULT_APK_VARIANT})",
    )
    apk.add_argument(
        "--pattern",
        default=DEFAULT_APK_PATTERN,
        help=f"APK filename glob pattern (default: {DEFAULT_APK_PATTERN})",
    )
    apk.add_argument(
        "--version",
        default=None,
        help="Optional build/version token to match across software folders (e.g. 421)",
    )
    apk.add_argument("--json", dest="as_json", action="store_true", default=True, help="Output result as JSON (default)")
    apk.add_argument("--text", dest="as_json", action="store_false", help="Output human-readable text instead of JSON")
    apk.set_defaults(func=lambda a: find_latest_apk(
        pattern=a.pattern,
        variant=a.variant,
        base_url=a.url,
        repo=a.repo,
        app_path=a.app_path,
        as_json=a.as_json,
        version=a.version,
    ))

    return p


def _parse_env_file_fallback(env_path: Path):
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


def _load_env_files():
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


def main(argv=None):
    _load_env_files()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except requests.HTTPError as e:
        msg = str(e)
        try:
            msg = json.dumps(e.response.json(), indent=2)
        except Exception:
            msg = e.response.text if e.response is not None else msg
        print(f"HTTP error: {msg}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
