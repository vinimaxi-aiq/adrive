# Automation Scripts

Headless Linux automation scripts built on `adrive`, the ADB Farm HTTP API, and the Qira-Benchmarks Adapter Web API.

---

## End-to-End Pipeline

```mermaid
flowchart TD
    CronConf["scripts/cron_jobs.conf (HELIOS=true, ANDROID=false)"] --> MasterCron["scripts/install_all_crons.sh"]
    MasterCron -->|"Diff check (no-op if unchanged)"| Crontab["User Crontab"]

    HeliosSync["sync_helios_apk.py (defaults: --variant all, --provision, --benchmark)"] --> NewCheck{"New debug or release APK?"}
    NewCheck -->|"No new or pending work"| ExitOk["Exit 0"]
    NewCheck -->|"Yes"| DbgProv["1. Provision debug: verify APK and Qira account"]
    DbgProv -->|"Install failed"| ReleaseErr["Release farm lease & abort"]
    DbgProv -->|"Install OK"| DbgBench["2. run_qira_benchmark.py (debug, --keep-lease)"]
    DbgBench --> RelProv["3. Checkpoint debug; verify release APK and Qira account"]
    RelProv -->|"Install failed"| ReleaseErr
    RelProv -->|"Install OK"| RelBench["4. run_qira_benchmark.py (release): runs profile & releases lease"]
```

---

## Scripts Reference

| Script | Role | Default Schedule |
| --- | --- | --- |
| `sync_helios_apk.py` | Polls `adrive find-latest-apk` (`--variant all` -> `debug` & `release`), verifies size, installs on ADB Farm (`--provision` default), and runs Qira-Benchmarks (`--benchmark` default). | Every 2 hours (`0 */2 * * *`) |
| `sync_android_builds.py` | Polls `adrive find-latest` for `makalu` (`parker`/`makalu_US`), `leap` (`Orion`/`leap_US`), and `wukong` (`Zeus`/`wukong_US`), downloads ~20 GB fastboot builds, verifies size, and deletes the old build. | Disabled by default (`0 */12 * * *` when enabled) |
| `provision_device.py` | Allocates or reuses a Farm phone in priority order (`wukong` -> `makalu` -> `vantage` -> `marvel`), installs the APK, and records the installed package and versions. Standalone success keeps the lease; a dry run returns a lease it allocated. | Triggered by `sync_helios_apk.py` or manual |
| `run_qira_benchmark.py` | Connects Qira-Benchmarks Adapter Web (`/api/adapter/*`) to the leased farm device, handles `pair/start` + `pair/poll` + `pair/prepare`, runs the profile (`visibility: "everyone"`), polls until completion, and releases the farm lease. | Triggered by `sync_helios_apk.py` or manual |
| `install_all_crons.sh` | Reads `cron_jobs.conf` and idempotently applies only changed cron jobs (no-op if unchanged). | Master cron setup |
| `install_helios_cron.sh` | Registers or uninstalls an individually managed Helios schedule. | Manual override; normally use the master installer |
| `install_android_cron.sh` | Registers or uninstalls the Android build schedule. | Manual override; the master config defaults to disabled |
| `cron_jobs.conf` | Declarative `true`/`false` toggles and extra args for all cron jobs. | Config for `install_all_crons.sh` |

---

## Qira-OS Pairing & Readiness Flow

```mermaid
sequenceDiagram
    participant Runner as run_qira_benchmark.py
    participant Adapter as Adapter Web (/api/adapter)
    participant Phone as Qira-OS on Device
    Runner->>Adapter: POST /api/adapter/connect (mode=farm, device_id)
    Runner->>Adapter: GET /api/adapter/runtime
    alt paired == false
        Runner->>Adapter: POST /api/adapter/pair/start
        Adapter-->>Runner: request_id + pin
        loop Poll until approved
            Runner->>Adapter: POST /api/adapter/pair/poll (request_id)
            Phone-->>Adapter: Approve PIN on device
        end
    end
    Runner->>Adapter: POST /api/adapter/pair/prepare
    loop Poll until readiness == ready
        Runner->>Adapter: GET /api/adapter/runtime
        Phone-->>Adapter: Grant capability consent on device
    end
    Runner->>Adapter: POST /api/adapter/run (visibility=everyone)
```

Pairing and capability consent are separate. The default unattended mode (legacy flag: `--auto-approve-consent`) continues only when the Adapter confirms pairing and capability grants. Otherwise it reports `pairing_requires_supported_approval` or `capabilities_require_supported_approval` and stops without switching phones. It does not open a shell or click prompts. The explicit `--no-auto-approve-consent` mode still supports supervised diagnosis; it is not an unattended acceptance test.

