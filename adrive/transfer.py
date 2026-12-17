# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import fnmatch
import json
import os
import sys
import threading
import tempfile
import time
from json import JSONDecodeError
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import requests

from adrive.config import (
    CHUNK,
    DEFAULT_APK_PATTERN,
    DEFAULT_APK_VARIANT,
    require_basic_auth,
    resolve_config,
    resolve_repo_path,
)
from adrive.extract import perform_extraction
from adrive.verify import (
    compute_file_hash,
    fetch_remote_checksums,
    short_sha1,
    verify_local_checksum,
)


def human(n: int) -> str:
    size = float(n)
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or u == "TB":
            return f"{size:.2f} {u}"
        size /= 1024.0
    return f"{n} B"


def human_duration(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d > 0:
        return f"{d}d {h}h {m}m {s}s"
    if h > 0:
        return f"{h}h {m}m {s}s"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


def progress(prefix: str, done: int, total: int, start: float, base_done: int = 0):
    elapsed = max(time.time() - start, 1e-6)
    speed = (done - base_done) / elapsed
    eta = (total - done) / speed if speed > 0 and total else 0
    pct = (done / total) if total else 0
    bar = "#" * int(pct * 30) + "-" * (30 - int(pct * 30))
    sys.stdout.write(
        f"\r{prefix} [{bar}] {pct * 100:6.2f}% {human(done)}/{human(total)} "
        f"speed={human(int(speed))}/s elapsed={human_duration(elapsed)} ETA={human_duration(eta)}\033[K"
    )
    sys.stdout.flush()


class ProgressFile:
    """File-like wrapper with __len__ so requests sets Content-Length; shows progress during read()."""

    def __init__(self, path: str):
        self.f = open(path, "rb")
        self.total = os.path.getsize(path)
        self.read_bytes = 0
        self.start = time.time()

    def __len__(self):
        return self.total

    def read(self, amt=CHUNK):
        data = self.f.read(amt)
        if not data:
            return b""
        self.read_bytes += len(data)
        progress("Uploading", self.read_bytes, self.total, self.start)
        return data

    def close(self):
        self.f.close()


def _with_hash_suffix(filename: str, suffix: str) -> str:
    """
    Insert __<suffix> before the extension, or at the end if no extension.
    e.g. 'a.apk' -> 'a__abcd1234.apk', 'README' -> 'README__abcd1234'
    """
    if "." in filename and not filename.startswith("."):
        base, ext = filename.rsplit(".", 1)
        return f"{base}__{suffix}.{ext}"
    return f"{filename}__{suffix}"


def _load_find_latest_json(from_json: str) -> dict:
    raw = sys.stdin.read() if from_json == "-" else Path(from_json).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object from find-latest output.")
    return data


def _parse_download_url(download_url: str) -> tuple[Optional[str], Optional[str], Optional[str], str]:
    """
    Parse an Artifactory download URL into (base_url, repo, item_path, filename).
    """
    parsed = urlsplit(download_url)
    filename = Path(parsed.path).name or "artifact.bin"
    if "/artifactory/" in parsed.path:
        prefix, rest = parsed.path.split("/artifactory/", 1)
        base_url = f"{parsed.scheme}://{parsed.netloc}{prefix}/artifactory"
        parts = rest.strip("/").split("/", 1)
        repo = parts[0] if parts and parts[0] else None
        item_path = parts[1] if len(parts) > 1 else filename
        return base_url, repo, item_path, filename
    return None, None, None, filename


def upload(
    dest_path: Optional[str],
    local_file: str,
    filename_override: Optional[str] = None,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    android_version: Optional[str] = None,
):
    """Deploy Artifact (PUT /{repo}/{path}/{filename}) with a simple hash suffix."""
    user, key = require_basic_auth()
    base_url, repo = resolve_config(base_url, repo)

    src = Path(local_file)
    if not src.is_file():
        print(f"File not found: {local_file}", file=sys.stderr)
        sys.exit(2)

    targetpath = resolve_repo_path(android_version, dest_path)

    original_name = filename_override or src.name
    short_hash = short_sha1(str(src), length=8)
    filename = _with_hash_suffix(original_name, short_hash)

    url = f"{base_url}/{repo}/{targetpath}/{filename}"
    print(f"[upload] Deploying {src} ({human(src.stat().st_size)}) -> {repo}/{targetpath}/{filename}")

    pf = ProgressFile(str(src))
    try:
        resp = requests.put(
            url,
            data=pf,
            auth=(user, key),
            headers={"Content-Type": "application/octet-stream"},
            timeout=300,
        )
        sys.stdout.write("\n")
        resp.raise_for_status()
    except requests.HTTPError:
        sys.stdout.write("\n")
        try:
            msg = json.dumps(resp.json(), indent=2)
        except JSONDecodeError:
            msg = resp.text
        print(f"HTTP error: {msg}", file=sys.stderr)
        sys.exit(1)
    finally:
        pf.close()

    print("[upload] Upload complete.")
    try:
        print(json.dumps(resp.json(), indent=2))
    except JSONDecodeError:
        print(resp.text)


def download(
    path: Optional[str],
    name: Optional[str],
    last: bool,
    _id: Optional[str],
    out: Optional[str],
    extract: bool = False,
    verify: bool = False,
    if_newer: bool = False,
    base_url: Optional[str] = None,
    repo: Optional[str] = None,
    android_version: Optional[str] = None,
    download_url: Optional[str] = None,
    item_path_arg: Optional[str] = None,
    from_json: Optional[str] = None,
    out_dir: Optional[str] = None,
    version: Optional[str] = None,
    variant: Optional[str] = None,
    app_path: Optional[str] = None,
    pattern: Optional[str] = None,
):
    """Retrieve Artifact (GET /{repo}/{path}/{filename}) with progress."""
    from adrive.discovery import _matches_version, find_by_sha1_anywhere, find_latest_apk

    user, key = require_basic_auth()

    remote_sha1: Optional[str] = None
    remote_sha2: Optional[str] = None
    build_folder: Optional[str] = None
    submitted_at: Optional[str] = None

    if from_json:
        print(f"[download] Reading build metadata from '{from_json}'...")
        meta = _load_find_latest_json(from_json)
        download_url = download_url or meta.get("download_url")
        item_path_arg = item_path_arg or meta.get("path")
        repo = repo or meta.get("repo") or meta.get("device")
        remote_sha1 = meta.get("sha1")
        remote_sha2 = meta.get("sha2")
        build_folder = meta.get("build_folder") or meta.get("software_folder")
        submitted_at = meta.get("lastModified")
    elif (
        version
        and not download_url
        and not item_path_arg
        and not name
        and not _id
        and path is None
        and (app_path or variant or os.getenv("ARTIFACTORY_APPS_PATH"))
    ):
        meta = find_latest_apk(
            pattern=pattern or DEFAULT_APK_PATTERN,
            variant=variant or DEFAULT_APK_VARIANT,
            base_url=base_url,
            repo=repo,
            app_path=app_path,
            version=version,
            emit_output=False,
        )
        download_url = meta.get("download_url")
        item_path_arg = meta.get("path")
        repo = repo or meta.get("repo")
        remote_sha1 = meta.get("sha1")
        remote_sha2 = meta.get("sha2")
        build_folder = meta.get("software_folder")
        submitted_at = meta.get("lastModified")

    if download_url:
        parsed_base, parsed_repo, parsed_item_path, filename = _parse_download_url(download_url)
        base_url = (base_url or os.getenv("ARTIFACTORY_URL") or parsed_base or "").strip().rstrip("/")
        repo = (repo or os.getenv("ARTIFACTORY_REPO") or parsed_repo or "").strip("/")
        if not base_url or not repo:
            base_url, repo = resolve_config(base_url, repo)
        item_path = (item_path_arg or parsed_item_path or filename).lstrip("/")
        name = filename
        url = download_url
    elif item_path_arg:
        base_url, repo = resolve_config(base_url, repo)
        item_path = item_path_arg.strip("/")
        name = Path(item_path).name
        url = f"{base_url}/{repo}/{item_path}"
    else:
        base_url, repo = resolve_config(base_url, repo)

        if _id and not name:
            print(f"[download] Searching repository '{repo}' for SHA1={_id}...")
            resolved = find_by_sha1_anywhere(_id, base_url=base_url, repo=repo)
            if not resolved:
                print(f"No artifact with sha1={_id} found in repo {repo}", file=sys.stderr)
                sys.exit(4)
            path_without_repo, name = resolved
            p = path_without_repo
            remote_sha1 = _id
            if not p:
                print("[download] Resolved SHA1 at repo root.")
        else:
            p = resolve_repo_path(android_version, path)

            if version and not name:
                list_url = f"{base_url}/api/storage/{repo}/{p}?list&deep=1&listFolders=0"
                print(f"[download] Querying version '{version}' under {repo}/{p}...")
                r = requests.get(list_url, auth=(user, key), timeout=60)
                r.raise_for_status()
                files = [
                    e for e in r.json().get("files", [])
                    if str(e.get("folder", "false")).lower() == "false"
                    and e.get("uri")
                    and _matches_version(e["uri"].lstrip("/"), version)
                    and (not pattern or fnmatch.fnmatch(Path(e["uri"]).name.lower(), pattern.lower()))
                ]
                if not files:
                    print(f"No files matching version '{version}' found under {repo}/{p}.", file=sys.stderr)
                    sys.exit(5)
                files.sort(key=lambda x: x.get("lastModified") or "", reverse=True)
                selected = files[0]
                name = selected["uri"].lstrip("/")
                remote_sha1 = selected.get("sha1")
                remote_sha2 = selected.get("sha2")
                submitted_at = selected.get("lastModified")
                print(f"[download] Selected versioned file: {name} (submitted: {submitted_at})")
            elif last and not name:
                list_url = f"{base_url}/api/storage/{repo}/{p}?list&deep=1&listFolders=0"
                print(f"[download] Querying latest file under {repo}/{p}...")
                r = requests.get(list_url, auth=(user, key), timeout=60)
                r.raise_for_status()
                files = [e for e in r.json().get("files", []) if str(e.get("folder", "false")).lower() == "false"]
                if not files:
                    print("No files found for --last.", file=sys.stderr)
                    sys.exit(5)
                files.sort(key=lambda x: x.get("lastModified") or "", reverse=True)
                latest = files[0]
                name = latest["uri"].lstrip("/")
                remote_sha1 = latest.get("sha1")
                submitted_at = latest.get("lastModified")
                print(f"[download] Selected latest file: {name} (submitted: {submitted_at})")

        if not name:
            print(
                "Must provide --name, --id, --last, --version, --download-url, --item-path, or --from-json",
                file=sys.stderr,
            )
            sys.exit(3)

        item_path = f"{p}/{name}" if p else name
        url = f"{base_url}/{repo}/{item_path}"

    default_filename = Path(name).name
    if out_dir:
        out = str(Path(out_dir) / (Path(out).name if out else default_filename))
    elif out:
        if out.endswith(("/", "\\")) or os.path.isdir(out):
            out = str(Path(out) / default_filename)
    else:
        out = default_filename

    out_parent = Path(out).parent
    if out_parent and str(out_parent) != ".":
        out_parent.mkdir(parents=True, exist_ok=True)

    print(f"[download] Target: {repo}/{item_path}")
    if build_folder:
        print(f"[download] Build folder: {build_folder} (submitted: {submitted_at or 'unknown'})")
    print(f"[download] Destination: {out}")

    # 1. Fetch file size and metadata using a HEAD request
    r_head = requests.head(url, auth=(user, key), allow_redirects=True, timeout=60)
    r_head.raise_for_status()
    total_size = int(r_head.headers.get("Content-Length", 0))
    content_type = r_head.headers.get("Content-Type")
    content_encoding = r_head.headers.get("Content-Encoding")
    head_sha1 = r_head.headers.get("X-Checksum-Sha1")
    head_sha256 = r_head.headers.get("X-Checksum-Sha256")
    last_modified_hdr = r_head.headers.get("Last-Modified") or submitted_at

    print(
        f"[download] Remote metadata: size={human(total_size)} ({total_size} bytes), "
        f"submitted/modified={last_modified_hdr or 'unknown'}"
    )

    if from_json and meta.get("size") is not None:
        expected = int(meta["size"])
        if expected <= 0 or (total_size and total_size != expected):
            raise ValueError("Artifact size from discovery and download metadata does not agree")
        total_size = expected
    if any(saved and head and saved.lower() != head.lower()
           for saved, head in ((remote_sha1, head_sha1), (remote_sha2, head_sha256))):
        raise ValueError("Artifact checksum from discovery and download metadata does not agree")
    checksums = {"sha256": remote_sha2 or head_sha256, "sha1": remote_sha1 or head_sha1}
    if (verify or (if_newer and os.path.isfile(out))) and not any(checksums.values()):
        checksums = fetch_remote_checksums(base_url, repo, item_path, auth=(user, key), head_headers=r_head.headers)
    if if_newer and os.path.isfile(out) and (not total_size or os.path.getsize(out) == total_size):
        for algorithm in ("sha256", "sha1", "md5"):
            if expected_hash := checksums.get(algorithm):
                if compute_file_hash(out, algorithm).lower() == expected_hash.lower():
                    print(f"[download] Local file '{out}' matches the remote {algorithm} checksum. Skipping download.")
                    return
                break

    with tempfile.TemporaryDirectory(prefix=".adrive-", dir=out_parent) as stage:
        staged = Path(stage) / "download.part"
        _retrieve(url, (user, key), staged, total_size)
        if verify or any(checksums.values()):
            print("[download] Verifying downloaded file checksum...")
            verify_local_checksum(str(staged), checksums)
        with staged.open("rb+") as handle:
            os.fsync(handle.fileno())
        os.replace(staged, out)
    print(f"[download] Saved to {out}")
    if extract:
        perform_extraction(out, content_type, content_encoding)


def _retrieve(url, auth, out: Path, total_size: int):
    """Write only to a private staging file; a full-size sparse file is not proof of transfer."""
    if total_size >= 10 * 1024 * 1024:
        thread_count = 4
        print(f"[download] Starting parallel download with {thread_count} threads...")

        with open(out, "wb") as f_alloc:
            f_alloc.truncate(total_size)

        chunk_size = total_size // thread_count
        ranges = []
        for i in range(thread_count):
            start_pos = i * chunk_size
            end_pos = (total_size - 1) if i == thread_count - 1 else (i + 1) * chunk_size - 1
            ranges.append((start_pos, end_pos))

        thread_progress = [0] * thread_count
        worker_success = [True] * thread_count

        def download_segment(tid, s_pos, e_pos):
            try:
                headers = {"Range": f"bytes={s_pos}-{e_pos}"}
                headers["Accept-Encoding"] = "identity"
                with requests.get(url, auth=auth, headers=headers, stream=True, timeout=300) as r_seg:
                    r_seg.raise_for_status()
                    if (r_seg.status_code != 206 or r_seg.headers.get("Content-Range") !=
                            f"bytes {s_pos}-{e_pos}/{total_size}"):
                        raise ValueError("Server returned an unexpected HTTP range")
                    with open(out, "r+b") as f:
                        f.seek(s_pos)
                        got = 0
                        expected_bytes = e_pos - s_pos + 1
                        for block in r_seg.raw.stream(1024 * 1024, decode_content=False):
                            if got + len(block) > expected_bytes:
                                raise ValueError("Range response exceeded expected byte count")
                            f.write(block)
                            got += len(block)
                            thread_progress[tid] = got
                        if got != expected_bytes:
                            raise ValueError("Range response ended before expected byte count")
            except Exception as ex:
                print(f"\nThread {tid} failed: {ex}", file=sys.stderr)
                worker_success[tid] = False

        threads_running = True

        def progress_printer():
            start_time = time.time()
            while threads_running:
                total_dl = sum(thread_progress)
                progress("Downloading (Parallel)", total_dl, total_size, start_time)
                time.sleep(0.2)
            total_dl = sum(thread_progress)
            progress("Downloading (Parallel)", total_dl, total_size, start_time)

        printer_thread = threading.Thread(target=progress_printer)
        printer_thread.start()

        workers = []
        for i, (s_pos, e_pos) in enumerate(ranges):
            w = threading.Thread(target=download_segment, args=(i, s_pos, e_pos))
            workers.append(w)
            w.start()

        for w in workers:
            w.join()

        threads_running = False
        printer_thread.join()
        sys.stdout.write("\n")

        if not all(worker_success):
            print("One or more download threads failed.", file=sys.stderr)
            sys.exit(1)

        return

    print("[download] Starting single-stream download...")
    with requests.get(url, auth=auth, headers={"Accept-Encoding": "identity"}, stream=True, timeout=300) as r:
        r.raise_for_status()
        if r.status_code != 200:
            raise ValueError("Server did not return a full artifact response")
        total = total_size or int(r.headers.get("Content-Length", 0))
        got = 0
        start = time.time()
        with open(out, "wb") as f:
            while True:
                chunk = r.raw.read(CHUNK, decode_content=False)
                if not chunk:
                    break
                got += len(chunk)
                if total and got > total:
                    raise ValueError("Artifact exceeded expected byte count")
                f.write(chunk)
                progress("Downloading", got, total, start)
        if total and got != total:
            raise ValueError("Artifact ended before expected byte count")
    sys.stdout.write("\n")
