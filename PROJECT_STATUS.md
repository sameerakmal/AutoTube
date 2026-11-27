# Project status

## Phase 1 · Backend foundation

Complete. The backend provides migrated SQLite storage, versioned system and settings endpoints, administrator authentication, and typed workflow state. The original foundation suite passed 21 tests. PostgreSQL migration SQL compiles. A live PostgreSQL deployment is pending verification.

## Phase 2 · Research and script generation

| Deliverable | Acceptance |
| --- | --- |
| Topic research and ranking | The graph records candidate scores and selection reasons, excludes restricted and duplicate titles, and uses publication dates where available. |
| Evidence collection | Approved RSS summaries supply source URLs and text. The graph verifies each excerpt against its source and expands the evidence search when needed. |
| Script and evaluation | Each draft records its narration, scene keywords, evidence, estimated duration, and critic result. The graph revises weak drafts or gathers more evidence within a shared cap of three revisions. |
| Checkpoints and budget | SQLite checkpoints persist between CLI invocations. A durable database counter enforces the configured daily request cap. Tests verified pausing at quota and resuming from the failed stage. |
| Live providers | The Gemini and RSS adapters are implemented and exercised through mocked HTTP. A live run is pending an authorized free-tier key and source configuration. |

### Verification

- The backend suite passed 40 tests on Python 3.12.16, including migration of an existing Phase 1 database, topic filters, invalid outputs, evidence and critic routing, request accounting, and recovery from a quota pause.
- The CLI dry run rejected the first fixture draft, accepted a revised script with an estimated duration of 40.4 seconds, and reopened the same result in a separate process.
- Alembic found no differences between the migrated SQLite schema and the models.

### Setup and scope

