# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

import mimetypes
import re
import subprocess

EXTRACT_MAPS = [
    {"mime": "application/zip", "ext": ".zip", "prog": "unzip", "attrs": ""},
    {"mime": "application/x-tar", "ext": ".tar", "prog": "tar", "attrs": "xf"},
    {"mime": "application/x-gzip", "ext": ".tar.gz", "prog": "tar", "attrs": "xzf"},
    {"mime": "application/gzip", "ext": ".gz", "prog": "gunzip", "attrs": ""},
    {"mime": "application/x-bzip2", "ext": ".bz2", "prog": "bunzip2", "attrs": ""},
    {"mime": "application/x-xz", "ext": ".xz", "prog": "unxz", "attrs": ""},
]


def normalize_filename(filename: str) -> str:
    """Strip trailing __[a-f0-9]{8} hash suffix before matching extension."""
    clean = re.sub(r"__[a-f0-9]{8}\.", ".", filename)
    clean = re.sub(r"__[a-f0-9]{8}$", "", clean)
    return clean


def perform_extraction(filename: str, content_type: str | None, content_encoding: str | None):
    eff_type = content_type
    if eff_type:
        eff_type = eff_type.split(";")[0].strip()

    if not eff_type or eff_type == "application/octet-stream":
        guessed_type, _ = mimetypes.guess_type(filename)
        eff_type = guessed_type

    prog = None
    attrs = None

    # 1. Try normalized filename extension matching first
    norm = normalize_filename(filename)
    for entry in EXTRACT_MAPS:
        if norm.lower().endswith(entry["ext"]):
            prog = entry["prog"]
            attrs = entry["attrs"]
            break

    # 2. Fall back to MIME type matching
    if not prog and eff_type:
        for entry in EXTRACT_MAPS:
            if eff_type.lower() == entry["mime"]:
                prog = entry["prog"]
                attrs = entry["attrs"]
                break

    if not prog:
        print(f"No standard extraction config found for file: {filename} (Type='{eff_type or '(unknown)'}')")
        return

    print(f"Extraction: Type='{eff_type or '(unknown)'}', Encoding='{content_encoding or '(null)'}' using '{prog}'")
    cmd = f"{prog} {attrs if attrs else ''} \"{filename}\""
    print(f"Executing: {cmd}")
    ret = subprocess.call(cmd, shell=True)
    if ret != 0:
        print(f"Extraction failed with code {ret}")
    else:
        print("Extraction successful.")
