# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import os
import sys
from typing import Optional

DEFAULT_ANDROID_VERSION = "17"
DEFAULT_FASTBOOT_PATTERN = "fastboot*.tar.gz"
DEFAULT_APK_VARIANT = "debug"
APK_VARIANTS = ("debug", "priv", "release")
DEFAULT_APK_PATTERN = "*.apk"
CHUNK = 8 * 1024 * 1024  # 8 MiB chunks


def resolve_config(url: Optional[str] = None, repo: Optional[str] = None) -> tuple[str, str]:
    """Resolve mandatory Artifactory base URL and repository from CLI args or env vars."""
    base_url = (url or os.getenv("ARTIFACTORY_URL") or "").strip().rstrip("/")
    if not base_url:
        print(
            "Artifactory URL is required: pass --url <base_url> or set ARTIFACTORY_URL.",
            file=sys.stderr,
        )
        sys.exit(1)

    repo_name = (repo or os.getenv("ARTIFACTORY_REPO") or "").strip("/")
    if not repo_name:
        print(
            "Repository is required: pass --repo <device_repo> or set ARTIFACTORY_REPO.",
            file=sys.stderr,
        )
        sys.exit(1)

    return base_url, repo_name


def resolve_apps_config(
    url: Optional[str] = None,
    repo: Optional[str] = None,
    app_path: Optional[str] = None,
) -> tuple[str, str, str]:
    """
    Resolve mandatory Artifactory base URL, apps repository, and base subpath
    for APK discovery from CLI args or environment variables.
    """
    base_url = (url or os.getenv("ARTIFACTORY_URL") or "").strip().rstrip("/")
    if not base_url:
        print(
            "Artifactory URL is required: pass --url <base_url> or set ARTIFACTORY_URL.",
            file=sys.stderr,
        )
        sys.exit(1)

    repo_name = (
        repo or os.getenv("ARTIFACTORY_APPS_REPO") or os.getenv("ARTIFACTORY_REPO") or ""
    ).strip("/")
    if not repo_name:
        print(
            "Apps repository is required: pass --repo <apps_repo> or set ARTIFACTORY_APPS_REPO / ARTIFACTORY_REPO.",
            file=sys.stderr,
        )
        sys.exit(1)

    resolved_path = (app_path or os.getenv("ARTIFACTORY_APPS_PATH") or "").strip("/")
    if not resolved_path:
        print(
            "Apps base path is required: pass --app-path <subpath> or set ARTIFACTORY_APPS_PATH.",
            file=sys.stderr,
        )
        sys.exit(1)

    return base_url, repo_name, resolved_path


def resolve_android_version(android_version: Optional[str] = None) -> str:
    """Resolve Android version folder (env: ARTIFACTORY_ANDROID_VERSION, default: 17)."""
    return (
        android_version
        or os.getenv("ARTIFACTORY_ANDROID_VERSION")
        or DEFAULT_ANDROID_VERSION
    ).strip("/")


def resolve_repo_path(android_version: Optional[str] = None, sub_path: Optional[str] = None) -> str:
    """
    Build repository path rooted at the Android version (default: 17).
    If sub_path is provided, append it under the Android version folder.
    """
    version = resolve_android_version(android_version)
    if sub_path and sub_path.strip():
        return f"{version}/{sub_path.strip('/')}"
    return version


def load_basic_auth() -> tuple[Optional[str], Optional[str]]:
    user = os.getenv("ARTIFACTORY_USER")
    key = os.getenv("ARTIFACTORY_API_KEY")
    return user, key


def require_basic_auth() -> tuple[str, str]:
    user, key = load_basic_auth()
    if not (user and key):
        print(
            "ARTIFACTORY_USER and ARTIFACTORY_API_KEY must be set (env vars or .env).",
            file=sys.stderr,
        )
        sys.exit(1)
    return user, key
