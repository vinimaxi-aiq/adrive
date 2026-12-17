# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import fnmatch
import json
import re
import sys
from pathlib import Path
from typing import Optional

import requests

from adrive.config import (
    DEFAULT_APK_PATTERN,
    DEFAULT_APK_VARIANT,
    DEFAULT_FASTBOOT_PATTERN,
    load_basic_auth,
    require_basic_auth,
    resolve_android_version,
    resolve_apps_config,
    resolve_config,
    resolve_repo_path,
)


def _human_size(n: int) -> str:
    size = float(n)
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or u == "TB":
            return f"{size:.2f} {u}"
        size /= 1024.0
    return f"{n} B"


def list_files(
    path: Optional[str],
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    android_version: Optional[str] = None,
):
    """File List (GET /api/storage/{repo}/{path}?list&deep=1)"""
    user, key = require_basic_auth()
    base_url, repo = resolve_config(base_url, repo)

    p = resolve_repo_path(android_version, path)
    url = f"{base_url}/api/storage/{repo}/{p}?list&deep=1&listFolders=0"
    print(f"[list] Querying {url}...")
    r = requests.get(url, auth=(user, key), timeout=60)
    r.raise_for_status()
    data = r.json()

    files = [
        {
            "name": e.get("uri", "").lstrip("/"),
            "size": int(e.get("size", "0")) if isinstance(e.get("size"), str) else e.get("size", 0),
            "sha1": e.get("sha1"),
            "lastModified": e.get("lastModified"),
        }
        for e in data.get("files", [])
        if str(e.get("folder", "false")).lower() == "false"
    ]
    if not files:
        print(f"[list] No files found under {repo}/{p}.")
        return

    print(f"[list] Found {len(files)} file(s) under {repo}/{p}:\n")
    for f in files:
        print(f"  {f['name']}  size={_human_size(f['size'])}  sha1={f['sha1']}  lastModified={f['lastModified']}")