Fresh-phone automation needs a supported test-only approval interface from Qira/Adapter, bound to the exact Farm lease, dedicated account, requester and current request ID. It must expose the full capability IDs and reject unknown capabilities, stale requests or changed lease ownership server-side. The client should verify the full pairing challenge in memory and require Adapter-confirmed grants; neither the challenge nor tokens should be persisted. The existing Adapter runtime reports readiness but does not expose that approval contract. No sibling repository changes are included.

## Qira account setup

Managed benchmarks check the Qira session after each APK install. The bridge calls only `qira_ensure_ready()` from the pinned `qira-os-test` checkout; it does not run the sanity suite or reset app data. It considers the account verified only when Qira’s own Settings screen shows the configured test email. An already-ready phone skips sign-in. A recognized Lenovo/Moto login form can use the dedicated test credentials; an unexpected form, verification challenge, or account mismatch stops the stage instead of creating a benchmark.

1. Prepare an authorized test phone before running Helios: install the Portal version expected by the pinned checkout, enable its accessibility service, and select its keyboard as the default on the phone. Helios checks those settings and queries the Portal provider over ADB; it does not install or replace Portal, change settings, or disable package verification as part of this check. `portal_not_ready` means the configuration check failed; `portal_unresponsive` means the configured Portal did not answer the provider probe.
2. Set `QIRA_TEST_REPO` to a clean local `qira-os-test` checkout, `QIRA_TEST_REVISION` to its full commit SHA (see `.env.example` for the reviewed revision), and `QIRA_TEST_PYTHON` to the absolute path of that checkout’s Python 3.11–3.13 interpreter with its dependencies installed. Keep this separate from the interpreter that runs `adrive`.
3. Configure `QIRA_TEST_ACCOUNT_DOB` (`YYYY-MM-DD`) for the dedicated test account. Inject `QIRA_SECRET_LENOVO_ID_EMAIL` and `QIRA_SECRET_LENOVO_ID_PASSWORD` into the scheduled process through your existing secret environment. The local bridge receives the credentials over stdin. Do not put them in the crontab, command arguments, or MCP traces.

The worker reports fixed outcomes only. `driver_bind_failed`, `harness_readiness_failed`, `identity_check_failed`, and `worker_protocol_failed` identify where to investigate without logging account details, UI text, or raw harness errors. A readiness failure by itself does not imply rejected credentials.

For a supervised login-only check without starting a benchmark, run `python scripts/provision_device.py --qira-setup --helios-variant debug --device zeus` after syncing a debug APK. This keeps the standalone lease on success and closes its ADB gateway. Release the lease in the Farm viewer when finished.

---

## Directory Layout

```text
~/artifacts/
  .android_sync_priority.lock          # Held by sync_android_builds.py while running
  helios/
    sync.log                           # Overall dual-variant sync + orchestration log
    cron.log                           # Cron stdout/stderr (including startup errors)
    .sync.lock                         # Shared by all Helios variant selections
    last_run.json                      # Status of the latest run
    pipeline_<variant>.json            # Artifact/profile identity and current job pointer
    runs/<job-id>/                     # Lease, per-variant setup/installation/benchmark checkpoints
    <variant>/                         # debug | release | priv
      <apk_filename>.apk
      latest_build.json                # Metadata of last verified APK
      sync.log                         # Per-variant append-only log
  android/
    sync.log                           # Overall multi-device fastboot sync log
    <device>/                          # makalu | leap | wukong
      <variant>/                       # userdebug | user | secure
        <fastboot_archive>.tar.gz      # Previous recorded build removed after verification
        latest_build.json
        sync.log
  provision/
    provision.log                      # Append-only ADB Farm provisioning log
    last_provision.json                # Last device_id + dumpsys package versions
  benchmarks/
    benchmark.log                      # Append-only Qira-Benchmarks log
```

---

## Environment Variables (`.env`)

Use Python 3.10+ with `requests` and `python-dotenv` installed in the interpreter used for cron (for example, activate the repository `.venv` before installing cron). `adrive` needs Artifactory configuration. Device work needs `adb`; managed benchmarks also require `aapt2` or `aapt` to identify the APK before installation. Make these tools available in `~/.local/bin`, `/usr/local/bin` or another directory on the scheduled `PATH`. Put service credentials in `.env`, not in cron arguments. The Python clients load repo `.env` defaults without overriding exported variables. The Qira-Benchmarks user account needs its Farm API key configured server-side and must be able to access the lease created by the CLI Farm account.

