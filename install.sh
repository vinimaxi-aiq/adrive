#!/usr/bin/env bash
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -n "$SSH_CLIENT" ] || [ -n "$SSH_TTY" ]; then
    directory="/localrepo/$USER/.local/bin/"
else
    directory="$HOME/.local/bin/"
fi

function install_deps() {
    if [ -f "$SCRIPT_DIR/requirements.txt" ] && command -v python3 >/dev/null 2>&1; then
        if python3 -m pip --version >/dev/null 2>&1; then
            python3 -m pip install --user -r "$SCRIPT_DIR/requirements.txt"
        else
            echo "Warning: pip not found; please install dependencies from requirements.txt manually." >&2
        fi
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

function export_shortcut() {
    local export_line="export PATH=\"\$PATH:$directory\""
    if [ ! -f "$HOME/.bashrc" ]; then
        touch "$HOME/.bashrc"
    fi
    if ! grep -Fxq "$export_line" "$HOME/.bashrc"; then
        echo "$export_line" >> "$HOME/.bashrc"
        echo "line $export_line successfully added to bashrc"
    else
        echo "line $export_line already exists in bashrc"
    fi
}

function install() {
    install_deps
    create_directory
    create_symlink
    export_shortcut
    echo "adrive installed to $directory/adrive"
}

install
