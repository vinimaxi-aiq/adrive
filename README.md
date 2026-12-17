# adrive - Artifactory Build CLI

A modular Python command-line tool for discovering, downloading, verifying, and uploading Android build artifacts and APKs on JFrog Artifactory.

## Project Structure

```text
adrive/
  __init__.py     Package exports and version
  cli.py          Argument parser, .env loader, and command dispatch
  config.py       Environment/CLI configuration and auth helpers
  discovery.py    Artifact listing, SHA-1 search, fastboot & APK discovery
  extract.py      Archive extraction helpers
  transfer.py     Parallel/single-stream upload and download with progress bar
  verify.py       SHA-256 / SHA-1 / MD5 checksum verification
adrive.py         Executable CLI entrypoint
pyproject.toml    Package metadata and global `adrive` console script
install.sh        Linux/macOS dependency + symlink installer
requirements.txt  Python package dependencies (`requests`, `python-dotenv`)
.env.example      Environment variable template
.vscode/          VS Code debugpy launch configurations and editor settings
```

## Prerequisites

* Python 3.10+
* `pip`

## Global Installation (`adrive` anywhere on your PC)

### Linux / macOS

Run the installer script from the repository root:

```bash
./install.sh
```

This script:
1. Creates an isolated virtual environment in `.venv/` (avoiding PEP 668 `externally-managed-environment` errors on Debian/Ubuntu) and installs `adrive` with its dependencies (`requests`, `python-dotenv`).
2. Creates `~/.local/bin` (or `/localrepo/$USER/.local/bin` over SSH if `/localrepo/$USER` already exists and is writable).
3. Symlinks `.venv/bin/adrive` to `~/.local/bin/adrive`.
4. Adds `~/.local/bin` to `PATH` in `~/.bashrc` (and `~/.zshrc` if present).
5. Verifies `~/.local/bin/adrive --help` succeeds.

*(If `python3 -m venv` is not installed on Debian/Ubuntu, run `sudo apt install python3-venv` first, or use `pipx install -e .`.)*

Reload your shell (or open a new terminal) and verify from any directory:

```bash
source ~/.bashrc
cd ~ && adrive --help
```

### Windows (PowerShell / CMD)

Install the package in editable mode so `adrive` is registered as a global command:

```powershell
pip install --user -e .
```

If `adrive` is not recognized in a new terminal, add your user Python `Scripts` directory (for example, `%APPDATA%\Python\Python3xx\Scripts`) to your Windows `PATH`, then verify from another folder:

```powershell
cd $HOME
adrive --help
```

## Configuration

No Artifactory URLs, repositories, or credentials are hardcoded. `adrive` automatically loads `.env` from the repository root (and then from your current working directory, without overriding variables already exported in your shell).

Copy `.env.example` to `.env` and fill in your values, or export them in your shell:

* `ARTIFACTORY_USER` (required): Your Artifactory username.
* `ARTIFACTORY_API_KEY` (required): Your Artifactory API key.
* `ARTIFACTORY_URL` (required unless `--url` is passed): Base Artifactory URL (e.g. `https://artifactory.example.com/artifactory`).
* `ARTIFACTORY_REPO` (required unless `--repo` is passed): Target device repository (e.g. `device_US`).
* `ARTIFACTORY_ANDROID_VERSION` (optional): Default Android version folder inside the device repository (defaults to `17`; override with `--android-version 16`).
* `ARTIFACTORY_APPS_REPO` (required for `find-latest-apk` unless `--repo` is passed; falls back to `ARTIFACTORY_REPO`): Apps repository name (e.g. `apps_repo`).
* `ARTIFACTORY_APPS_PATH` (required for `find-latest-apk` unless `--app-path` is passed): Base subpath inside the apps repository (e.g. `app_name/develop`).

