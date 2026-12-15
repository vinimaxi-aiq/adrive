#!/usr/bin/env bash
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -n "$SSH_CLIENT" ] || [ -n "$SSH_TTY" ]; then
    directory="/localrepo/$USER/.local/bin"
else
    directory="$HOME/.local/bin"
fi
directory="${directory%/}"

function install_deps() {
    if ! command -v python3 >/dev/null 2>&1; then
        echo "Error: python3 is required but not found in PATH." >&2
        exit 1
    fi

    if python3 -m pip --version >/dev/null 2>&1; then
        if [ -f "$SCRIPT_DIR/requirements.txt" ]; then
            python3 -m pip install --user -r "$SCRIPT_DIR/requirements.txt"
        fi
        if [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
            python3 -m pip install --user --no-deps -e "$SCRIPT_DIR" >/dev/null 2>&1 || true
        fi
    else
        echo "Warning: pip not found; please install dependencies from requirements.txt manually." >&2
    fi
}

function create_directory() {
    if [ ! -d "$directory" ]; then
        mkdir -p "$directory"
    fi
}

function create_symlink() {
    chmod +x "$SCRIPT_DIR/adrive.py"
    ln -sf "$SCRIPT_DIR/adrive.py" "$directory/adrive"
}

function add_path_to_rc() {
    local rc_file="$1"
    local export_line="export PATH=\"\$PATH:$directory\""
    if [ ! -f "$rc_file" ]; then
        touch "$rc_file"
    fi
    if ! grep -Fxq "$export_line" "$rc_file"; then
        echo "$export_line" >> "$rc_file"
        echo "Added $directory to PATH in $rc_file"
    else
        echo "$directory already in PATH in $rc_file"
    fi
}

function export_shortcut() {
    add_path_to_rc "$HOME/.bashrc"
    if [ -f "$HOME/.zshrc" ]; then
        add_path_to_rc "$HOME/.zshrc"
    fi
}

function verify_install() {
    if "$directory/adrive" --help >/dev/null 2>&1; then
        echo "Verified: $directory/adrive is runnable."
    else
        echo "Warning: $directory/adrive --help failed; check your Python environment." >&2
        exit 1
    fi
}

function install() {
    install_deps
    create_directory
    create_symlink
    export_shortcut
    verify_install
    echo "Done! Run 'source ~/.bashrc' (or open a new terminal), then run 'adrive --help' from anywhere."
}

install
