# adrive - Artifactory Build CLI

A modular Python command-line tool for discovering, downloading, verifying, and uploading Android build artifacts on JFrog Artifactory.

## Project Structure

```text
adrive/
  __init__.py     Package exports and version
  cli.py          Argument parser and command dispatch
  config.py       Environment/CLI configuration and auth helpers
  discovery.py    Artifact listing, SHA-1 search, and latest fastboot discovery
  extract.py      Archive extraction helpers
  transfer.py     Parallel/single-stream upload and download with progress bar
  verify.py       SHA-256 / SHA-1 / MD5 checksum verification
adrive.py         Executable CLI entrypoint
install.sh        Linux/macOS symlink and dependency installer
requirements.txt  Python package dependencies
.env.example      Environment variable template
.vscode/          VS Code debugpy launch configurations and editor settings
```

## Prerequisites

* Python 3.10+
* Dependencies listed in `requirements.txt` (`requests`)

Install dependencies:

```bash
pip install -r requirements.txt
```

## Installation (Linux / macOS)

To install `adrive` globally and install dependencies:

```bash
./install.sh
```

This script:
1. Installs Python dependencies from `requirements.txt` (if `pip` is available).
2. Creates `~/.local/bin/` (or `/localrepo/$USER/.local/bin/` over SSH).
3. Marks `adrive.py` executable and symlinks it to `adrive` in that directory.
4. Appends the directory to `PATH` in `~/.bashrc`.

## Configuration

No Artifactory URLs, repositories, or credentials are hardcoded. Set the required environment variables in your shell or copy `.env.example` to `.env`:

* `ARTIFACTORY_USER` (required): Your Artifactory username.
* `ARTIFACTORY_API_KEY` (required): Your Artifactory API key.
* `ARTIFACTORY_URL` (required unless `--url` is passed): Base Artifactory URL (e.g. `https://artifactory.example.com/artifactory`).
* `ARTIFACTORY_REPO` (required unless `--repo` is passed): Target device repository (e.g. `device_US`).
* `ARTIFACTORY_ANDROID_VERSION` (optional): Default Android version folder inside the repository (defaults to `17`; override with `--android-version 16`).

```bash
export ARTIFACTORY_USER="your_username"
export ARTIFACTORY_API_KEY="your_api_key"
export ARTIFACTORY_URL="https://artifactory.example.com/artifactory"
export ARTIFACTORY_REPO="device_US"
export ARTIFACTORY_ANDROID_VERSION="17"
```

## Usage

```bash
python adrive.py [--url URL] [--repo REPO] [--android-version VERSION] <command> [options]
```

### Commands

#### 1. Find Latest Fastboot (`find-latest`)

Walks build folders matching `A{android_version}*` (e.g. `A17*` for Android 17, `A16*` for Android 16) from newest to oldest under `{repo}/{android_version}` until it finds a matching fastboot archive (`fastboot*.tar.gz` by default). Prioritizes `userdebug` over `user`, and `cid50` over `cid0`.

Step-by-step discovery findings (folders scanned, skipped folders, chosen build version, submission `lastModified` timestamp, variant, CID, and size) are printed to `stderr`, while the structured result is printed as JSON to `stdout` so it can be piped directly into `download`.

```bash
python adrive.py find-latest --repo device_US
python adrive.py find-latest --repo device_US --variant secure
python adrive.py find-latest --repo device_US --android-version 16 --text
```

**Options:**
* `--pattern`: Filename glob pattern (default: `fastboot*.tar.gz`).
* `--variant`: Build variant to match (e.g. `userdebug`, `user`, `secure`). When omitted, defaults to `userdebug` with fallback to `user`. When specified, only builds matching that variant are accepted, walking older build folders if the newest folder lacks it.
* `--path`: Optional subpath under the Android version folder.
* `--json`: Output JSON (default).
* `--text`: Output human-readable text instead of JSON.

#### 2. Download (`download`)

Downloads an artifact with a live progress bar (using 4 parallel range-request threads for files `>= 10 MB`, or single-stream with resume support for smaller files) and prints target metadata, submission timestamp, and verification status.

**Options:**
* `--path`: Subpath under the Android version folder.
* `--name`: Exact filename.
* `--id`: SHA-1 hash (searches the entire repository).
* `--last`: Download the most recently modified file in the resolved path.
* `--download-url`: Full `download_url` (e.g. from `find-latest` JSON).
* `--item-path`: Full `path` inside the repository (e.g. from `find-latest` JSON).
* `--from-json`: Path to a `find-latest` JSON file, or `-` to read from `stdin`.
* `--out`: Output file path or directory.
* `--out-dir`: Designated output directory (created automatically; preserves the remote filename).
* `--verify`: Verify downloaded file SHA-256 / SHA-1 against Artifactory.
* `--if-newer`: Skip download if the local file's SHA-1 already matches the remote artifact.
* `--extract`: Extract downloaded archive files.

**Examples:**

Pipe `find-latest` directly into `download` and verify:
```bash
python adrive.py find-latest --repo device_US | python adrive.py download --from-json - --out-dir ./builds --verify --if-newer
```

Download from a `download_url` into a designated folder:
```bash
python adrive.py download --download-url "https://artifactory.example.com/artifactory/device_US/17/..." --out-dir ./builds --verify --if-newer
```

#### 3. Verify (`verify`)

Verifies an existing local file against Artifactory's stored SHA-256 / SHA-1 / MD5 checksum.

```bash
python adrive.py verify ./builds/fastboot_example.tar.gz --repo device_US --path "A170XX.1/device_g/userdebug/intcfg_test-keys"
```

#### 4. List (`list`)

Lists files under `{repo}/{android_version}/{path}` with size, SHA-1, and `lastModified`.

```bash
python adrive.py list --repo device_US
python adrive.py list --repo device_US --android-version 16
```

#### 5. Upload (`upload`)

Uploads a local file with an appended short SHA-1 suffix.

```bash
python adrive.py upload --repo device_US --dest-path "team/builds" my_app.apk
```

## Debugging in VS Code

1. Copy `.env.example` to `.env` and fill in `ARTIFACTORY_USER`, `ARTIFACTORY_API_KEY`, `ARTIFACTORY_URL`, and `ARTIFACTORY_REPO` (`.env` is gitignored).
2. Open any file in `adrive/` (e.g. `adrive/discovery.py` or `adrive/transfer.py`) and set breakpoints.
3. Open **Run and Debug** (`Ctrl+Shift+D`), select a configuration from `.vscode/launch.json`, and press `F5`.