```bash
export ARTIFACTORY_USER="your_username"
export ARTIFACTORY_API_KEY="your_api_key"
export ARTIFACTORY_URL="https://artifactory.example.com/artifactory"
export ARTIFACTORY_REPO="device_US"
export ARTIFACTORY_ANDROID_VERSION="17"
export ARTIFACTORY_APPS_REPO="apps_repo"
export ARTIFACTORY_APPS_PATH="app_name/develop"
```

## Usage

Once installed, invoke `adrive` from anywhere (or run `python adrive.py ...` from the repo root):

```bash
adrive [--url URL] [--repo REPO] [--android-version VERSION] <command> [options]
```

### Global Options

These flags can be placed either before or after `<command>`:

* `--url URL`: Artifactory base URL (overrides `ARTIFACTORY_URL`).
* `--repo REPO`: Target Artifactory repository (overrides `ARTIFACTORY_REPO` / `ARTIFACTORY_APPS_REPO`).
* `--android-version VERSION`: Android version folder inside device repository (overrides `ARTIFACTORY_ANDROID_VERSION`; default: `17`).

---

### Commands

#### 1. Find Latest Fastboot (`find-latest`)

Walks build folders matching `A{android_version}*` (e.g. `A17*` for Android 17, `A16*` for Android 16) from newest to oldest under `{repo}/{android_version}` until it finds a matching fastboot archive (`fastboot*.tar.gz` by default). Prioritizes `cid50` over `cid0`.

Step-by-step discovery findings (folders scanned, skipped folders, chosen build version, submission `lastModified` timestamp, variant, CID, and size) are printed to `stderr`, while the structured result is printed as JSON to `stdout` so it can be piped directly into `adrive download`.

```bash
adrive find-latest --repo device_US
adrive find-latest --repo device_US --variant secure
adrive find-latest --repo device_US --android-version 16 --text
```

**Options:**
* `--pattern PATTERN`: Filename glob pattern (default: `fastboot*.tar.gz`).
* `--variant VARIANT`: Build variant to match (e.g. `userdebug`, `user`, `secure`). When omitted, defaults to `userdebug` with fallback to `user`. When specified, only builds matching that variant are accepted, walking older build folders if the newest folder lacks it.
* `--path PATH`: Optional subpath under the Android version folder.
* `--json`: Output JSON (default).
* `--text`: Output human-readable text instead of JSON.

#### 2. Find Latest APK (`find-latest-apk`)

Looks inside `{repo}/{app_path}` for the **single most recent** software release folder (e.g. `beta_YYYY_MM_DD_VERSION`), then checks `android/{variant}/` (`debug`, `priv`, or `release`; default: `debug`) for an APK. Unlike `find-latest`, it does **not** fall back to older software folders or other variants—if the APK or variant is missing in the newest folder, it logs what happened to `stderr` and exits with code `5`.

```bash
adrive find-latest-apk --repo apps_repo --app-path app_name/develop
adrive find-latest-apk --repo apps_repo --app-path app_name/develop --variant release
adrive find-latest-apk --repo apps_repo --app-path app_name/develop --version 421
adrive find-latest-apk --repo apps_repo --app-path app_name/develop | adrive download --from-json - --out-dir ./builds --verify --if-newer
```

**Options:**
* `--app-path APP_PATH`: Base subpath inside the apps repository (required via `--app-path` or `ARTIFACTORY_APPS_PATH`).
* `--variant {debug,priv,release}`: APK variant under `android/` (default: `debug`).
* `--pattern PATTERN`: APK filename glob pattern (default: `*.apk`).
* `--version VERSION`: Optional build/version token (e.g. `421` matching `qira-android-beta_2026_12_15-421.apk`); scans across software folders newest-first.
* `--json`: Output JSON (default).
* `--text`: Output human-readable text instead of JSON.

#### 3. Download (`download`)

Downloads an artifact with a live progress bar (using four validated range requests for files `>= 10 MB`, or a single stream for smaller files). It stages the transfer beside the output and replaces the destination only after transfer and requested checksum verification succeed. An interrupted download leaves the existing destination untouched; rerun the download to start a fresh transfer.