Run `uv run alembic upgrade head` and `uv run python -m autotube run --dry-run` from `backend/`. [Setup and live provider configuration](README.md#run-the-research-workflow)

Phase 2 uses two NASA RSS feeds as its live research sources. It collects their summaries, so some topics may lack enough evidence or independent corroboration. Topic duplication is based on normalized and similar titles in recent live history. Semantic fact-checking is model-assisted, and estimated duration will need to be confirmed against narration. Historical performance will enter topic ranking after analytics exists.

## Phase 3 · Media and video generation

| Deliverable | Acceptance |
| --- | --- |
| Stock footage and rights | The selector supports keyless NASA and Commons media and optional Openverse discovery. Pexels and Pixabay remain optional footage sources. Each export records the selected assets and their rights evidence. |
| Narration and captions | The offline video used local Kokoro-82M with `af_heart`. Caption cues use the sample positions of the rendered phrases. Animated captions are burned in and an SRT sidecar is included. |
| Vertical video | The demo exported 1080 × 1920 at 30 FPS, H.264 video and AAC audio. Its four animated lunar illustrations include credited NASA texture, crossfades, and an original music bed. |
| Quality checks and recovery | FFprobe verified streams and duration. FFmpeg decoded the complete file and checked for sustained black frames. Audio analysis checked level, silence, and alignment. The graph recovered from a real duration mismatch. Tests also exercised missing assets, narration failure, render failure, quota, and checkpoint resume. |

### Verified demo

[Review the generated MP4](output/videos/df9ecf96-2c16-415d-b00c-6a00497ea44a/autotube.mp4) · [Quality metrics](output/videos/df9ecf96-2c16-415d-b00c-6a00497ea44a/quality.json) · [Asset licensing](output/videos/df9ecf96-2c16-415d-b00c-6a00497ea44a/licenses.json)

- FFprobe measured 30.633 seconds and 919 video frames. Deterministic QA found no sustained black frames or clipped peaks. Audio peak and RMS measured −1.79 and −20.22 dBFS. Four representative frames were reviewed for caption placement, framing, and legibility.
- The 14 ASS/SRT cues differed from their measured sample positions by at most 5 ms. Waveform comparison detected no shift in the muxed narration at the cue starts.
- Kokoro’s first read measured 27.175 seconds against a 30-second minimum. The graph routed back to narration and gently time-stretched the recorded phrases with pitch preserved. The updated audio measured 30.602 seconds and the graph recalculated the cues.
- Local benchmark on Apple Silicon with Python 3.12.16, Kokoro ONNX on CPU, and FFmpeg 9.1. Isolated Kokoro narration took 6.90 seconds. Narration plus retiming in the complete run took 7.40 seconds. FFmpeg rendered the 919-frame export in 10.32 seconds, about 89 frames per second. QA took 0.52 seconds. These are single-run measurements on this machine. GitHub Actions CPU benchmarking remains pending.
- The backend suite passed 53 tests. The locked media environment resolved offline, and Alembic found no schema differences.

### Setup and pending verification

[Render commands and optional provider setup](README.md#generate-a-video)

The demo runs locally after a one-time model download. The configured Gemini key still needs free-tier confirmation before live generation. Pexels and Pixabay were tested with mocked responses. Edge remains opt-in.

## Phase 4 · YouTube integration

| Deliverable | Acceptance |
| --- | --- |
| OAuth and token handling | The local channel connection uses browser-bound one-time state, PKCE, scoped OAuth grants, and encrypted access and refresh tokens. Tests exercise grant expiration, a 401 during upload, revocation, and disconnect. |
| Metadata and approval | The API previews the verified MP4, generates and edits metadata, includes references and media credits, and records audience and synthetic-content decisions. A LangGraph interrupt persists the approval request and resumes only when the operator approves or rejects it. |
| Upload and recovery | Tests exercise resumable transfer, offset recovery after reopening the app, quota pauses, private defaults, explicit public and scheduling permission, and persistence of observed receipts and upload history. |
| Duplicate prevention | The upload reservation binds the authorized channel to the approved MP4 hash. The recovery path reconciles uncertain final transfers against a unique marker. A missing match keeps the upload reserved without a second insert. |

### Verification

- All 71 backend tests passed on Python 3.12.16, including 18 YouTube cases. Alembic upgraded the local database to `0004_youtube` and reported no schema drift.
- Mocked Google tests verified OAuth and upload behavior. The interrupted transfer resumed at byte 262,144 without requesting a second upload session. In the ambiguous-final test, a later playlist match recovered the video ID without another insert.
- A fresh Phase 4 database produced a 30.633-second H.264/AAC video through the existing offline CLI. Its range preview, metadata preparation, and approval checkpoint were exercised through the API while live uploads stayed disabled.
- [Google Cloud Console setup and private test procedure](README.md#youtube-integration)

### Pending live verification

The Google Web application client, matching callback, pinned channel, and encryption key are configured locally. A real private upload still requires Google account consent and explicit approval of the specific draft. Sustained deployment will require the YouTube data retention and grant-review lifecycle.

## Phase 4.5 · Keyless media and publishing readiness

- Live API checks retrieved and validated a NASA image, a Commons image and WebM video, and an Openverse image verified against its Commons record. Pexels and Pixabay were unavailable for live checks. The integration used no stock credentials, local Kokoro narration, and no paid media service.
- The first live render exposed full-range JPEG output and a blank NASA image. The renderer now enforces the limited-range export profile, and still-image validation rejects assets with insufficient visible detail. Media selection continues with cached cleared assets and original illustrations during provider cooldowns.
- The completed 30.633-second Short uses a NASA still, a Commons still, an Openverse-discovered CC BY 2.0 still, and an original animated closing scene. FFmpeg decoded the full 1080 × 1920, 30 FPS export, and QA recorded 14 captions, at most 5 ms of caption drift, and no issues. Four frames were reviewed for framing and legibility. [Video](output/videos/eceabfdc-8c33-4ef8-b261-6da822d44d34/autotube.mp4) · [Licenses](output/videos/eceabfdc-8c33-4ef8-b261-6da822d44d34/licenses.json) · [QA](output/videos/eceabfdc-8c33-4ef8-b261-6da822d44d34/quality.json)
- The full backend regression suite passed 80 tests. Alembic found no schema drift.
- The Phase 4.5 API check verified the local OAuth configuration and encryption key, returned an HTTP 206 range preview, and staged this export as a private draft with the media credits included. The verification database and checkpoints are under `output/media-verification/`. Live uploads are disabled. Google browser consent and approval of this draft are pending.
- On 26 November 2026, the configured Gemini key returned HTTP 200 for the `gemini-3.1-flash-lite` metadata endpoint in 0.62 seconds. This used one metadata request and zero generation requests.
- The operator confirmed that billing is disabled for `gen-lang-client-0692326278` and that Gemini 3.1 Flash-Lite has 15 RPM, 250,000 TPM, and 500 RPD on the Free tier. The key copied from that project matched the local configuration. The local free-tier confirmation is set. The isolated live run uses a 60-request shared daily budget and caps Gemini at 12 requests per minute.
- Live run `18fc0e8c-79e4-4b65-b79d-7aca51ad0ab7` fetched both NASA feeds and selected “What would you eat on Mars?” It paused at evidence collection after the provider retries. The 15 workflow generation attempts and one diagnostic produced 12 HTTP 503 responses, three read timeouts, and one HTTP 200. Peak observed use was six requests in a rolling minute. Gemini reported 2,150 input and 537 output tokens for the successful response. Network time was 140.31 seconds across Gemini calls. The audit window was 668.82 seconds including cooldowns. [Latest checkpoint export](output/phase-4-5-live/research-evidence-resume.json) · [Request audit](output/phase-4-5-live/api-requests.jsonl)
- Fact verification, script generation, critic evaluation, and the live-script render remain pending at that checkpoint. The regression suite passed all 80 tests. Live and non-private uploads remain disabled.

### Phase 4.5 · Groq fallback and live continuation

- The local configuration prefers Groq `openai/gpt-oss-120b` and retains Gemini `gemini-3.1-flash-lite` as fallback. Both use the existing structured output contracts and local validation. Retry exhaustion and rate limits cause provider switches or a resumable pause. Migration `0005_llm_usage` records attempts and reported tokens separately by model, including attempts made before fallback.
- A live probe on the operator-confirmed Groq Free organization returned HTTP 200 and valid strict JSON in 0.486 seconds, using 113 input and 30 output tokens. Its response headers confirmed 1,000 requests per day and 8,000 tokens per minute. Groq documents 30 requests per minute and 200,000 tokens per day for this model on the Free plan. [Groq rate limits](https://console.groq.com/docs/rate-limits)
- Groq continued the existing Mars run. The initial feed summary did not satisfy the two-excerpt minimum. The run resumed at the selected topic using the full article from NASA’s public REST API, with previous checkpoints retained. The critic rejected drafts that overstated what had been tested. The research and review requirements stayed in force. [NASA source](https://science.nasa.gov/directorates/smd/nasa-eyes-crop-candidates-for-future-menus/) · [Request audit](output/phase-4-5-live/api-requests.jsonl)
- An editorial pass narrowed the final script to claims present in the verified excerpts. The live critic scored it 91/100 with no outstanding issues. The research ledger recorded 26 Groq attempts with 38,758 input and 12,928 output tokens and 21 Gemini attempts with 9,247 input and 1,303 output tokens, including the original Gemini run. Two Groq HTTP 429 responses triggered fallback before token-headroom pacing was added. [Completed research](output/phase-4-5-live/research-groq-reviewed.json)
- The Mars Short passed video QA at 35.733 seconds, 1080 × 1920, and 30 FPS. It used three licensed images and two original animated visuals. Production took 40.63 seconds across its stages and made 13 budgeted catalog requests. Groq used one additional request for the draft metadata, which was edited to keep future Mars meals hypothetical. The isolated daily budget reached 61 requests including metadata. [Mars Short](output/videos/cc0053a3-ad3b-49de-b69f-06292819de64/autotube.mp4) · [Video QA](output/videos/cc0053a3-ad3b-49de-b69f-06292819de64/quality.json) · [Private draft](output/phase-4-5-live/mars-draft.json)
- All 85 regression tests passed. Alembic found no schema drift. The loopback backend reports ready. After browser consent, the backend verified the connected YouTube channel as `UCYLdAOSTXvjj22zrpT6sWxA`, matching the configured channel. Private draft revision 2 awaits the operator’s disclosure selections and explicit upload approval. Both upload switches are disabled.

## Phase 4.6B · Generated visuals

- Live production uses Groq for visual direction with Gemini fallback, and Cloudflare FLUX.2 Klein 4B for 720 × 1280 portraits. The rendered Short uses full-frame crop, eased camera moves, and cue-aligned cuts and dissolves. Pillow supplies original fallback artwork. Stock media is disabled by default and the local MFLUX experiment is outside the production pipeline.
- The Mars rerender reused the previously evaluated script and byte-identical narration and captions. Groq planned the five shots. The first Cloudflare response verified the exact portrait size and reported 104.2 Neurons. Five initial images and four editorial refinements consumed 937.8 Neurons. The UTC ledger total was 1,042 Neurons including the earlier 576 × 1024 smoke test. [Neuron receipts](output/phase-4-6b/cloudflare-portrait-usage.json)
- The 35.733-second 1080 × 1920 video passed H.264/AAC decode and timing QA at 30 FPS. QA measured 13 captions, a maximum 5 ms caption timestamp delta, and zero sustained black frames. [Review video](output/phase-4-6b/mars-review/autotube.mp4) · [Scene frames](output/phase-4-6b/mars-review-frames.jpg) · [QA](output/phase-4-6b/mars-review/quality.json)
- All 94 backend tests passed, and Alembic detected no schema drift.

The operator approved the visual quality on 26 November 2026. Phase 4.6B is complete.

### Phase 4.5 · Private upload verification complete

- The approved Cloudflare export is staged as private draft revision 3 in the Phase 4.5 live workspace. Its MP4 hash matches the approved review file, and the authenticated preview returned HTTP 206. Revision 2 is superseded. Revision 3 retains the reviewed title, description, hashtags, and NASA reference. Its credits identify the five generated visuals, and the synthetic-content flag is enabled. [Revision 3 draft](output/phase-4-5-live/mars-draft-revision-3.json)
- The operator authorized one private upload of revision 3 to EpochByte (`UCYLdAOSTXvjj22zrpT6sWxA`) and confirmed the audience and synthetic-content settings. The upload used one resumable insert and transferred all 11,590,129 bytes. YouTube returned video ID `ah0JSK7QJJ0`. [Private video](https://www.youtube.com/watch?v=ah0JSK7QJJ0) · [Upload receipt](output/phase-4-5-live/mars-upload-receipt.json)
- The owner-authenticated readback on 26 November 2026 confirmed upload status `processed`, processing status `succeeded`, private visibility, and no scheduled release. The saved title, full description, five hashtags, and Education category matched revision 3. YouTube Studio confirmed **Made for kids: No** and **AI use: Yes**. [Verification report](output/phase-4-5-live/mars-upload-verification.json) · [Studio disclosure check](output/phase-4-5-live/mars-studio-disclosure.json)
- The approval, upload receipt, and `upload_verified` event are recorded in `output/phase-4-5-live/live.db` under publication video ID `eba38247-a298-4a03-a111-d704ccd3cc62`. The upload override applied only to the one-time process. Both upload switches were disabled after verification, and all 95 regression tests passed. The operator later approved starting Phase 5.

## Phase 5 · YouTube Analytics and adaptive content strategy

Implemented and verified on November 26, 2026. Phase 5 adds read-only YouTube Analytics collection, local performance reports, strategy drafts with Groq and Gemini routing, and an operator-approved feedback loop into Research, Script, and Visual Director. The existing LangGraph checkpoints remain in use.

- **EpochByte live check.** The YouTube Data API returned HTTP 200 and confirmed the existing Mars Short `ah0JSK7QJJ0` was private. The connected grant also returned HTTP 200 for the video-filtered Analytics query, so additional consent was unnecessary. Analytics returned zero rows for the requested November 25 Pacific reporting date. AutoTube saved snapshot `d47a6a5f-c3f2-48e9-afea-a3a88d824b35` in the Phase 4.5 live database at 12:22:16 p.m. IST on November 26. A second invocation reused it. The report marks all nine metrics missing and excludes this private video from public cohort comparisons.
- **Acceptance tests.** All 105 backend tests passed, including 10 Phase 5 cases. Labelled synthetic fixtures cover comparative reports, insufficient samples, missing metrics and numeric zeros, OAuth expiry and scope, retries and quota deferral, provider fallback, strategy decisions, and approval propagation through saved checkpoints. The live database migrated to `0006_analytics_strategy` and Alembic reported no schema drift.
- **Production controls.** The paid-services budget remains zero and the target remains one Short per day. Both YouTube upload switches are disabled. The Mars Short remains private. Phase 5 is approved and complete.

[Phase 5 commands](README.md#youtube-analytics-and-adaptive-strategy) · [Architecture](docs/architecture.md#phase-5-decisions)


## Phase 6 · Operator dashboard

- Eight responsive React routes use the existing FastAPI, SQL and LangGraph state. The dashboard includes authenticated checkpoint recovery, manual and automatic topic selection, verified artifact previews, revision-bound publication review, YouTube snapshot history, strategy decisions and quota settings.
- Migration `0007_dashboard` adds durable inputs and revision-request notes. Dashboard sign-in requires a separate server password. A production build is served at `/dashboard/`.
- Verification passed with 112 backend tests, four frontend component and integration tests, TypeScript, lint, and the production build. Chrome checks at 1440 px and 390 px covered sign-in, all eight routes, checkpoint history, and revision-bound playback of a local demo MP4. The built assets passed a scan for configured credentials.
- The local SQLite database was backed up and upgraded to `0007_dashboard`. The post-migration check verified existing record counts and successful reads of saved research and videos, including an older production checkpoint. A separate operator password was configured in the ignored `.env`.
- The target remains one Short per day with a zero paid-services budget. Both YouTube upload switches remain disabled. Phase 6 validation made no live upload or generation request. The operator approved Phase 6.


## Phase 7 · Daily automation, reliability, and deployment readiness

- Migration `0008_automation` adds the daily schedule and execution journal. The Automation dashboard shows the next execution, history, failures, retries, local resource use, and quota usage. The local schedule starts disabled at 09:00 Asia/Kolkata.
- Scheduled production uses local analytics snapshots and eligible unused human-approved strategy guidance, then reuses the research, video, and review checkpoints. It coalesces missed slots, serializes media work across local processes, and stages one verified Short for human review with private metadata. Both upload switches stayed disabled. Phase 7 made no live generation or upload requests.
- The local database was backed up before migration. All 14 pre-existing tables retained their row counts, and Alembic reported no schema drift. Backup and recovery tests include committed WAL data, separate checkpoint files, and the Cloudflare ledger.
- Verification passed with 123 backend tests, five frontend tests, TypeScript, ESLint, Python compilation, and the frontend production build. The schedule tests use an accelerated clock and mocked providers.
- The generated macOS LaunchAgent passed `plutil` validation. The managed service applied migrations to an isolated database, served the built dashboard on loopback, and shut down on SIGTERM. The LaunchAgent is ready for installation. macOS power settings were untouched.
- The Docker configuration and free-hosting assessment are available in the deployment guide. Docker execution, a login-cycle LaunchAgent test, and an external hosting pilot remain unverified. The existing macOS workspace remains the zero-cost deployment path.

[Daily automation](README.md#daily-automation) · [Architecture](docs/architecture.md#phase-7-decisions) · [Deployment and recovery](docs/deployment.md)


## Phase 8 · Evaluation and final validation

**Final development phase completed on 26 November 2026.** AutoTube’s supported target is a single-channel, local workspace that can stage one Short per day with an INR 0 paid-services budget.

| Area | Final result |
| --- | --- |
| Controlled benchmark | The fixed runner and production LangGraph share the same stage implementations. Both passed the clean fixture. With an unsupported hook, LangGraph repaired the script with two extra fixture-model calls. It recovered a real FFmpeg subprocess timeout and passed QA. The fixed runner stopped at the corresponding gates. Both media arms used the same five fixture image responses per case. |
| Failure and recovery | All 11 requested scenarios met their acceptance conditions under the test conditions. These include durable checkpoint recovery, competing schedulers, revision supersession and mocked interrupted upload. |
| Backend and schema | 127 tests passed. Python compilation passed. Fresh migration and read-only schema comparison against the existing application database reported no drift at `0008_automation`. Integrity and foreign-key checks passed for the existing application, research, video, and Cloudflare ledger files. The default review checkpoint file was absent. Review checkpoint coverage uses isolated SQLite files. |
| Frontend and local service | Five tests, TypeScript, ESLint, and the production build passed. A temporary loopback service applied migrations, served the built dashboard with a content security policy, protected the API, and shut down cleanly. Headless Chrome verified dashboard sign-in, navigation, the mobile menu and sign-out. |
| Setup | Fresh Python and npm lockfile installs, an isolated migration, the offline CLI research flow, completed-run inspect and resume, the offline media demo with local Kokoro and FFmpeg, video inspect and resume, and plist lint passed. PostgreSQL offline migration SQL compiled. Kokoro assets already existed locally. Live OAuth and upload were covered by historical evidence and mocks. |
| Security and audit | Repository and reachable history scans found no credential pattern or current local secret-value matches. The local `.env` was ignored and owner-readable only. Advisory scans against the updated npm and Python dependency sets reported zero known vulnerabilities. |
| Operating controls | Read-only verification confirmed the schedule is disabled, both YouTube upload switches are false, and the active channel target is one Short per day with an INR 0 daily budget. Phase 8 made no live generation or upload requests. |

### Confirmed issues fixed

- SQLite connections now enforce the declared foreign keys. A regression tests that a video production without a parent workflow is rejected.
- A YouTube upload that receives a full acknowledged range without a final receipt now enters marker-based reconciliation. Reconciliation handles both the immediate chunk response and a later status probe without a second insert.
- Malformed dashboard Origin headers return HTTP 403. The dashboard hides the private-upload action for terminal failed uploads, matching the backend.
- Dashboard Cloudflare status now accounts for the headroom required for the next reservation. A provider-quota regression also verifies that a 429 blocks further requests for the same UTC day.
- Updated the affected frontend lint and test tools and the backend Pillow and cryptography versions. Hardened Git ignore patterns for environment variants, OAuth secrets, key files, SQLite databases and sidecars.

### Remaining verification

- LaunchAgent installation, macOS logout/login-cycle behavior, sleep and wake on the deployment host, Docker execution, live PostgreSQL, and external cloud deployment remain unverified. No LaunchAgent installation, power-setting changes, or deployment took place.
- The earlier Mars upload was verified as private. No public video has been published for this phase. The real analytics response for the private Short contained zero rows. Audience strategy impact and the sustained live one-Short-per-day rate remain unverified.
- The controlled comparison uses one topic and a synthetic provider corpus. It establishes observed routing and recovery behavior for those cases. It cannot estimate general live model accuracy or semantic visual quality.

[Evaluation and failure matrix](docs/evaluation.md) · [Architecture](docs/architecture.md) · [Deployment and recovery](docs/deployment.md) · [Portfolio materials](docs/portfolio.md)

## Phase 9 — Fully autonomous YouTube Shorts publishing

Implemented on November 26, 2026. **Live activation is pending.** Manual and semi-autonomous modes retain human review. The fully autonomous path checks its channel-specific authorization, runs the existing checkpointed production workflow, audits its publishing safety gate, uploads privately, verifies processing and disclosures, and confirms the public visibility change for the same video ID. The default schedule is 17:00 Asia/Kolkata, with one local-day generation slot and one public slot. The dashboard exposes the controls, work stages, safety findings, audit log and receipt reconciliation. Repeated terminal failures suspend automation.

- **Database.** Migration `0009_autonomous_publishing` is applied to the default database and the separate historical EpochByte database after SQLite backups at `output/backups/pre-phase9-2026-11-26` and `output/backups/pre-phase9-epochbyte-2026-11-26`. The default workspace retains 3 research and 3 production runs. The EpochByte workspace retains 1 research and 5 production runs and the private Mars receipt. Existing LangGraph checkpoint files and assets remain in place.
- **YouTube.** The existing EpochByte refresh token succeeded and Google returned exactly `UCYLdAOSTXvjj22zrpT6sWxA` on channel readback. The grant is limited to upload and read-only Data API scopes. Reauthorization needs `youtube.force-ssl` for visibility updates and `yt-analytics.readonly` for feedback. Confirm the OAuth app's production status and applicable YouTube project eligibility before setting `AUTOTUBE_YOUTUBE_AUTONOMOUS_PROJECT_CONFIRMED`.
- **Validation.** Mocked release tests covered success, stopping on gate or processing failures, missing upload receipts, public update reconciliation, scheduling, recovery, quotas and emergency stop. An isolated local Kokoro and FFmpeg demo passed real media QA. Headless Chrome covered the production dashboard. Python and npm dependency audits found zero known vulnerabilities in the locked sets. The generated LaunchAgent plist passed syntax validation.
- **Operator state.** Both databases are in Manual mode with automation and public publishing off. Both environment-level upload switches are off. No video was uploaded, published or changed during Phase 9. The LaunchAgent and macOS power settings were left untouched. [Activation and recovery](docs/deployment.md#activate-epochbyte-autonomous-publishing) · [Evaluation](docs/evaluation.md#phase-9-autonomous-release-validation)

### Validation and capacity

| Check | Result |
| --- | --- |
| Backend regressions | 146 passed, including the autonomous scheduler and release scenarios. |
| Frontend regressions | 5 passed. TypeScript, ESLint and production build passed. |
| Python and database | Compilation, Alembic consistency, migration from the live workspace’s older revision, fresh SQLite migration and post-migration integrity checks passed. |
| Dashboard and operations | Production browser smoke and plist lint passed. Login startup, wake recovery on the actual Mac and live public release remain unverified. |
| Security | No configured secret matches or common credential patterns were detected in repository files and reachable Git blobs. The ignored `.env` is mode 600. npm audit and pip-audit reported zero known vulnerabilities. |

A first-pass daily run should use about nine model calls, including one Gemini image review, plus RSS reads. Corrections and provider fallback can use more. EpochByte’s current shared request cap is 61 per UTC day. Five to eight fresh portraits typically reserve 1,000–1,600 Cloudflare Neurons, with up to 2,400 reserved if all four extra attempts are used. The daily budget remains 9,000. A first-pass release uses one upload call from the upload bucket, about 52 general Data API units for the update and minimum status reads, plus any additional poll, reconciliation or analytics calls. Google Analytics has separate limits. Estimated paid API cost is ₹0. [YouTube quota](https://developers.google.com/youtube/data/guides/quota_and_compliance_audits)

The offline media run spent about 22 seconds across media stages on this Mac and produced an 11.9 MB MP4. That measurement excludes live research, image generation, uploads and retry waits. Prior exports used roughly 10–40 MB, plus retained assets and checkpoints. The capacity plan starts with 4 GiB available RAM and 20 GiB workspace storage. [Resource envelope](docs/deployment.md#resource-envelope)

### Implementation files

- Created `backend/app/services/publishing_controls.py`, `publishing_gate.py`, and `autonomous_release.py` under the same services directory, plus `backend/migrations/versions/0009_autonomous_publishing.py`.
- Updated the scheduler, dashboard jobs, analytics reports and strategy, video pipeline and runs, YouTube OAuth, upload and publication services in `backend/app/services/`. Updated the analytics agent, Gemini adapter and task instructions in `backend/app/agents/`.
- Updated `backend/app/api/dashboard.py`, `backend/app/api/youtube.py`, `backend/app/core/config.py`, `backend/app/models/database.py`, `backend/app/schemas/strategy.py`, `backend/app/schemas/video.py`, `backend/app/tools/cloudflare_images.py`, `backend/app/tools/youtube.py`, `backend/autotube/__main__.py` and `.env.example`.
- Updated `frontend/src/Automation.tsx`, `Analytics.tsx`, `types.ts` and `dashboard.test.tsx`. Added coverage in `backend/tests/test_automation.py` and `test_research_providers.py`.
- Updated `README.md`, this status report, `docs/architecture.md`, `docs/deployment.md`, `docs/evaluation.md` and `docs/portfolio.md`.

## November 27, 2026 · Direct public publishing

- EpochByte public releases use resumable `videos.insert` with explicit public visibility. The 17:00 IST slot requires approval of the exact validated MP4 and YouTube metadata. Receipt reconciliation and the emergency stop remain available. Owner readback checks public visibility, successful processing and disclosures. A missing synthetic disclosure field prompts an exact-video Studio check.
- A live token refresh and owner-channel read confirmed the existing grant has `youtube.upload` and `youtube.readonly`. Analytics is optional. Google removed the unverified-project private-only restriction on November 2, 2026. The separate OAuth app verification requirements depend on the project's audience and configuration. [Google revision history](https://developers.google.com/youtube/data/revision_history#november-2-2026) · [OAuth verification exceptions](https://support.google.com/cloud/answer/13464323)
- **Why the Moon Changes Shape** is staged for one explicitly approved EpochByte public test. The 34.6-second export uses two NASA Science references and original diagrams. The source, render and publishing checks passed. [MP4](output/videos/04b26c29-5a10-4a82-8841-1d09e338137c/autotube.mp4) · [Exact approval package](output/direct-public-test/approval-package.json)
- Daily automation and the persistent upload switches are off. The Mars receipt still records private visibility. The next live YouTube write requires approval of the staged Short. [Test and recovery runbook](docs/deployment.md#activate-epochbyte-autonomous-publishing)
- **One-off test passed.** On November 27 at 11:50 a.m. IST, YouTube recorded the public release of [Why the Moon Changes Shape](https://www.youtube.com/shorts/f6Ww_i5OU10) on EpochByte. The receipt journal and channel uploads list confirmed one upload. Owner readback confirmed successful processing, the approved metadata and audience setting. Studio confirmed **AI use: Yes**, and the Shorts URL resolved with no sign-in. The initial receipt readback needed read-only reconciliation. The existing Mars Short was verified private, and daily automation remains off. [Verification report](output/direct-public-test/live-verification.json)
