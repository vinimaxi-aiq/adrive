# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import hashlib
import re
from pathlib import Path


def artifact_path(directory: Path, filename: object) -> Path:
    if (not isinstance(filename, str) or not filename or filename.startswith(".")
            or re.search(r"[/\\:\x00-\x1f]", filename)
            or filename.lower() in {"sync.log", "latest_build.json"}):
        raise ValueError(f"Invalid artifact filename: {filename!r}")
    path = directory / filename
    if path.is_symlink():
        raise ValueError(f"Artifact path must not be a symlink: {path}")
    return path


def digest(path: Path, algorithm: str = "sha256") -> str:
    result = hashlib.new(algorithm)
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def verified_artifact(directory: Path, meta: dict, *, allow_missing_digest: bool = False):
    if not meta:
        return None
    path = artifact_path(directory, meta.get("filename"))
    size = int(meta.get("size") or 0)
    if size <= 0 or not path.is_file() or path.stat().st_size != size:
        return None
    for key, algorithm in (("local_sha256", "sha256"), ("sha2", "sha256"), ("sha1", "sha1")):
        if expected := meta.get(key):
            return path if digest(path, algorithm) == expected.lower() else None
    return path if allow_missing_digest else None
