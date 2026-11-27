# Local deployment and recovery

## macOS LaunchAgent

From the repository root, build the dashboard and install the media extra. Use the Python environment that already runs AutoTube. If FFmpeg is installed outside the LaunchAgent's PATH, set its absolute path and the FFprobe path in the local `.env`. Configure Kokoro and free-tier providers as described in the [README](../README.md).

```sh
npm --prefix frontend ci
npm --prefix frontend run build
cd backend
../.tools/bin/uv sync --locked --extra media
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

The LaunchAgent starts the single-worker loopback service at login and restarts after an unsuccessful exit with a 30-second throttle. It applies pending Alembic migrations. Back up existing workspaces before loading a new version. Then open [the local dashboard](http://localhost:8000/dashboard/). The OAuth redirect must use the configured hostname and port. A fresh database starts in Manual mode with daily automation disabled and 17:00 Asia/Kolkata configured. Apple runs user agents for the logged-in user. [Apple launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)

Use these commands after installation. Bootout also unloads the service for the current login. Bootstrap loads it from the saved plist.

```sh
launchctl print "gui/$(id -u)/com.autotube.local"
tail -n 80 ../output/logs/autotube.log
launchctl bootout "gui/$(id -u)/com.autotube.local"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.autotube.local.plist"
```

To uninstall, boot out the running service first, then remove `$HOME/Library/LaunchAgents/com.autotube.local.plist`. The databases and artifacts remain in the workspace.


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

## Daily EpochByte dashboard approval

Use the EpochByte workspace and its existing YouTube grant. On this Mac, the database and checkpoints are under `output/phase-4-5-live/`. In the repository-root `.env`, set `AUTOTUBE_DAILY_PUBLIC_REVIEW_ENABLED=true` and enable both YouTube upload switches. In Automation, select **Semi-autonomous**, enable **Daily automation**, and set **17:00** in **Asia/Kolkata**. The scheduler recovers a missed start on the same IST day. It skips missed days and closes approvals at midnight IST.

Open **Approval Queue**, play the day's Short with audio, and review the sources, validation, complete description and disclosures. Save any title, description, hashtag or category edits, then review the new revision. **Request Regeneration** replaces the visuals once while preserving the evaluated script and narration. **Reject Video** closes the draft. To publish, confirm the exact public upload to EpochByte, certify compliance with the YouTube Community Guidelines, and click **Approve & Publish**. Follow the upload and its YouTube link in Automation. When disclosure readback is incomplete, verify the indicated disclosure in YouTube Studio. [YouTube video resource](https://developers.google.com/youtube/data/reference/rest/v3/videos)

Use **Emergency stop** in Automation to stop new work and further upload writes. Reset the controls and save the schedule to resume. If OAuth needs attention, use **Connect EpochByte to YouTube** in Automation. The login LaunchAgent keeps the service available at `http://localhost:8000/dashboard/`.

## Legacy scheduled release and one-off verification

1. Select the workspace containing the EpochByte grant and private upload history. The existing default workspace and historical EpochByte workspace are separate. For this Mac, set the following in the repository-root `.env` if the EpochByte workspace is the intended dashboard workspace. Keep the original token encryption key. These settings preserve both workspaces and use the historical research, video and review checkpoints with the historical application DB.

   ```dotenv
   AUTOTUBE_DATABASE_URL=sqlite:////Users/sameerakmal/AutoTube/output/phase-4-5-live/live.db
   AUTOTUBE_RESEARCH_CHECKPOINT_PATH=/Users/sameerakmal/AutoTube/output/phase-4-5-live/research.db
   AUTOTUBE_VIDEO_CHECKPOINT_PATH=/Users/sameerakmal/AutoTube/output/phase-4-5-live/video.db
   AUTOTUBE_YOUTUBE_CHECKPOINT_PATH=/Users/sameerakmal/AutoTube/output/phase-4-5-live/youtube.db
   AUTOTUBE_YOUTUBE_CHANNEL_ID=UCYLdAOSTXvjj22zrpT6sWxA
   ```

2. Keep the current Google Cloud project, client and registered loopback callback. From `backend/`, run `.venv/bin/python -m autotube youtube-publishing-check --refresh`. Confirm `refresh_verified`, `remote_channel_verified` and `direct_upload_scopes`. The app uses `youtube.upload` for media and `youtube.readonly` for channel identification, receipt recovery and owner readback. Analytics is optional and has its own consent button. [YouTube uploads](https://developers.google.com/youtube/data/reference/rest/v3/videos/insert)
3. Google's November 2, 2026 change enables public video inserts for unverified API projects. Branding verification is separate. Check **Google Auth Platform → Audience** for the current OAuth publishing status. External Testing refresh tokens for these scopes expire after seven days. Follow the console's requirements for the project's audience if a durable grant is needed. The limited-audience exception can apply. [API revision history](https://developers.google.com/youtube/data/revision_history#november-2-2026) · [Google verification exceptions](https://support.google.com/cloud/answer/13464323) · [OAuth token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)
4. After separate activation approval, enable both YouTube upload switches. Set generation early enough for review, such as **09:00**, and set the release time to **17:00 Asia/Kolkata**. Choose **Scheduled public publishing** and enable **Daily automation** and **Direct public uploads**. The schedule enables the release slot. The exact Short still requires express approval before the worker can upload. Unapproved drafts expire for publishing at the end of their local day. A late approval can produce a same-day release after 17:00. [YouTube Developer Policies](https://developers.google.com/youtube/terms/developer-policies)
5. Review the MP4 and the final metadata. The following commands show the package and authorize the exact hash. Explicitly confirm that the content complies with YouTube's Community Guidelines. The approval includes public visibility, the full description, the reconciliation tag, and the disclosure fields.

   ```sh
   .venv/bin/python -m autotube youtube-public-draft RUN_ID
   .venv/bin/python -m autotube youtube-approve-public RUN_ID --approval-sha256 SHA256 --certify-community-guidelines
   ```

   A journal entry specifically prepared as a one-off test uses the same command and an invocation-scoped write permission. This test is allowed at the time of approval and consumes the same IST daily public slot. Keep the persistent switches and scheduler off during the test.

6. Verify that execution history reaches **Published** and shows a YouTube URL. The worker checks the video's channel and marker, public visibility, upload status, successful processing, and audience and synthetic media disclosures. If the API omits the synthetic media field, confirm **AI use: Yes** for that exact video in Studio, then run `youtube-reconcile-public RUN_ID --studio-synthetic-video YOUTUBE_VIDEO_ID`. A direct public insert starts processing on YouTube after transfer. The time when a Short becomes playable can follow the scheduled upload time.

## Pausing and troubleshooting

- **Emergency stop** blocks new media writes. A request already sent may finish. **Check YouTube receipt** and `youtube-reconcile-public RUN_ID` can verify a receipt with writes paused.
- Turning off daily automation pauses scheduled starts and releases. Turning off autonomous publishing pauses the release path. A failed or uncertain final request occupies the public slot until reconciliation. The worker never changes a private result to public.
- If an access grant expires or is revoked, reconnect the same channel when authorized. Google OAuth consent grants API access. The separate artifact approval grants permission to publish that exact Short. Recurring hands-off publishing of future, unseen Shorts is outside this approval workflow. Sustained deployment also requires operational checks for token revocation, stale stored API data, and optional Analytics authorization and retention. [YouTube Developer Policies](https://developers.google.com/youtube/terms/developer-policies#authorization) · [Google OAuth token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)
- Keep the local app and Mac awake at release time. A login agent cannot start work while the Mac is asleep, logged out or shut down. Install or enable the service only after approval.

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
