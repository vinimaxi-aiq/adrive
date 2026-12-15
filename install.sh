#!/usr/bin/env bash
# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"

if [ -n "$SSH_CLIENT" ] || [ -n "$SSH_TTY" ]; then
    if [ -d "/localrepo/$USER" ] && [ -w "/localrepo/$USER" ]; then
        directory="/localrepo/$USER/.local/bin"
    else
        directory="$HOME/.local/bin"
    fi
else
    directory="$HOME/.local/bin"
fi
directory="${directory%/}"

function setup_venv_and_deps() {
    if ! command -v python3 >/dev/null 2>&1; then
        echo "Error: python3 is required but not found in PATH." >&2
        exit 1
    fi

    if [ ! -d "$VENV_DIR" ]; then
        echo "Creating virtual environment at $VENV_DIR..."
        if ! python3 -m venv "$VENV_DIR"; then
            echo "Error: failed to create venv. On Debian/Ubuntu, install python3-venv (e.g. 'sudo apt install python3-venv') or use 'pipx install -e .'." >&2
            exit 1
        fi
    fi

    if [ -f "$SCRIPT_DIR/requirements.txt" ]; then
        "$VENV_DIR/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
    fi
    "$VENV_DIR/bin/pip" install --no-deps -e "$SCRIPT_DIR"
}

function create_directory() {
    if [ ! -d "$directory" ]; then
        mkdir -p "$directory"
    fi
}

function create_symlink() {
    chmod +x "$SCRIPT_DIR/adrive.py"
    ln -sf "$VENV_DIR/bin/adrive" "$directory/adrive"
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

function check_env_file() {
    if [ ! -f "$SCRIPT_DIR/.env" ] && [ -f "$SCRIPT_DIR/.env.example" ]; then
        echo "Note: No .env file found. Run 'cp $SCRIPT_DIR/.env.example $SCRIPT_DIR/.env' and fill in your Artifactory settings."
    fi
}

function install() {
    setup_venv_and_deps
    create_directory
    create_symlink
    export_shortcut
    verify_install
    check_env_file
    echo "Done! Run 'source ~/.bashrc' (or open a new terminal), then run 'adrive --help' from anywhere."
}

install
