# AutoTube AI

AutoTube is a local, single-channel YouTube Shorts production workspace. An educational Short takes more than a generated script: its claims need sources, its narration and visuals need to fit the format, and an editor needs to review the exact export. AutoTube connects those steps with resumable runs and an operator dashboard. The operating target is one Short per day with an INR 0 paid-services budget.

## Features and stack

- Select an evidence-backed topic from approved NASA feeds, draft a script with citations, and revise it after critic feedback.
- Plan 5–8 narrated shots, use Cloudflare images or local illustrations, and render a 1080 × 1920 Short with timed captions and audio and video QA.
- Inspect sources, drafts, checkpoints, QA results, and a library of finished Shorts in a local dashboard. Approve the exact draft revision before separately authorizing a transfer.
- Collect YouTube Analytics for verified uploads and turn eligible observations into editorial hypotheses for operator approval.
- Run on demand or stage a private draft on a daily schedule. The schedule and both upload switches are disabled for this workspace.

| Layer | Technology |
| --- | --- |
| Orchestration | Python, LangGraph, Pydantic, Groq GPT-OSS 120B, Gemini 3.1 Flash-Lite |
| Application and persistence | FastAPI, SQLAlchemy, SQLite, Alembic, separate SQLite checkpoint stores |
| Media | Cloudflare Workers AI FLUX.2 Klein 4B, Pillow, Kokoro ONNX, FFmpeg, FFprobe |
| Dashboard and integration | React, TypeScript, Vite, TanStack Query, Recharts, YouTube Data and Analytics APIs |

## System architecture

FastAPI and the CLI use the same research, media, and review services. SQL stores runs, daily reservations and receipts. LangGraph checkpoints store the typed decisions and pending stages. The local filesystem holds the generated media and approved artifacts.

```mermaid
flowchart LR
    Operator --> Dashboard["React dashboard"]
    Dashboard --> API["FastAPI"]
    CLI --> Services["Workflow services"]
    API --> Services
    API --> Scheduler["Local scheduler"]
    Scheduler --> Services
    Services --> Graphs["LangGraph research, media and review"]
    Services --> DB[("SQLite application data and quota ledgers")]
    Graphs --> CP[("SQLite checkpoints")]
    Graphs --> Artifacts["Local media and QA reports"]
    Graphs --> Providers["NASA feeds, Groq, Gemini, Cloudflare"]
    Services --> YouTube["YouTube Data and Analytics"]
```

### LangGraph workflow

```mermaid
flowchart TD
    Sources["Snapshot RSS feeds"] --> Topic["Propose and rank topics"]
    Topic --> Evidence["Extract and verify excerpts"]
    Evidence -->|Insufficient evidence, budget remains| Evidence
    Evidence --> Script["Draft from citations"]
    Script --> Critic{"Critic and script gates"}
    Critic -->|Unsupported claim or editorial issue| Script
    Critic -->|Contradicted claim| Evidence
    Critic -->|Pass| Visual["Plan and source shots"]
    Critic -->|Revision limit reached| Stop["Record failure"]
    Visual --> Voice["Synthesize narration"]
    Voice -->|Small duration mismatch| Voice
    Voice -->|Larger mismatch, live model available| Script
    Voice --> Captions["Generate synchronized captions"]
    Captions --> Render["Render with FFmpeg"]
    Render -->|Recoverable render error| Render
    Render --> QA{"Media QA"}
    QA -->|Pass| Draft["Stage revision-bound draft"]
    QA -->|Recoverable failure| Render
    Draft --> Review{"Operator approval"}
    Review -->|Edit or replace| Draft
    Review -->|Approved| Ready["Eligible for separate upload authorization"]
```

### Agent responsibilities

| Component | Model-driven work | Deterministic controls |
| --- | --- | --- |
| Research and topic selection | Propose and score topic candidates and extract potential evidence | Fetch approved feeds, filter duplicates and restricted topics, rank eligible candidates, and verify quotes in source snapshots |
| Script and critic | Draft narration with citations, assess claim support by segment, and give revision feedback | Validate schemas, check references and duration, cap revisions, and route to research or rewriting |
| Visual Director | Plan shot prompts, camera moves, and transitions from the critic-passed script | Fix the shot timing targets, validate the plan, cache assets, enforce image limits, and produce fallbacks |
| Analytics and Strategy | Propose editorial experiments from local summaries when a model is available | Compute descriptive cohorts, distinguish missing values from zero, and apply only an approved recommendation |
| Review and publishing | Draft editorial metadata when configured | Require operator approval and upload authorization, bind both to the current revision and file, and reconcile uncertain uploads |