| Variable | Required By | Description |
| --- | --- | --- |
| `ARTIFACTORY_USER` | `adrive` | Artifactory username |
| `ARTIFACTORY_API_KEY` | `adrive` | Artifactory API key |
| `ARTIFACTORY_URL` | `adrive` | Base Artifactory URL |
| `ARTIFACTORY_REPO` | `adrive` / `sync_android_builds.py` | Default device repository |
| `ARTIFACTORY_ANDROID_VERSION` | `adrive` | Android version folder (default `17`) |
| `ARTIFACTORY_APPS_REPO` | `sync_helios_apk.py` | Apps repository for `find-latest-apk` |
| `ARTIFACTORY_APPS_PATH` | `sync_helios_apk.py` | Subpath inside apps repo |
| `FARM_URL` | `provision_device.py`, `run_qira_benchmark.py` | ADB Farm base URL (e.g. `https://100.66.8.202:8787`) |
| `FARM_API_KEY` | `provision_device.py`, `run_qira_benchmark.py` | ADB Farm user API key |
| `FARM_TLS_INSECURE` | `provision_device.py`, `run_qira_benchmark.py` | Set `true` for self-signed lab TLS certs |
| `HELIOS_PACKAGE` | `provision_device.py` | Optional Android package name for `dumpsys` (auto-detected if unset) |
| `HELIOS_DEBUG_PACKAGE` | `provision_device.py` | Optional `debug`-specific package name override |
| `HELIOS_RELEASE_PACKAGE` | `provision_device.py` | Optional `release`-specific package name override |
| `QIRA_PACKAGE` | `provision_device.py` | Optional Qira app package name for `dumpsys` (auto-detected if unset) |
| `QIRA_BENCHMARKS_URL` | `run_qira_benchmark.py` | Qira-Benchmarks server base URL |
| `QIRA_BENCHMARKS_USER_API_KEY` | `run_qira_benchmark.py` | `X-User-Api-Key` token |
| `QIRA_BENCHMARKS_API_KEY` | `run_qira_benchmark.py` | Optional app-wide `X-API-Key` |
| `QIRA_BENCHMARKS_PROFILE_ID` | `run_qira_benchmark.py` | Benchmark profile ID to run |
| `QIRA_BENCHMARKS_TLS_INSECURE` | `run_qira_benchmark.py` | Set `true` for self-signed lab TLS certs |

---

## Managing Cron Jobs (`install_all_crons.sh`)

1. Make scripts executable on Linux:
   ```bash
   chmod +x scripts/*.py scripts/*.sh
   ```
2. Edit `scripts/cron_jobs.conf` (`HELIOS_CRON_ENABLED=true`, `ANDROID_CRON_ENABLED=false`) and run:
   ```bash
   ./scripts/install_all_crons.sh
   ```
   - Re-running against an unchanged crontab performs no write. Unrelated jobs are preserved; an unexpected read failure aborts before any write.
   - The first master run migrates the old `# helios-apk-sync:<variant>` entries to a single stable managed Helios entry. New jobs added through the individual Helios installer have separate markers and are not changed by the master. Avoid scheduling both for the same cache.
   - To enable or disable a managed job later, flip its `*_ENABLED` flag and re-run the master. For arguments with spaces, use shell-style quoting inside the value, e.g. `HELIOS_CRON_ARGS='--pattern "my app*.apk"'`. The file is parsed as data; do not use shell substitutions.

---

## Feature Flags & Manual Usage

- **Default dual-variant sync + install + `debug` -> `release` benchmarks:**
  ```bash
  ./scripts/sync_helios_apk.py --app-path "app_name/develop"
  ```
- **Download APKs only (skip device install & benchmarks):**
  ```bash
  ./scripts/sync_helios_apk.py --app-path "app_name/develop" --no-provision
  ```
- **Download & install on device only (skip benchmarks):**
  ```bash
  ./scripts/sync_helios_apk.py --app-path "app_name/develop" --no-benchmark
  ```
- **Force `debug` -> `release` benchmarks even if APKs are already downloaded:**
  ```bash
  ./scripts/sync_helios_apk.py --app-path "app_name/develop" --force-benchmark
  ```
- **Compare the Android OS build (opt-in):**
  ```bash
  ./scripts/sync_helios_apk.py --app-path "app_name/develop" --check-build
  ```
  If the phone is older, this fails before rebooting it: the documented Farm gateway does not provide device-specific fastboot transport. Leave this flag off for normal APK-only provisioning.