def find_by_sha1_anywhere(
    sha1: str,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    """
    Checksum Search (GET /api/search/checksum?sha1=...&repos=...)
    Returns (path_without_repo, filename) for the first match anywhere in the repo.
    """
    user, key = load_basic_auth()
    if not (user and key):
        return None
    base_url, repo = resolve_config(base_url, repo)
    url = f"{base_url}/api/search/checksum"
    params = {"sha1": sha1, "repos": repo}
    r = requests.get(url, auth=(user, key), params=params, timeout=60)
    r.raise_for_status()
    j = r.json()
    needle = f"/api/storage/{repo}/"
    for res in j.get("results", []):
        uri = res.get("uri", "")
        if needle in uri:
            sub = uri.split(needle, 1)[1]  # "{path}/{filename}"
            parts = sub.strip("/").split("/")
            if parts:
                filename = parts[-1]
                path_without_repo = "/".join(parts[:-1])  # may be empty
                return path_without_repo, filename
    return None


def fastboot_rank(
    rel_uri: str,
    target_variant: Optional[str] = None,
) -> Optional[tuple[int, int, str]]:
    """
    Rank a fastboot artifact path by variant and CID preference.
    Returns (variant_rank, cid_rank, variant_label) or None if it does not match.
      - When target_variant is provided (e.g. 'secure', 'user', 'userdebug'):
        only matches that variant (variant_rank=0).
      - When target_variant is None:
        prefers userdebug (0) over user (1), excluding other variants.
      - cid_rank: cid50=0, no cid0/cid50=1, cid0=2
    """
    lower_uri = rel_uri.lstrip("/").lower()
    parts = [seg for seg in lower_uri.split("/") if seg]
    filename = parts[-1] if parts else ""

    if target_variant and target_variant.strip():
        tv = target_variant.strip().lower()
        matched = (
            tv in parts
            or f"_{tv}_" in filename
            or f"-{tv}-" in filename
            or f"_{tv}." in filename
        )
        if not matched:
            return None
        variant_rank = 0
        variant_label = tv
    else:
        if "userdebug" in parts or "_userdebug_" in filename:
            variant_rank = 0
            variant_label = "userdebug"
        elif "user" in parts or "_user_" in filename:
            variant_rank = 1
            variant_label = "user"
        else:
            return None

    if "cid50" in parts or "-cid50" in filename or "_cid50" in filename:
        cid_rank = 0
    elif "cid0" in parts or "-cid0" in filename or "_cid0" in filename:
        cid_rank = 2
    else:
        cid_rank = 1

    return (variant_rank, cid_rank, variant_label)


def find_latest_build(
    pattern: str = DEFAULT_FASTBOOT_PATTERN,
    path: Optional[str] = None,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    android_version: Optional[str] = None,
    as_json: bool = True,
    variant: Optional[str] = None,
) -> dict:
    """
    Walk build folders matching A{android_version}* newest-to-oldest under {repo}/{android_version}
    and return the most recent fastboot file (preferring userdebug > user by default, or an explicit
    --variant such as 'secure', 'user', or 'userdebug'; cid50 > cid0).
    Step-by-step discovery findings are logged to stderr so stdout stays valid JSON.
    """
    user, key = require_basic_auth()
    base_url, repo = resolve_config(base_url, repo)

    resolved_version = resolve_android_version(android_version)
    folder_prefix = f"A{resolved_version}".lower()
    p = resolve_repo_path(resolved_version, path)
    url = f"{base_url}/api/storage/{repo}/{p}?list&deep=1&listFolders=0"
    variant_desc = variant.strip().lower() if (variant and variant.strip()) else "userdebug (fallback: user)"

    print(
        f"[discover] Querying {repo}/{p} (Android {resolved_version}, pattern='{pattern}', variant='{variant_desc}')...",
        file=sys.stderr,
    )
    r = requests.get(url, auth=(user, key), timeout=60)
    r.raise_for_status()
    data = r.json()

    files = [
        e for e in data.get("files", [])
        if str(e.get("folder", "false")).lower() == "false" and e.get("uri")
    ]
    if not files:
        print(f"[discover] No files found under {repo}/{p}.", file=sys.stderr)
        sys.exit(5)

    all_folder_names: set[str] = set()
    folders: dict[str, list[dict]] = {}
    for entry in files:
        rel_uri = entry["uri"].lstrip("/")
        build_folder = rel_uri.split("/", 1)[0]
        all_folder_names.add(build_folder)
        if not build_folder.lower().startswith(folder_prefix):
            continue
        folders.setdefault(build_folder, []).append(entry)

    skipped_folders = len(all_folder_names) - len(folders)
    print(
        f"[discover] Scanned {len(files)} file(s) across {len(all_folder_names)} folder(s); "
        f"matched {len(folders)} 'A{resolved_version}*' build folder(s) (skipped {skipped_folders}).",
        file=sys.stderr,
    )

    if not folders:
        print(
            f"[discover] No build folders starting with 'A{resolved_version}' found under {repo}/{p}.",
            file=sys.stderr,
        )
        sys.exit(5)

    sorted_folders = sorted(
        folders.items(),
        key=lambda kv: max((item.get("lastModified") or "" for item in kv[1]), default=""),
        reverse=True,
    )

    for folder_name, folder_files in sorted_folders:
        folder_submitted = max((item.get("lastModified") or "" for item in folder_files), default="")
        ranked_matches = []
        for item in folder_files:
            if not fnmatch.fnmatch(Path(item["uri"]).name.lower(), pattern.lower()):
                continue
            rank = fastboot_rank(item["uri"], target_variant=variant)
            if rank is not None:
                ranked_matches.append((rank, item))

        if ranked_matches:
            # Sort by newest lastModified first, then stably by (variant_rank, cid_rank)
            ranked_matches.sort(key=lambda pair: pair[1].get("lastModified") or "", reverse=True)
            ranked_matches.sort(key=lambda pair: (pair[0][0], pair[0][1]))
            best_rank, best = ranked_matches[0]
            rel_uri = best["uri"].lstrip("/")
            item_path = f"{p}/{rel_uri}"
            size_bytes = int(best.get("size", 0)) if isinstance(best.get("size"), (int, str)) else 0
            variant_label = best_rank[2]
            cid_label = {0: "cid50", 1: "default", 2: "cid0"}[best_rank[1]]

            result = {
                "device": repo,
                "android_version": resolved_version,
                "build_folder": folder_name,
                "variant": variant_label,
                "cid": cid_label,
                "filename": Path(rel_uri).name,
                "path": item_path,
                "download_url": f"{base_url}/{repo}/{item_path}",
                "size": size_bytes,
                "size_human": _human_size(size_bytes),
                "lastModified": best.get("lastModified"),
                "sha1": best.get("sha1"),
                "sha2": best.get("sha2"),
            }
            print(
                f"[discover] Selected build '{result['build_folder']}' "
                f"(submitted: {result['lastModified']}, variant={variant_label}, cid={cid_label}, "
                f"size={result['size_human']}, candidates={len(ranked_matches)}).",
                file=sys.stderr,
            )
            if as_json:
                print(json.dumps(result, indent=2))
            else:
                print(f"Device:           {result['device']}")
                print(f"Android Version:  {result['android_version']}")
                print(f"Build Folder:     {result['build_folder']}")
                print(f"Variant / CID:    {result['variant']} / {result['cid']}")
                print(f"File:             {result['filename']}")
                print(f"Artifactory Path: {result['device']}/{result['path']}")
                print(f"Download URL:     {result['download_url']}")
                print(f"Size:             {result['size_human']} ({result['size']} bytes)")
                print(f"Submitted:        {result['lastModified']}")
                print(f"SHA1:             {result['sha1']}")
                print(f"SHA2:             {result['sha2']}")
            return result

        print(
            f"[discover] Skipping '{folder_name}' (submitted: {folder_submitted}): "
            f"no matching '{pattern}' (variant='{variant_desc}') found.",
            file=sys.stderr,
        )

    print(
        f"[discover] No files matching '{pattern}' (variant='{variant_desc}') found in A{resolved_version}* folders under {repo}/{p}.",
        file=sys.stderr,
    )
    sys.exit(5)


def _matches_version(rel_uri: str, version: str) -> bool:
    """Match a build/version token (e.g. '421') against a file stem or folder name."""
    target = (version or "").strip().lower()
    if not target:
        return True
    cleaned = rel_uri.strip("/")
    if not cleaned:
        return False
    parts = [p.lower() for p in cleaned.split("/") if p]
    filename = parts[-1]
    stem = Path(filename).stem.lower()
    pattern = re.compile(rf"(?:^|[-_]){re.escape(target)}(?:$|[-_])")
    if filename == target or pattern.search(stem):
        return True
    return any(pattern.search(part) for part in parts[:-1])


def find_latest_apk(
    pattern: str = DEFAULT_APK_PATTERN,
    variant: str = DEFAULT_APK_VARIANT,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    app_path: Optional[str] = None,
    as_json: bool = True,
    version: Optional[str] = None,
    emit_output: bool = True,
) -> dict:
    """
    Find an APK under {repo}/{app_path}/.../android/{variant}/.
    When version is None, looks strictly inside the single most recent software folder.
    When version is provided, scans software folders newest-first for a matching version.
    """
    user, key = require_basic_auth()
    base_url, repo, resolved_app_path = resolve_apps_config(base_url, repo, app_path)
    variant_norm = variant.strip().lower()
    version_norm = version.strip() if version and version.strip() else None

    url = f"{base_url}/api/storage/{repo}/{resolved_app_path}?list&deep=1&listFolders=0"
    print(
        f"[discover-apk] Querying {repo}/{resolved_app_path} "
        f"(variant='{variant_norm}', pattern='{pattern}'"
        + (f", version='{version_norm}'" if version_norm else "")
        + ")...",
        file=sys.stderr,
    )
    r = requests.get(url, auth=(user, key), timeout=60)
    r.raise_for_status()
    data = r.json()

    files = [
        e for e in data.get("files", [])
        if str(e.get("folder", "false")).lower() == "false" and e.get("uri")
    ]
    if not files:
        print(f"[discover-apk] No files found under {repo}/{resolved_app_path}.", file=sys.stderr)
        sys.exit(5)

    folders: dict[str, list[dict]] = {}
    for entry in files:
        rel_uri = entry["uri"].lstrip("/")
        if "/" not in rel_uri:
            continue
        software_folder = rel_uri.split("/", 1)[0]
        folders.setdefault(software_folder, []).append(entry)

    if not folders:
        print(
            f"[discover-apk] No software folders found under {repo}/{resolved_app_path}.",
            file=sys.stderr,
        )
        sys.exit(5)

    sorted_folders = sorted(
        folders.items(),
        key=lambda kv: max((item.get("lastModified") or "" for item in kv[1]), default=""),
        reverse=True,
    )

    if version_norm is None:
        newest_folder, folder_files = sorted_folders[0]
        newest_submitted = max((item.get("lastModified") or "" for item in folder_files), default="unknown")

        print(
            f"[discover-apk] Scanned {len(files)} file(s) across {len(folders)} software folder(s); "
            f"newest folder is '{newest_folder}' (submitted: {newest_submitted}).",
            file=sys.stderr,
        )

        expected_prefix = f"{newest_folder}/android/{variant_norm}/".lower()
        available_variants: set[str] = set()
        matches: list[dict] = []

        for item in folder_files:
            rel_uri = item["uri"].lstrip("/")
            parts = rel_uri.split("/")
            if len(parts) >= 4 and parts[1].lower() == "android":
                available_variants.add(parts[2].lower())

            if rel_uri.lower().startswith(expected_prefix) and fnmatch.fnmatch(
                Path(rel_uri).name.lower(), pattern.lower()
            ):
                matches.append(item)

        if not matches:
            avail_str = ", ".join(sorted(available_variants)) if available_variants else "none"
            print(
                f"[discover-apk] ERROR: No '{pattern}' found in '{newest_folder}/android/{variant_norm}/' "
                f"(submitted: {newest_submitted}). Available android variants in '{newest_folder}': {avail_str}. "
                "Aborting without fallback.",
                file=sys.stderr,
            )
            sys.exit(5)

        matches.sort(key=lambda item: item.get("lastModified") or "", reverse=True)
        best = matches[0]
        selected_folder = newest_folder
    else:
        print(
            f"[discover-apk] Scanning {len(files)} file(s) across {len(folders)} software folder(s) "
            f"for version '{version_norm}'...",
            file=sys.stderr,
        )
        best = None
        selected_folder = ""
        for folder_name, folder_files in sorted_folders:
            expected_prefix = f"{folder_name}/android/{variant_norm}/".lower()
            folder_matches = [
                item for item in folder_files
                if (rel := item["uri"].lstrip("/")).lower().startswith(expected_prefix)
                and fnmatch.fnmatch(Path(rel).name.lower(), pattern.lower())
                and _matches_version(rel, version_norm)
            ]
            if folder_matches:
                folder_matches.sort(key=lambda item: item.get("lastModified") or "", reverse=True)
                best = folder_matches[0]
                selected_folder = folder_name
                break

        if best is None:
            print(
                f"[discover-apk] ERROR: No '{pattern}' matching version '{version_norm}' found under "
                f"{repo}/{resolved_app_path}/*/android/{variant_norm}/.",
                file=sys.stderr,
            )
            sys.exit(5)

    rel_uri = best["uri"].lstrip("/")
    item_path = f"{resolved_app_path}/{rel_uri}"
    size_bytes = int(best.get("size", 0)) if isinstance(best.get("size"), (int, str)) else 0

    result = {
        "repo": repo,
        "app_path": resolved_app_path,
        "software_folder": selected_folder,
        "variant": variant_norm,
        "filename": Path(rel_uri).name,
        "path": item_path,
        "download_url": f"{base_url}/{repo}/{item_path}",
        "size": size_bytes,
        "size_human": _human_size(size_bytes),
        "lastModified": best.get("lastModified"),
        "sha1": best.get("sha1"),
        "sha2": best.get("sha2"),
    }
    print(
        f"[discover-apk] Selected APK '{result['filename']}' from '{selected_folder}' "
        f"(submitted: {result['lastModified']}, variant={variant_norm}, size={result['size_human']}).",
        file=sys.stderr,
    )
    if emit_output:
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Repository:       {result['repo']}")
            print(f"App Path:         {result['app_path']}")
            print(f"Software Folder:  {result['software_folder']}")
            print(f"Variant:          {result['variant']}")
            print(f"File:             {result['filename']}")
            print(f"Artifactory Path: {result['repo']}/{result['path']}")
            print(f"Download URL:     {result['download_url']}")
            print(f"Size:             {result['size_human']} ({result['size']} bytes)")
            print(f"Submitted:        {result['lastModified']}")
            print(f"SHA1:             {result['sha1']}")
            print(f"SHA2:             {result['sha2']}")
    return result