AutoTube is agentic because it can select a source-backed direction, evaluate the results of intermediate steps, and change its next action based on evidence and critique without an operator advancing every node. Tools run through typed application interfaces. Groq and Gemini return structured data and have no provider-side tool execution in this application. The scheduler, provider fallback, checkpoint replay, media rendering, and publishing gates follow application rules. See the full [capability and evidence matrix](docs/evaluation.md#agentic-capabilities) and [architecture](docs/architecture.md).

## Local setup

Use Python 3.11 or later and [uv](https://docs.astral.sh/uv/). The project selects Python 3.12 by default.

From the repository root, create the local environment file.

```sh
test -e .env || (umask 077; cp .env.example .env)
cd backend
uv sync --locked
uv run python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Set `AUTOTUBE_ADMIN_TOKEN` in the root `.env` to the generated value. This enables the settings API. System probes work without a token.

```sh
uv run alembic upgrade head
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [Swagger UI](http://127.0.0.1:8000/docs) to try the settings endpoints. Use **Authorize** and paste the token without the `Bearer` prefix. For a checkout that already has `backend/.venv`, the same commands can use `.venv/bin/alembic` and `.venv/bin/uvicorn` directly from `backend/`.

| Endpoint | Behavior |
| --- | --- |
| `GET /api/v1/health` | Reports API liveness. |
| `GET /api/v1/readiness` | Reports whether the database has the current schema and usable channel settings. Returns `503` when unavailable. |
| `GET /api/v1/settings` | Returns the current channel settings. Requires a bearer token. |
| `PATCH /api/v1/settings` | Validates and updates supplied fields. Requires a bearer token. Returns `409` if a simultaneous edit won the update. |

For example, submit `{"niche": "Space education", "publishing_time": "08:00"}` in Swagger UI. The SQLite database is stored at `backend/autotube.db` by default.

## Run the research workflow

From `backend/`, apply the migrations and run the offline demo.

```sh
uv run alembic upgrade head
uv run python -m autotube run --dry-run
```

The CLI reports the run ID on stderr and writes the result as JSON on stdout. The demo uses synthetic sources and model responses for a Moon-themed script. It deliberately starts with an unsupported hook so the critic can route it through one revision. It runs without API credentials or an API server.

Use the run ID to reopen the result or continue an interrupted or quota-paused run.

```sh
uv run python -m autotube inspect RUN_ID
uv run python -m autotube resume RUN_ID
```

The research CLI uses a filesystem lock and is verified on macOS. Keep the application database and `backend/research-checkpoints.db` together to preserve run history and checkpoints. Use `AUTOTUBE_RESEARCH_CHECKPOINT_PATH` to set an alternate checkpoint file. The CLI returns exit code `2` on a quota pause.

### Optional live research

1. Configure a free-tier model provider in the root `.env`. For Groq, set `AUTOTUBE_GROQ_API_KEY` and confirm the key's organization is on the Free plan before setting `AUTOTUBE_GROQ_FREE_TIER_CONFIRMED=true`. AutoTube uses `openai/gpt-oss-120b`. For Gemini, set `AUTOTUBE_GEMINI_API_KEY`, confirm the project and model quota in AI Studio with billing disabled, and set `AUTOTUBE_GEMINI_FREE_TIER_CONFIRMED=true`. AutoTube uses `gemini-3.1-flash-lite`. [Groq organization limits](https://console.groq.com/settings/limits) · [Groq rate-limit documentation](https://console.groq.com/docs/rate-limits) · [Gemini API rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)
2. Set `AUTOTUBE_LLM_PRIMARY_PROVIDER=groq` and `AUTOTUBE_LLM_FALLBACK_PROVIDER=gemini` to prefer Groq. Use `gemini` as the primary to reverse that order and `none` as the fallback to use one provider. Defaults are `gemini` and `none`; each selected provider must have a key and its free tier confirmed.
3. Set `niche`, a positive `daily_api_request_limit`, and at least one approved feed in channel settings. The supported feeds are `https://www.nasa.gov/feed/` and `https://science.nasa.gov/feed/`. A space or Earth-science niche fits the available sources. [NASA RSS feeds](https://www.nasa.gov/rss-feeds/)
4. From `backend/`, run `uv run alembic upgrade head`, then `uv run python -m autotube run --live`. For a saved run, use `uv run python -m autotube resume RUN_ID`. Switching providers keeps the run ID, research settings, and LangGraph checkpoints. Only approved source material and workflow context go to the configured providers. [Gemini API terms](https://ai.google.dev/gemini-api/terms) · [Groq terms](https://groq.com/terms-of-use/)

Both adapters send structured-output schemas and validate every result with the same Pydantic models. Transport errors and server errors get bounded exponential backoff. A rate limit or repeated provider failure opens an in-process cooldown and AutoTube tries the configured fallback. When no provider is ready, the run pauses and can resume from its checkpoint. The shared UTC daily cap counts every attempt, including retries and switches. The app records requests and available input and output tokens separately by model. Provider quotas apply independently of AutoTube's cap.

## Generate a video

Install FFmpeg and FFprobe with `libx264` encoding and the `ass` filter. Put them on your path or configure `AUTOTUBE_FFMPEG` and `AUTOTUBE_FFPROBE`. AutoTube also detects the local executables under `.tools/media-env/bin/`.

From the repository root, download the Kokoro v1.0 ONNX model and voices once. The two files total about 354 MB. The inference package includes its eSpeak loader. [Kokoro model and license](https://huggingface.co/hexgrad/Kokoro-82M) · [Kokoro ONNX release files](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0)

```sh
mkdir -p .tools/kokoro
curl -fL https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx -o .tools/kokoro/kokoro-v1.0.onnx
curl -fL https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin -o .tools/kokoro/voices-v1.0.bin
cd backend
uv sync --locked --extra media
uv run --extra media alembic upgrade head
uv run --extra media python -m autotube demo --music
```

The demo uses fixture research, locally rendered lunar diagrams, and real Kokoro narration with `af_heart`. The optional `--music` flag adds AutoTube’s original score. Once the dependencies and weights are present, this command runs locally without API credentials or recurring service costs. It writes `autotube.mp4`, timed `captions.srt`, `credits.txt`, `licenses.json`, and `quality.json` under `output/videos/<video-run-id>/`. The demo’s lunar texture comes from NASA SVS. [NASA CGI Moon Kit](https://svs.gsfc.nasa.gov/4720/) · [NASA media usage guidelines](https://www.nasa.gov/nasa-brand-center/images-and-media/)

Render or resume a specific run from `backend/`.

```sh
uv run --extra media python -m autotube video RESEARCH_RUN_ID --voice am_michael --speed 1.05
uv run --extra media python -m autotube video-inspect VIDEO_RUN_ID
uv run --extra media python -m autotube video-resume VIDEO_RUN_ID
uv run python -m autotube video-rerender SOURCE_VIDEO_RUN_ID
```

`video` accepts a completed research run that passed the script critic. `video-rerender` creates a fresh video run with the source run’s evaluated script, copied narration and caption files, and a new visual plan. Both use the 1080 × 1920, 30 FPS H.264/AAC profile. The configured duration interval governs the measured narration and encoded video. The `minimal` and `compact` caption styles use smaller text. Keep `backend/video-checkpoints.db`, the application database, and the original output directory together when resuming runs.

### Generated visuals for live Shorts

Configure `AUTOTUBE_CLOUDFLARE_ACCOUNT_ID` and a scoped `AUTOTUBE_CLOUDFLARE_API_TOKEN` in the ignored `.env`. Verify the account is on Workers Free before setting `AUTOTUBE_CLOUDFLARE_WORKERS_FREE_CONFIRMED=true`. Workers Free supplies 10,000 Neurons per UTC day. AutoTube reserves against a 9,000-Neuron ceiling and sends requests directly to Workers AI using the fixed FLUX.2 Klein 4B model. [Cloudflare pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) · [FLUX.2 Klein 4B](https://developers.cloudflare.com/workers-ai/models/flux-2-klein-4b/)

Set a positive `daily_api_request_limit` through `PATCH /api/v1/settings` and configure the free-tier LLM credentials from `.env.example`. For visual direction, Groq takes priority and Gemini provides fallback. The visual plan specifies five to eight shots, their narration segments, topic-specific prompts, camera motion, and transitions. Every prompt uses the same lighting, palette, and composition guidelines. Scientific visuals use supported details and stylized illustrations of speculative scenes.

The 720 × 1280 images fill the 1080 × 1920 frame using eased motion, cuts, and short dissolves timed from narration samples. Original Pillow illustrations fill missing shots when the director or Cloudflare is unavailable, the budget is exhausted, or generated output fails validation. Stock catalogs are off by default. Local MFLUX remains an offline experiment.

The SQLite ledger defaults to `backend/cloudflare-usage.db`. Share this file across databases and run configurations that use the same account. It admits one new Cloudflare-funded video run per account per UTC day, with up to eight first attempts and four additional attempts per run. Each request reserves 200 Neurons before transmission and settles against the `cf-ai-neurons` header when available. Uncertain requests retain their reservation. A missing header on an HTTP 200 response stops new Cloudflare requests for that UTC day. The ledger covers AutoTube's requests. Other uses of the same Cloudflare account consume its shared Workers Free quota.

Plans are saved in the run folder. Generated portraits are validated and cached by model, dimensions, and prompt under `output/videos/.image-cache/`. Keep that cache and the ledger with your checkpoints to recover interrupted runs. `licenses.json` records image provenance and shot motion. Review scientific illustrations alongside the narration and captions before approving a video.

### Legacy catalog media

Set `AUTOTUBE_STOCK_MEDIA_ENABLED=true` to select the legacy catalog pipeline. Use the command below from `backend/` to test it with the fixture script and local Kokoro narration.

```sh
uv run --extra media python -m autotube demo --live-media
```

- **Wikimedia Commons** supplies images and supported video files across topics. AutoTube checks each file's Commons metadata for a consistent public-domain, CC0, or CC BY record and a named creator. It skips files with flagged restrictions and licenses with noncommercial, no-derivatives, or share-alike terms. [Commons Imageinfo API](https://www.mediawiki.org/wiki/API:Imageinfo)
- **NASA Image and Video Library** joins the search for space and Earth-science scenes. NASA hosts third-party assets as well as its own work. AutoTube accepts individually reviewed items with recorded evidence or items with explicit NASA attribution and public-domain or U.S. government-work wording. It skips items with ambiguous ownership or flagged restrictions. [NASA Library API](https://images.nasa.gov/docs/images.nasa.gov_api_docs.pdf) · [NASA media usage guidelines](https://www.nasa.gov/nasa-brand-center/images-and-media/)
- **Openverse** is optional and uses anonymous image search when `AUTOTUBE_OPENVERSE_ENABLED=true`. AutoTube follows eligible Wikimedia results back to the Commons API and uses the current origin metadata to verify rights. [Openverse API](https://api.openverse.org/v1/)
- **Pexels and Pixabay** are optional footage sources. Set `AUTOTUBE_PEXELS_API_KEY` to include Pexels and set `AUTOTUBE_PIXABAY_API_KEY` plus `--pixabay` on the live `video` command to include Pixabay. Review any depicted brands, people, and property before publication. [Pexels API and terms](https://www.pexels.com/api/documentation/) · [Pixabay API and terms](https://pixabay.com/api/docs/)

The selector uses scene keywords and topic to choose which catalogs to search. It scores relevance and framing and prefers video for explicit motion cues. Downloads are limited to each provider's approved hosts and validated before rendering. Search responses and validated files are reused for 24 hours under `output/videos/.search-cache/`. Rate limits trigger a provider cooldown based on `Retry-After` when supplied and selection continues with the available providers. A missed scene gets original Pillow artwork with FFmpeg pan, zoom, and transitions. Stills preserve their aspect ratio when framed for vertical output.

`licenses.json` records the source page, media URL, creator, license, evidence, retrieval time, and edits for each live asset. `credits.txt` has human-readable attribution. Review the selected assets and credits in context before publishing, including any rights that the catalog cannot establish.

### Other optional media settings

- To enable optional Edge fallback, install with `uv sync --locked --extra media --extra edge`. Confirm authorization for the intended use under the service’s applicable terms, set `AUTOTUBE_EDGE_TTS_TERMS_CONFIRMED=true` and a voice in `AUTOTUBE_EDGE_TTS_VOICE`, and invoke `uv run --extra media --extra edge python -m autotube video RESEARCH_RUN_ID --edge-fallback`. Kokoro remains the primary voice. [Edge TTS client](https://github.com/rany2/edge-tts)
- To use a local track you have rights to synchronize, pass `--music-manifest path/to/track.json`. AutoTube accepts declared CC0 or CC BY 4.0 tracks and records how it edits and mixes them. The track path may be relative to the manifest. [CC0](https://creativecommons.org/publicdomain/zero/1.0/) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

```json
{
  "path": "track.wav",
  "credit": {
    "provider": "local",
    "asset_id": "ambient-track",
    "creator": "Artist name",
    "source_url": "https://example.org/track",
    "license_name": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/"
  }
}
```

Live media catalog lookups, Edge requests, and LLM calls share the UTC daily API request limit. Cloudflare generation uses the separate Neuron ledger. After the shared API limit is reached, media selection can still use its cache and original visuals.

## YouTube integration

AutoTube keeps live uploads disabled until you enable them for an authorized run. Private is the default. You can preview the video and review its metadata locally before connecting a Google account.

### Google Cloud Console setup

1. Create or select a Google Cloud project you control. In **APIs & Services → Library**, enable **YouTube Data API v3**. OAuth handles the upload authorization. [YouTube Data API authorization setup](https://developers.google.com/youtube/data/guides/authentication)
2. Open **Google Auth Platform → Branding** and complete the application registration and support contact information. In **Audience**, use **External → Testing** for development and add the Google Account that owns or manages the intended YouTube channel under **Test users**. Google also provides **Personal** mode for a new project used exclusively by the Google Account that created it. Choose the audience that matches your use. [Google Auth Platform audience options](https://support.google.com/cloud/answer/15549945)
3. In **Google Auth Platform → Data Access**, configure `https://www.googleapis.com/auth/youtube.upload` and `https://www.googleapis.com/auth/youtube.readonly`. AutoTube uses upload permission to send the approved video and read-only permission to identify the channel and reconcile its uploads. [Upload authorization scopes](https://developers.google.com/youtube/data/reference/rest/v3/videos/insert)
4. Open **Google Auth Platform → Clients → Create client**. Choose **Web application**. Under **Authorized redirect URIs**, add exactly `http://localhost:8000/api/v1/youtube/callback`. For a hosted instance, register the exact HTTPS callback and configure the same URI in AutoTube. [Google OAuth client setup and redirect rules](https://support.google.com/cloud/answer/15549257)
5. From `backend/`, run `uv sync --locked --extra media` and generate the local encryption key. Save the OAuth client ID, OAuth client secret, and generated key in the repository-root `.env` as `AUTOTUBE_YOUTUBE_CLIENT_ID`, `AUTOTUBE_YOUTUBE_CLIENT_SECRET`, and `AUTOTUBE_YOUTUBE_TOKEN_KEY`. Use the same encryption key when restarting. Set `AUTOTUBE_YOUTUBE_CHANNEL_ID` to pin the connection to a specific channel. Keep this key, the OAuth secret, and Google’s downloaded credentials out of version control and chat.

```sh
uv run --extra media python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
uv run --extra media alembic upgrade head
uv run --extra media uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [the local API docs](http://localhost:8000/docs) and authorize Swagger with your AutoTube admin token. Read `GET /api/v1/youtube/privacy`, then execute `GET /api/v1/youtube/auth` with `accept_youtube_terms=true`. Open the returned `authorization_url` in the same browser. The callback checks the browser cookie, a one-time state value, and the PKCE verifier. Use `GET /api/v1/youtube/status` to confirm the channel ID. `POST /api/v1/youtube/disconnect` removes local OAuth credentials and cached provider receipts. It attempts Google revocation and reports whether Google confirmed it. [Manage Google account permissions](https://myaccount.google.com/permissions)

### Review and private upload

1. List existing renders with `GET /api/v1/videos`. Preview a verified MP4 with `GET /api/v1/videos/{video_id}/preview`, using the administrator token. The endpoint supports byte ranges. The local MP4 is also available in its production folder.
2. Use `POST /api/v1/videos/{video_id}/metadata` to create the draft and enter the LangGraph approval checkpoint. Configured live research uses Gemini for the title, description, and hashtags. Offline and unconfigured runs use a labeled local template. The description preview includes real research references where available, asset credits, and a production disclosure.
3. Use `PATCH /api/v1/videos/{video_id}/metadata` with the current `revision` to edit the draft. Set `made_for_kids` and `contains_synthetic_media` after reviewing the actual video. Use `POST /api/v1/videos/{video_id}/approve` or `/reject` with the resulting revision. Edits to an approved draft require a new approval. [YouTube altered or synthetic content guidance](https://support.google.com/youtube/answer/14328491)
4. For an explicitly authorized private upload, keep the draft private with `publish_at` empty and leave `AUTOTUBE_YOUTUBE_NONPRIVATE_ENABLED=false`. Enable `AUTOTUBE_YOUTUBE_UPLOADS_ENABLED=true` locally and restart the API. Call `POST /api/v1/videos/{video_id}/publish` with the approved revision, exact connected `channel_id`, `confirm_upload=true`, and `certify_community_guidelines=true`. The response queues the transfer. Poll the video record for the YouTube video ID, observed visibility, and history. Verify the resulting video and visibility in YouTube Studio. [YouTube Community Guidelines](https://www.youtube.com/howyoutubeworks/policies/community-guidelines/)
5. To resume after an interruption or a quota pause, repeat the same authorized publish request when the connection or quota is available. If the final transfer may have succeeded, AutoTube checks the owner’s uploads for a unique marker and holds the reservation while the result is unknown. Keep the original database and MP4. [YouTube resumable upload protocol](https://developers.google.com/youtube/data/guides/using_resumable_upload_protocol)

Non-private publishing needs `AUTOTUBE_YOUTUBE_NONPRIVATE_ENABLED=true`. Public publishing and scheduled releases also require `confirm_public=true` on the publish request. Schedules must be in the future, with private visibility, for a video that has never been published. AutoTube requires at least five minutes of lead time before sending upload bytes. [YouTube video status and scheduling](https://developers.google.com/youtube/data/reference/rest/v3/videos#status.publishAt)

### Live verification and policy

- **OAuth testing.** External projects in Testing can authorize only listed test users, up to 100. For the YouTube scopes used here, test grants and their refresh tokens expire after seven days. Reconnect after expiration. Broader deployment may require OAuth verification for the project and scopes. [Google Auth Platform audience and testing](https://support.google.com/cloud/answer/15549945)
- **YouTube audits.** YouTube reversed its previous audit-linked private-only upload restriction on November 2, 2026. The current default quota is shown in Cloud Console, and additional quota requires an API compliance audit. AutoTube explicitly sends the chosen visibility and defaults to private regardless of the provider. [YouTube API revision history](https://developers.google.com/youtube/data/revision_history) · [Quota and compliance audits](https://developers.google.com/youtube/data/guides/quota_and_compliance_audits)
- **Deployment.** The current API is for a single local operator. Keep the application database, YouTube checkpoint database, and token key together. Redact callback query strings in any reverse proxy. A sustained deployment needs the provider’s periodic grant and stored-data refresh or deletion lifecycle. [YouTube API developer policies](https://developers.google.com/youtube/terms/developer-policies)
- **EpochByte verification.** The revision 3 Mars Short was uploaded privately during the approved Phase 4.5 verification. Both upload switches are disabled. [Project status](PROJECT_STATUS.md#phase-45--private-upload-verification-complete)

## YouTube Analytics and adaptive strategy

Run these commands from `backend/` using the same application database and checkpoint paths as the verified upload. `VIDEO_ID` is the local production UUID listed by `GET /api/v1/videos`.

```sh
uv run alembic upgrade head
uv run python -m autotube analytics-collect VIDEO_ID
uv run python -m autotube analytics-report VIDEO_ID
uv run python -m autotube analytics-report
```

AutoTube first tries the existing channel grant. If Google reports `analytics_scope_required`, use the existing browser OAuth flow with `accept_youtube_terms=true&analytics=true` to add `yt-analytics.readonly`. If it reports `analytics_api_disabled`, enable **YouTube Analytics API** in the Google project associated with the OAuth client. The analytics commands use read-only Google calls and work with both upload switches disabled. [Google reports.query authorization](https://developers.google.com/youtube/analytics/reference/reports/query)

The collector requests the first seven Pacific calendar dates for each video, through today for newer videos. It stores views, engaged views, likes, comments, shares, estimated watch minutes, average view duration in seconds, average percentage viewed, and subscribers gained on the video watch page when YouTube supplies them. A timestamped snapshot distinguishes missing metrics from reported zeros. Google may lag the requested date range or return zero report rows, especially for a private video. Recollect public videos after the first week plus the reporting delay to include them in cohort comparisons. A 12-hour cache and a stored quota cooldown limit repeat requests. Reports use snapshots from the last 30 days. Collection removes older snapshots, and disconnect or a revoked OAuth grant removes that channel's snapshots and linked evidence. [Google channel report compatibility](https://developers.google.com/youtube/analytics/channel_reports) · [YouTube Analytics metric definitions](https://developers.google.com/youtube/analytics/metrics)

The report compares mature first-week public snapshots with at least 100 reported engaged views each. Each comparison needs three videos per group with the metric present. It groups by approved topic family, opening format, measured duration band, or rendered visual style where that information is available. Retention comparisons use the published average metrics. Similar exposure and complete separation are required for a signal in engagement counts. These descriptive comparisons cannot establish what caused a difference.

```sh
uv run python -m autotube strategy-propose
uv run python -m autotube strategy-inspect STRATEGY_ID
uv run python -m autotube strategy-history
uv run python -m autotube strategy-decide STRATEGY_ID --approve 0 --note "Test this angle in the next Short."
uv run python -m autotube run --live --strategy STRATEGY_ID
```

Approve a zero-based recommendation index or record a rejection with `--reject --note "Reason"`. The decision is final for that draft. Research receives the topic and family, script generation receives hook, duration, and pacing guidance, and Visual Director receives the approved visual style. Existing source, script review, render, and publication controls still apply.

The strategy agent uses confirmed free-tier Groq first, then Gemini under the existing daily API request budget. A local cold-start mode covers provider or budget failures and runs without external model calls. YouTube measurements stay local. AutoTube matches candidate ideas to relevant observations after generation and records the supporting snapshot references, reasoning, and confidence. Confidence describes available evidence for trying the idea. Each idea remains an experiment. The production goal is one Short per day with a zero paid-services budget.

For the EpochByte validation, the Mars Short remained private. Both Google endpoints returned HTTP 200 and Analytics returned zero rows. The [synthetic analytics fixture](fixtures/analytics_synthetic.json) is used only by tests and contains invented measurements.

## Operator dashboard

The dashboard runs locally against the same FastAPI, SQLite database, LangGraph checkpoints, and video directory as the CLI. Use Node.js 22.12 or newer in the Node.js 22 line, or Node.js 24. From the repository root, install and build the frontend:

```bash
npm --prefix frontend ci
npm --prefix frontend run build
```

Set `AUTOTUBE_DASHBOARD_PASSWORD` in the server's `.env` to a separate random password with at least 16 characters. Keep the existing admin bearer token for CLI/API clients. Apply the backend migration and start the server:

```bash
cd backend
uv run alembic upgrade head
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [the dashboard](http://127.0.0.1:8000/dashboard/). For frontend development, keep FastAPI at that address and run `npm --prefix frontend run dev` from the repo root. Open [the Vite dashboard](http://127.0.0.1:5173/dashboard/) to use the same-origin API proxy. A non-loopback dashboard needs HTTPS, a trusted reverse proxy that forwards the original scheme and host, and one FastAPI worker for the local session and job model.

- **Generate.** In Content Studio choose automatic selection, a source-backed manual topic, or a previously approved strategy. Live research requires a configured niche, a positive daily API request cap, approved RSS feeds, and an enabled free-tier model. The dashboard accepts up to one new live Short per channel-local day and counts existing live research launches. It stages a draft after script review and render QA. The zero-cost target and existing request and image ledgers still apply.
- **Recover.** Agent Pipeline displays saved LangGraph routes, retries, decisions, and errors. Use **Resume workflow** to recover eligible research, production, or draft preparation after interruption. A terminal graph failure is recorded as failed. CLI workspaces remain visible in the pipeline.
- **Review.** Open the draft, play its revision-bound preview, and verify its disclosure and audience settings before approving. A revision request records feedback and sends the draft back for editing. Metadata edits create a new revision. Use **Visual revision** to create a replacement from the reviewed script and audio, then stage the replacement after QA. A superseded draft cannot be approved or uploaded.
- **Upload.** Both YouTube switches are disabled. If uploads are separately authorized and enabled later, the dashboard offers private, unscheduled uploads only. It requires an approved current revision, explicit channel-bound upload consent, and Community Guidelines certification. Existing server-side guards and duplicate reservations continue to apply. Settings reports the switches and provider configuration without revealing credentials.
- **Measure.** Analytics displays stored YouTube snapshots. Use **Collect or load snapshot** for a verified upload. Provider permissions, quotas, reporting delays, and the existing collection cache apply. A dash denotes a missing value. History plots collection times and the report values available at each point. AI Strategy labels exploratory recommendations and displays snapshot evidence and cohort sizes when available. Approved recommendations affect a future run when selected in Content Studio.

Frontend verification:

```bash
npm --prefix frontend run typecheck
npm --prefix frontend run lint
npm --prefix frontend run test
npm --prefix frontend run build
```

## Daily automation

Open **Automation** in the dashboard. A fresh workspace starts in Manual mode with daily automation disabled, a **17:00 Asia/Kolkata** release slot, and a daily limit of one public Short. Run generation earlier to leave time for preview and approval.

| Mode | Generation | Publishing |
| --- | --- | --- |
| Manual | Run now or Content Studio | Human review and explicit upload authorization |
| Semi-autonomous | Daily schedule or Run now | Human review and explicit upload authorization |
| Scheduled public publishing | Daily schedule or Run now | Automated safety gate, approval of the exact Short, direct public upload, and verification of visibility, processing and disclosures |

Turning off daily automation pauses scheduled work. Turning off autonomous publishing pauses the fully autonomous path. Switch to Semi-autonomous to continue making drafts for human review. Emergency stop blocks new YouTube writes, including from manual routes, and permits read-only reconciliation of in-flight writes. After three consecutive terminal failures or skips, inspect history and reset controls before reenabling them. **Run now** shares the daily generation slot and can catch up after 17:00. The scheduler coalesces missed days and uses saved checkpoints.

Research and script critique verify source evidence. Visual Director and Cloudflare or Pillow produce topic-specific images. Kokoro, captions, original music, and FFmpeg produce a 1080 × 1920 MP4 at 30 FPS. Autonomous publishing also checks provenance, duplicate or repetitive material, actual illustration samples, audiovisual QA, metadata claims, audience, and disclosure. A bounded metadata correction and existing graph recovery can fix some failures. The automated checks reduce risk. YouTube policy and rights eligibility still depend on the content and platform.

The Automation page shows the current stages, public slot, YouTube link after verification, retries, safety findings, quota and execution audit. Groq is the default text provider and Gemini the fallback. Gemini also reviews a small labeled contact sheet for autonomous releases. Cloudflare retains a 9,000-Neuron UTC daily limit. Stock media and local MFLUX are off by default. The paid-services budget is ₹0.

Use the [EpochByte activation and recovery runbook](docs/deployment.md#activate-epochbyte-autonomous-publishing) to verify the existing OAuth grant, review a direct public draft and operate the daily schedule.

## Verification

Run the tests from `backend/`.

```sh
uv run pytest -q
uv run alembic check
```

The test suite creates its own temporary SQLite databases. Run `alembic upgrade head` against the configured database before running `alembic check`.

Run the paired offline evaluation from `backend/` after installing the media extra and local media tools.

```sh
uv run --locked --extra media python -m evaluation
uv run --locked --extra media python -m evaluation --local-benchmark
uv run --locked python -m compileall -q app autotube evaluation migrations tests
```

## Environment variables

Put local overrides in the ignored root `.env` or inject them at process start. The [example environment](.env.example) lists each name and contains blank secret fields. Preserve the database, checkpoint files and video paths together when overriding their defaults.

| Area | Variables prefixed with `AUTOTUBE_` |
| --- | --- |
| Local access | `ADMIN_TOKEN`, `DASHBOARD_PASSWORD` |
| State and storage | `DATABASE_URL`, `RESEARCH_CHECKPOINT_PATH`, `VIDEO_CHECKPOINT_PATH`, `YOUTUBE_CHECKPOINT_PATH`, `VIDEO_OUTPUT_DIR` |
| Research providers | `LLM_PRIMARY_PROVIDER`, `LLM_FALLBACK_PROVIDER`, `GROQ_API_KEY`, `GROQ_FREE_TIER_CONFIRMED`, `GEMINI_API_KEY`, `GEMINI_FREE_TIER_CONFIRMED` |
| Images and catalogs | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_WORKERS_FREE_CONFIRMED`, `CLOUDFLARE_USAGE_PATH`, `STOCK_MEDIA_ENABLED`, `OPENVERSE_ENABLED`, `MEDIA_USER_AGENT`, `PEXELS_API_KEY`, `PIXABAY_API_KEY` |
| Local media | `FFMPEG`, `FFPROBE`, `KOKORO_MODEL_PATH`, `KOKORO_VOICES_PATH`, `EDGE_TTS_TERMS_CONFIRMED`, `EDGE_TTS_VOICE` |
| YouTube OAuth and transfer | `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_TOKEN_KEY`, `YOUTUBE_REDIRECT_URI`, `YOUTUBE_CHANNEL_ID`, `YOUTUBE_UPLOADS_ENABLED`, `YOUTUBE_NONPRIVATE_ENABLED` |
| Local operations | `AUTOMATION_POLL_SECONDS`, `MINIMUM_FREE_DISK_MIB`, `TEMPORARY_ARTIFACT_RETENTION_DAYS`, `LOG_DIR`, `LOG_MAX_BYTES`, `LOG_BACKUPS` |

## Cost and quota management

Keep each provider on its confirmed free tier. Set a finite `daily_api_request_limit` in channel settings before live production. LLM and other budgeted calls reserve space in the shared UTC request counter before sending. Cloudflare uses a separate UTC ledger that reserves Neurons and enforces a 9,000-Neuron ceiling, one funded production, and four extra image attempts per production. Keep the ledger across runs on the same account. Local Kokoro and FFmpeg require disk and CPU. See the [measurement and cost estimate](docs/evaluation.md#performance-and-cost).

## Evaluation results

On the controlled lunar fixture, the fixed workflow and LangGraph both passed the clean script and video. LangGraph repaired the unsupported hook and recovered the interrupted render, while the fixed workflow stopped at each failed gate. The correction used two additional model calls in the fixture. Both arms used the same five image responses in each media test. An offline local benchmark produced a QA-passed 30.633-second Short with Kokoro and FFmpeg. See the [paired results and failure matrix](docs/evaluation.md) and the [final validation report](PROJECT_STATUS.md#phase-8--evaluation-and-final-validation).

## Known limitations and future work

- Current live research uses NASA RSS snapshots and summary text. Additional independent sources and human fact review would strengthen coverage.
- Visual QA checks encoding and playback. Semantic visual quality still needs an editor. Automatic retries address operational failures, and editorial improvements can use a new visual render.
- The supported local deployment uses one writer host and one app worker. Dashboard sessions reset on restart. macOS login-cycle scheduling, Docker runtime, PostgreSQL runtime, and cloud deployment remain unverified.
- One previously verified private upload returned real Analytics with zero rows. Public-audience strategy effectiveness and sustained daily live production remain unverified.
- Broader blinded script and visual evaluation, longer reliability trials, and a multi-week analytics cohort are future evaluation work.

[Portfolio materials](docs/portfolio.md) · [Deployment and recovery](docs/deployment.md)
