# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import hashlib
import sys
from pathlib import Path
from typing import Optional

import requests

from adrive.config import require_basic_auth, resolve_config, resolve_repo_path


def compute_file_hash(path: str, algorithm: str = "sha256") -> str:
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)  # 1 MiB buffer for hashing
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def short_sha1(path: str, length: int = 8) -> str:
    return compute_file_hash(path, "sha1")[:length]


def fetch_remote_checksums(
    base_url: str,
    repo: str,
    item_path: str,
    auth: tuple[str, str],
    head_headers: Optional[dict] = None,
) -> dict[str, Optional[str]]:
    """
    Retrieve remote checksums from Artifactory HEAD headers or GET /api/storage/{repo}/{item_path}.
    """
    checksums: dict[str, Optional[str]] = {"sha256": None, "sha1": None, "md5": None}

    if head_headers is not None:
        checksums["sha256"] = head_headers.get("X-Checksum-Sha256")
        checksums["sha1"] = head_headers.get("X-Checksum-Sha1")
        checksums["md5"] = head_headers.get("X-Checksum-Md5")

    if not checksums["sha256"] and not checksums["sha1"]:
        storage_url = f"{base_url}/api/storage/{repo}/{item_path.lstrip('/')}"
        r = requests.get(storage_url, auth=auth, timeout=60)
        r.raise_for_status()
        remote_cs = r.json().get("checksums", {})
        checksums["sha256"] = checksums["sha256"] or remote_cs.get("sha256")
        checksums["sha1"] = checksums["sha1"] or remote_cs.get("sha1")
        checksums["md5"] = checksums["md5"] or remote_cs.get("md5")

    return checksums


def verify_local_checksum(
    local_file: str,
    checksums: dict[str, Optional[str]],
) -> bool:
    """
    Verify local_file against Artifactory checksums (prefers sha256, falls back to sha1, then md5).
    Exits with code 1 if no remote checksum is available or if verification fails.
    """
    for algo in ("sha256", "sha1", "md5"):
        remote_hash = checksums.get(algo)
        if remote_hash:
            local_hash = compute_file_hash(local_file, algo)
            if local_hash.lower() == remote_hash.lower():
                print(f"[verify] Checksum verified ({algo.upper()}): {local_hash}")
                return True
            print(
                f"[verify] Checksum mismatch ({algo.upper()}) for {local_file}:\n"
                f"  expected (Artifactory): {remote_hash}\n"
                f"  actual   (local):       {local_hash}",
                file=sys.stderr,
            )
            sys.exit(1)

    print("[verify] No checksum metadata returned by Artifactory to verify against.", file=sys.stderr)
    sys.exit(1)


def verify_file(
    local_file: str,
    path: Optional[str] = None,
    name: Optional[str] = None,
    _id: Optional[str] = None,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    android_version: Optional[str] = None,
):
    """Verify a local file against its Artifactory artifact checksum."""
    from adrive.discovery import find_by_sha1_anywhere

    user, key = require_basic_auth()
    base_url, repo = resolve_config(base_url, repo)

    src = Path(local_file)
    if not src.is_file():
        print(f"File not found: {local_file}", file=sys.stderr)
        sys.exit(2)

    if _id and not name:
        print(f"[verify] Searching repository '{repo}' for SHA1={_id}...")
        resolved = find_by_sha1_anywhere(_id, base_url=base_url, repo=repo)
        if not resolved:
            print(f"No artifact with sha1={_id} found in repo {repo}", file=sys.stderr)
            sys.exit(4)
        p, resolved_name = resolved
    else:
        p = resolve_repo_path(android_version, path)
        resolved_name = name or src.name

    item_path = f"{p}/{resolved_name}" if p else resolved_name
    print(f"[verify] Fetching remote checksums for {repo}/{item_path}...")
    checksums = fetch_remote_checksums(base_url, repo, item_path, auth=(user, key))
    verify_local_checksum(str(src), checksums)
