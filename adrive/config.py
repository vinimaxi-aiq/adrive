# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import os
import sys
from typing import Optional

DEFAULT_ANDROID_VERSION = "17"
DEFAULT_FASTBOOT_PATTERN = "fastboot*.tar.gz"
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
