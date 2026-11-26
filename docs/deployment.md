# Local deployment and recovery

## macOS LaunchAgent

From the repository root, build the dashboard and install the media extra. Use the Python environment that already runs AutoTube. If FFmpeg is installed outside the LaunchAgent's PATH, set its absolute path and the FFprobe path in the local `.env`. Configure Kokoro and free-tier providers as described in the [README](../README.md).

```sh
npm --prefix frontend ci
npm --prefix frontend run build
cd backend
uv sync --locked --extra media
```

Install the LaunchAgent only after the operator authorizes installation. Stop any manually started server before loading it. From `backend/`, generate and install the plist with the absolute path of this virtual environment's Python.

```sh
agent="$HOME/Library/LaunchAgents/com.autotube.local.plist"
mkdir -p "$(dirname "$agent")"
.venv/bin/python -m autotube.local_service --print-launch-agent > "$agent"
plutil -lint "$agent"
launchctl bootstrap "gui/$(id -u)" "$agent"
launchctl print "gui/$(id -u)/com.autotube.local"
```

The LaunchAgent starts the single-worker loopback service at login. It restarts after an unsuccessful exit with a 30-second throttle. The launcher applies pending Alembic migrations. Back up existing workspaces before loading a new application version. Open [the local dashboard](http://127.0.0.1:8000/dashboard/). On a fresh database, the schedule starts disabled with Asia/Kolkata and 09:00. Keep the schedule disabled until the operator authorizes daily generation. Keep both upload switches disabled. The scheduler stages drafts for review. Apple runs user agents for the logged-in user. [Apple launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)

```sh
launchctl bootout "gui/$(id -u)/com.autotube.local"
```

Sleep suspends Python and its media subprocesses. On wake, a still-running process continues from where it was suspended. If the service was stopped, a subsequent login restarts it and the worker consults SQLite. The scheduler considers only the most recent due wall-clock slot and reserves the current local day's capacity. During shutdown it stops claiming slots and lets the current attempt drain. The LaunchAgent allows up to 120 seconds for exit. If the process is killed, the persisted attempt and LangGraph checkpoints support recovery. A running FFmpeg process holds the same media lock until it exits. The service does not wake the Mac. No power settings are needed.

Logs go to `output/logs/autotube.log` by default. `AUTOTUBE_LOG_DIR`, `AUTOTUBE_LOG_MAX_BYTES`, and `AUTOTUBE_LOG_BACKUPS` control their location, rotation size (default 5 MiB), and retained rotated files (default four). The launcher omits HTTP access logs. An idle scheduler checks local SQLite every 30 seconds by default. `AUTOTUBE_AUTOMATION_POLL_SECONDS` changes that interval. The disk threshold defaults to 1 GiB and is configured with `AUTOTUBE_MINIMUM_FREE_DISK_MIB`.

Each generation attempt prunes known scratch filenames older than seven days inside UUID-named render folders. `AUTOTUBE_TEMPORARY_ARTIFACT_RETENTION_DAYS` sets that age. Use `python -m autotube prune-temporary` for the same cleanup on demand. Finished exports, input assets, narration, captions, asset caches, and all checkpoint databases are retained. Free space depends on workspace growth and backup copies.

## Backup and restore

Stop the LaunchAgent or manually started server and wait for all workspace CLI jobs to finish. Run commands from `backend/` so relative overrides in `.env` resolve consistently. Protect backups as private workspace data. Keep a separate secure copy of the server configuration, encryption key, and Kokoro model files.

```sh
.venv/bin/python -m autotube backup /absolute/path/autotube-backup
ditto ../output/videos /absolute/path/autotube-backup/assets
```

Use the configured video output directory if it differs from the default. Copy it while the same workspace is offline for a consistent snapshot. The backup command creates a new directory and uses SQLite's backup API to capture committed WAL data. It copies the application DB, research, video, and review checkpoints, and the Cloudflare usage ledger when those files exist. It runs SQLite integrity checks on each copy. It does not copy the video directory or credentials.

For recovery, keep the server stopped and preserve the current application DB, checkpoint DBs, usage ledger, and their `-wal`, `-shm`, or `-journal` sidecars in a separate directory. The restore command requires empty destination paths and verifies each staged database before installing it.

```sh
.venv/bin/python -m autotube restore /absolute/path/autotube-backup
ditto /absolute/path/autotube-backup/assets ../output/videos
.venv/bin/alembic upgrade head
.venv/bin/alembic check
```

Restore videos to the same absolute path recorded in the checkpoints. Preserve the original YouTube encryption key. Keep both YouTube switches disabled during recovery. If the restored upload log is older than remote channel activity, verify saved receipts and reconcile uncertain uploads before any future upload authorization. If the budget tables or Cloudflare ledger were rolled back, defer live generation until the next UTC budget day to avoid reusing a spent allowance. Check the schedule state before restarting, since the database snapshot restores its enablement state and pending work.

## Resource envelope

| Resource | Planning baseline |
| --- | --- |
| CPU and GPU | Start with four CPU cores for a single FFmpeg and Kokoro worker. CPU render uses H.264 and a six-thread encoder setting. No local GPU or MFLUX service is needed. |
| RAM | Budget 8 GiB for the host and start with 4 GiB available to the service. Measure actual peaks on the target platform before setting a hard memory limit. The dashboard reports process peak RSS, CPU seconds, active duration, and per-run output bytes. |
| Storage | Start with 20 GiB persistent workspace space plus separate backup space. The checked-in setup uses model and voice files of about 337 MiB. Existing local finished 1080 × 1920 exports span roughly 10–40 MB before narration, images, caches, checkpoint growth, and backups. |
| Runtime | Reserve an uninterrupted 45–60 minute worker window for capacity planning. The graph checks research and media deadlines between stages (10 and 20 minutes per attempt), and FFmpeg rendering has a six-minute subprocess timeout. Retries can span calendar days and provider cooldowns. The window is a planning estimate. |
| Persistence | Keep the application DB, all checkpoint DBs, Cloudflare ledger, lockfiles, and assets on a single host's durable filesystem. A single application worker owns cookie sessions. Use one writer host and mount Kokoro models read-only. |

## Free hosting evaluation

| Option | Fit for this pipeline |
| --- | --- |
| Existing macOS host | Primary zero-cost path. The app uses the existing disk and CPU, with one worker and no GPU service. Login, sleep, connectivity, and local free space determine its schedule availability. |
| Oracle Cloud Always Free Ampere A1 | A candidate for an ARM64 pilot. Oracle documents an equivalent of 2 OCPUs and 12 GB RAM and a 200 GB Always Free block storage allowance. Capacity is region-dependent and idle instances can be reclaimed. The full package set, FFmpeg throughput, media QA, and sleep-free daily timing require an actual Linux ARM64 pilot before relying on it. [Oracle Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) |
| Render Free | Unsuitable for the full pipeline. It spins down after 15 minutes of inbound inactivity, has an ephemeral filesystem, and does not offer persistent disks on free web services. Free PostgreSQL expires after 30 days and would not persist the checkpoint or video files. [Render free limits](https://render.com/docs/free) |
| GitHub-hosted Actions | Suitable for regression jobs. Six-hour job limits leave time for tests, but schedules can be delayed or dropped. GitHub Free lists 500 MB of included artifact storage, and a hosted job cannot keep this dashboard and host-local SQLite/media workspace running. [GitHub Actions limits](https://docs.github.com/en/actions/reference/limits) · [Scheduling events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) |

The [Dockerfile](../Dockerfile) packages one backend and builds the frontend. The image expects durable `/data` storage, read-only Kokoro files at `/models`, installed FFmpeg, and runtime secrets supplied separately. The container runs as UID 10001. A named volume or a bind mount writable by that UID is required. Use an external env file with both YouTube switches set to false. The example binds the service to host loopback and allows 120 seconds for shutdown.

```sh
docker build -t autotube:local .
docker volume create autotube-data
docker run --init --rm --stop-timeout 120 \
  -p 127.0.0.1:8000:8000 \
  --mount source=autotube-data,target=/data \
  --mount type=bind,source=/absolute/path/to/kokoro,target=/models,readonly \
  --env-file /absolute/path/to/autotube-container.env \
  autotube:local
```

Verify one mock or offline Short end to end on the intended architecture before enabling a container schedule. Container and cloud execution have not been verified in this workspace. For remote use, require a trusted HTTPS reverse proxy or operator tunnel and keep the service on one host.

## Validation boundary

Phase 8 verified clean lockfile installs for Python and npm, a fresh SQLite migration, the generated plist syntax, and the managed service on loopback with an isolated database. The smoke test served the production dashboard assets and exercised sign-in, sign-out, protected API views, the disabled controls, and graceful shutdown. Headless Chrome exercised the production dashboard’s sign-in, desktop navigation, mobile menu and sign-out. The macOS logout/login cycle remains unverified. Docker and cloud deployment remain untested. See the [completion report](../PROJECT_STATUS.md#phase-8--evaluation-and-final-validation) for evidence and scope.