- **Priority rule:** Automatic/cron runs of `sync_helios_apk.py` defer if `sync_android_builds.py` holds `~/artifacts/.android_sync_priority.lock`; interactive bash runs bypass it automatically with no extra flag.

## Device Priority & Fallback Rules

1. **Priority order:** `provision_device.py` selects the first free online device in this exact order:
   - `wukong` (`zeus`): `master-0139`
   - `makalu` (`parker`): `master-0129`, `master-0126`, `master-0111`
   - `vantage`: `phone-a-11`, `phone-c-04`
   - `marvel`: `phone-c-06`
2. **Completion requirement:** A benchmark only counts as succeeded when Qira-Benchmarks reports `state == "completed"`.
3. **Automatic device fallback:** Only an explicit `device` failure from the matching lease (such as a verified slot/product conflict or an Adapter reporting that exact device offline) advances to the next slot after release is confirmed. Configuration, shared-service, ambiguous, and consent errors do not advance. The job directory keeps the failed attempt's records. An unresolved allocation or Adapter run keeps its checkpoint and lease. A benchmark completed during cancellation is preserved; `benchmark_cleanup_pending` retries disconnect on the next invocation without resubmitting.

---

## Recovery and live verification

- Start with `~/artifacts/helios/last_run.json`, then read `sync.log`, `cron.log`, and `~/artifacts/benchmarks/benchmark.log`. In the active job’s `runs/` directory, each variant’s `.setup.json` records its Qira readiness outcome. `login_challenge`, `account_mismatch`, `portal_not_ready`, `relay_start_failed`, the pairing and capability wait/timeout states, `install_failed`, and `benchmark_failed` are distinct from success. Login challenges need operator attention on a dedicated test device; this workflow does not handle MFA or CAPTCHA.
- Download state is not benchmark state. If debug completed and release failed, rerun the same command with the same variant scope and profile (or wait for cron). It retries release without running debug again. A new lease may select a different phone; each stage’s provisioning receipt records its device and Android build. Other variant scopes are blocked while a job is pending to protect the cached inputs.
- If a run response was lost, the runner looks up the current Adapter run and only adopts it if its ID and config correlate with the saved submission. For a known active run it attempts cancellation on failure and waits for a terminal state. If it cannot prove the outcome, it keeps the checkpoint and does not submit another run or release the phone blindly.
- For an ambiguous allocation (`lease.json` marked `allocating`), verify ownership/expiry in Farm before clearing that lease checkpoint. For `connecting_unknown`, confirm or close the connection in Adapter Web before retrying. For an ambiguous submission, inspect Adapter Web with the same account. If it is active, wait or cancel it and confirm a terminal state. If the run can be identified, record its ID in the existing checkpoint and rerun. Only reset a submission checkpoint after confirming no run was created or that repeating it is intentional. Keep a copy of the old checkpoints for diagnosis.
### Unattended acceptance on prepared phones

Run `python3 -m unittest discover -s tests -v` on Linux first. These tests are regression coverage, not live verification.

1. Use the same Linux account, working directory, Python, tool paths, and environment as the intended cron job. Prepare the Portal, the dedicated test account, and the Adapter pairing and capability grants before starting. Use the default consent mode so the run fails if a prompt is still required.
2. With no unresolved benchmark job in the cache, run `python3 scripts/sync_helios_apk.py --variant all --device phone-f-02 --force-benchmark`. Look for a debug signature rejection followed by a release install on the same slot. Expect `completed_release_only` when debug was skipped. Rerun the same command without `--force-benchmark`: for unchanged APKs it should report `no_change` and submit nothing.
3. Use a separate run with `--variant debug --device <debug-compatible-slot> --force-benchmark` on a prepared debug-compatible phone. Expect `completed`, and confirm an unchanged unforced rerun reports `no_change`.
4. For each completed variant, match the verified APK metadata and slot to the provisioning receipt. Verify the run ID and result batch ID in the Adapter, confirm the adapter disconnected and the Farm lease is no longer held. A skipped debug checkpoint, a successful process exit by itself, or a consent-blocked run is not proof of a completed benchmark.

Device priority comes from `scripts/devices.json` (or `--devices-file` / `DEVICES_CONFIG_FILE`). Entries and their `farm_ids` are tried in order. Include the confirmed `ro.product.device` value in `aliases` for each family; unknown products and ambiguous Farm slot IDs are rejected.

Verification status for this change: the Linux regression suite passed under WSL. Live acceptance on the scheduled Linux host is pending; noninteractive SSH authentication was unavailable from the development workspace. No remote benchmark or cleanup evidence was collected.