**Options:**
* `--path PATH`: Subpath under the Android version folder.
* `--name NAME`: Exact filename.
* `--id SHA1`: SHA-1 hash (resolves via REST Checksum Search across the entire repository).
* `--last`: Download the most recently modified file in the resolved path.
* `--version VERSION`: Download the newest artifact matching a build/version token (e.g. `421`). Works with `--app-path` / `--variant` (or `ARTIFACTORY_APPS_PATH`) for APKs, or with `--path` for general Artifactory folders.
* `--app-path APP_PATH`: Base subpath inside the apps repository when downloading an APK by `--version`.
* `--variant {debug,priv,release}`: APK variant under `android/` when downloading by `--version`.
* `--pattern PATTERN`: Optional filename glob filter when downloading by `--version`.
* `--download-url URL`: Full `download_url` (e.g. from `find-latest` or `find-latest-apk` JSON).
* `--item-path PATH`: Full `path` inside the repository (e.g. from `find-latest` JSON).
* `--from-json FILE_OR_DASH`: Path to a JSON file from `find-latest` / `find-latest-apk`, or `-` to read from `stdin`.
* `--out PATH`: Output file path or directory.
* `--out-dir DIR`: Designated output directory (created automatically; preserves the remote filename).
* `--verify`: Verify downloaded file SHA-256 / SHA-1 / MD5 against Artifactory.
* `--if-newer`: Skip download if the local file's SHA-1 already matches the remote artifact.
* `--extract`: Extract downloaded archive files (`.zip`, `.tar`, `.tar.gz`, `.gz`, `.bz2`, `.xz`).

**Examples:**

Pipe `find-latest` directly into `download` and verify:
```bash
adrive find-latest --repo device_US | adrive download --from-json - --out-dir ./builds --verify --if-newer
```

Pipe `find-latest-apk` directly into `download` and verify:
```bash
adrive find-latest-apk --repo apps_repo --app-path app_name/develop | adrive download --from-json - --out-dir ./builds --verify --if-newer
```

Download from a `download_url` into a designated folder:
```bash
adrive download --download-url "https://artifactory.example.com/artifactory/device_US/17/..." --out-dir ./builds --verify --if-newer
```

#### 4. Verify (`verify`)

Verifies an existing local file against Artifactory's stored SHA-256 / SHA-1 / MD5 checksum.

**Options:**
* `file`: Local file path to verify (required).
* `--path PATH`: Subpath under the Android version folder.
* `--name NAME`: Remote filename (defaults to the local filename).
* `--id SHA1`: SHA-1 hash to resolve the artifact anywhere in the repository.

```bash
adrive verify ./builds/fastboot_example.tar.gz --repo device_US --path "A170XX.1/device_g/userdebug/intcfg_test-keys"
```

#### 5. List (`list`)

Lists files under `{repo}/{android_version}/{path}` with size, SHA-1, and `lastModified`.

**Options:**
* `--path PATH`: Optional subpath under the Android version folder.

```bash
adrive list --repo device_US
adrive list --repo device_US --android-version 16
```

#### 6. Upload (`upload`)

Uploads a local file to `{repo}/{android_version}/{dest_path}` with an appended short SHA-1 suffix for uniqueness.

**Options:**
* `file`: Local file to upload (required).
* `--dest-path PATH`: Optional subpath under the Android version folder.
* `--filename NAME`: Override the filename stored in Artifactory.

```bash
adrive upload --repo device_US --dest-path "team/builds" my_app.apk
```

## Debugging in VS Code

1. Copy `.env.example` to `.env` and fill in your credentials, URL, and repositories (`.env` is gitignored).
2. Open any file in `adrive/` (e.g. `adrive/discovery.py` or `adrive/transfer.py`) and set breakpoints.
3. Open **Run and Debug** (`Ctrl+Shift+D`), select a configuration from `.vscode/launch.json`, and press `F5`.
