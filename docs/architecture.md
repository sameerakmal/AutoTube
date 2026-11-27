# Architecture

AutoTube supports one channel in its first release. The backend owns channel settings and run records. The CLI and API trigger the same workflow services.

## Phase 1 decisions

- **API.** FastAPI exposes versioned routes and uses Pydantic for request and response contracts. The settings endpoints use a local administrator bearer token loaded from the environment or the repository-root `.env`. The liveness and readiness endpoints expose status and require no credentials.
- **Database.** SQLAlchemy owns the schema and Alembic applies changes explicitly before the service starts. The baseline migration seeds the single channel settings row and creates an indexed run table. Settings are stored as a validated JSON document and replaced using a version check to prevent simultaneous writes from silently overwriting each other.
- **Workflow state.** The Pydantic state holds a run ID, settings snapshot, stage, status, retry counts, usage counters, structured errors, and timestamps. The run table supports status queries. LangGraph checkpoints hold resumable state.
- **Configuration.** SQLite is the local default. The schema is written for SQLite and PostgreSQL. PostgreSQL is an optional dependency and the migration SQL compiles for it. A live PostgreSQL database still needs integration verification.

## Phase 2 decisions

- **Research.** The source adapter retrieves configured feeds on a fixed HTTPS allowlist and checks feed size and XML. It keeps source snapshots, timestamps, and URLs. Research starts with the sources linked to the selected candidate and can expand to the full snapshot after a failed evidence check. The model has no tools to fetch links or run commands.
- **Fact-checking.** The graph validates model responses against Pydantic schemas. It checks quoted passages against snapshots and asks a separate critic to assess support segment by segment. Explicit checks cover citation IDs, review coverage, duration, restricted phrases, and verbatim overlap. Source checks and critic scores are inputs to acceptance. Semantic entailment still depends on the critic and human review.
- **Control flow.** LangGraph routes unsupported drafts to revision and contradictions or insufficient evidence to research. The configured retry limit is capped at three revisions across the run. A quota pause leaves the pending graph stage available for resumption.
- **Persistence and limits.** The run table stores progress and selected topics. A separate local SQLite database stores synchronous LangGraph checkpoints. Source snapshots and script versions keep their original evidence references. Each live model request reserves one unit in a durable UTC daily counter before sending. A local filesystem lock prevents overlapping CLI executions using the same checkpoint file.

See the [LangGraph persistence documentation](https://docs.langchain.com/oss/python/langgraph/persistence) and the [Gemini structured-output documentation](https://ai.google.dev/gemini-api/docs/structured-output) for the integration contracts.

## Phase 3 decisions

- **Workflow boundary.** A production run takes a snapshot of an evaluated research result. It has its own LangGraph checkpoint and an indexed database relationship to the research run. The production row stores progress and points to the verified export, while the checkpoint retains scene assets, cues, QA results, and recovery decisions. A shared request counter reserves budget before live media catalog, narration fallback, or model calls. Cached catalog responses and original illustrations remain available when the media request budget is exhausted.
- **Visuals.** The selector searches Commons, NASA for relevant topics, and optional Openverse, Pexels, and Pixabay catalogs. It checks rights evidence per asset, caches catalog responses and validated files, and honors provider cooldowns. Pillow supplies an original interstitial when the scene lacks cleared media. FFmpeg frames stills with pan and zoom, crossfades the scenes, and renders the narration and captions. Source, license, and attribution records accompany the export.
- **Audio and timing.** Kokoro generates individual caption phrases, and the renderer measures their PCM offsets before joining them. A small timing mismatch can be recovered by pitch-preserving retiming with new cue offsets. Larger mismatches route to an evidence-checked script revision when a confirmed live model is configured.
- **Render and QA.** FFmpeg animates scenes and burns timed captions in a fixed vertical profile. FFprobe verifies encoding and duration. A full decode, black-frame detection, audio quantification, and waveform matching run before the candidate is promoted to the final MP4. The graph retains completed work when it can recover a missing input or change the transition strategy.

## Phase 4 decisions

- **OAuth.** The server checks a ten-minute one-time state value bound to a browser cookie, then exchanges the Google code with PKCE. The upload and read-only scopes cover the transfer and private reconciliation. The encrypted grant is tied to the channel ID. The credential vault also encrypts PKCE verifiers and resumable session URLs. Disconnect removes provider credentials and cached receipts while retaining the local duplicate reservation.
- **Review.** LangGraph stores the approval interrupt and operator decision in its own SQLite database. SQL stores the editable metadata and approved revision. Preparing the draft binds it to the verified MP4 hash. Editing an approved draft creates a new review round. Approval resumes the review graph. The operator authorizes upload in a separate API request bound to the revision and connected channel.
- **Transfer.** The SQL upload journal is authoritative for remote side effects. Before sending bytes, the worker verifies the file hash and saves the resumable session. It records possible completion before the final chunk. If the final outcome is uncertain, it checks the session or reconciles against the channel’s upload playlist using the unique marker. The channel-and-file reservation blocks duplicate inserts.
- **Execution.** The API acknowledges uploads as queued and processes them in a local background task. The database preserves the job across restarts. Resuming requires an authorized publish request. The filesystem lock coordinates a single workspace. Database uniqueness protects upload reservation races.

## Phase 4.6B decisions

- Live production uses the Visual Director with Groq and Gemini in that order. Its structured shot plan derives from the evaluated script and cited excerpts. Shared style instructions govern lighting, palette, and framing. Plans are saved before image generation and reused on resume.
- Cloudflare Workers AI generates 720 × 1280 FLUX.2 Klein 4B portraits. The account-scoped SQLite ledger uses a write transaction to reserve estimated Neurons and record each attempt before sending it. Response headers settle the charge. Incomplete requests keep their reservation. The ledger enforces a 9,000-Neuron UTC daily ceiling, one funded Short per day, and four extra attempts per run.
- The pipeline reuses validated, content-keyed portraits, then falls back to original Pillow visuals when a shot is missing. Catalog sourcing requires explicit configuration. FFmpeg fills the frame, times eased camera moves and transitions to the narration cues, and burns the reviewed captions. The visual rerender command preserves the evaluated script and copies the completed narration and captions into a new run.

## Phase 5 decisions

- **Analytics collection.** The operator CLI uses the encrypted YouTube grant and the verified upload receipt. The collector confirms video ownership and privacy via the Data API, then calls the channel's aggregated video-filtered Analytics report. The report's column headers map the nine Google metrics to values. An absent cell stays missing. An HTTP 401 refreshes the token once per request. The OAuth callback supports an optional incremental read-only scope when Google rejects the existing grant. [Channel report matrix](https://developers.google.com/youtube/analytics/channel_reports) · [Reports query](https://developers.google.com/youtube/analytics/reference/reports/query)
- **Storage and recovery.** Migration `0006_analytics_strategy` adds timestamped snapshot history, channel quota cooldowns, strategy drafts and decisions, and an optional strategy input on research runs. Collection shares the publication lock with OAuth connect and disconnect. A 12-hour cache serves recent successful or no-data responses. Bounded backoff handles transport and server failures. The cooldown honors Retry-After and defers daily quota errors until the next Pacific quota day. Snapshot and strategy evidence reads omit data older than 30 days. Collection prunes old snapshots, and OAuth disconnect or invalid grant clears the associated analytics and evidence.
- **Performance analysis.** The local Analytics Agent reads Google statistics with title and production context from SQL and the existing render checkpoint. Comparisons use the first seven Pacific calendar dates plus a four-day delay allowance. Natively reported aggregate retention values avoid averaging averages or assigning retention to a particular point in the video. Pairwise comparisons require at least 100 engaged views per video and three videos per group. An observed retention difference requires separation of the samples by at least five percentage points in average percentage viewed or two seconds in average view duration. Engagement comparisons require no more than a twofold difference in engaged-view exposure across the samples. These are editorial thresholds for descriptive observations. Samples may differ in several production choices at once.
- **Adaptive strategy and approval.** Groq drafts topic, hook, duration, pacing, and style hypotheses with Gemini fallback. Only local editorial context goes into the model prompt. The agent filters duplicates and restrictions, alternates exploration and revisits where possible, matches ideas against qualifying local observations, and attaches the relevant cohort and snapshot references. Confidence uses fixed editorial levels for trials supported by observations and for trials with insufficient evidence. The shared daily request counter, provider cooldowns, and local fallback constrain external usage. A SQL compare-and-set records one operator decision per draft.
- **Production feedback.** A new live research run can copy an approved editorial direction into its immutable inputs. Existing LangGraph checkpoints carry that direction through research, script generation and revision, and video production. Visual Director incorporates the style into both its prompt and visual-plan cache key. Source and duration checks, script critique, render QA, and upload approval continue to gate production. Older runs load with no strategy direction.

## Phase 6 decisions

- **Frontend and API.** React Router exposes nine dashboard pages. TanStack Query polls workflow and publication reads while their screens are open. Recharts plots timestamped YouTube snapshots with missing values left as gaps. Vite proxies the same-origin API in development. FastAPI serves the production assets and dashboard routes from `frontend/dist`. The dashboard uses the same output directories and runner services as the CLI.
- **Operator session.** A distinct server-configured dashboard password exchanges for a random opaque HttpOnly, SameSite=Strict cookie. It has an eight-hour lifetime, is Secure over HTTPS, and is revoked on sign-out. The single local server stores session digests in memory. Cookie-authenticated mutations check the request origin and a custom header. Dashboard sessions cover dashboard and video operations and YouTube status reads. The admin bearer remains the authorization mechanism for general channel settings and YouTube OAuth operations. Protected dashboard and video responses disable caching.
- **Execution and recovery.** Migration `0007_dashboard` stores optional manual topics, dashboard run markers and dispatch errors, and revision-request notes. Dashboard start IDs are idempotent. The workspace lock serializes start admission and a deterministic production ID links a dashboard research run to one primary video. Server background tasks call the existing runners, which continue writing synchronous LangGraph checkpoints and preserving budget reservations. A process restart clears active jobs. Operators can resume eligible runs from durable inputs and checkpoints. Dashboard generation admission is limited to one live research launch per channel-local day, including existing CLI starts visible at admission time.
- **Review and upload.** A review preview identifies the exact current revision and verifies the artifact hash and size before serving range requests. Review decisions use the existing publication lock and checkpoint. A revision request records a rejection and the editorial note. Replacing a video calls the existing supersession guard and requires a distinct, QA-passed render with the same reviewed script. A dashboard cookie can authorize only a private, unscheduled upload, independently of server visibility settings. Approval, channel binding, upload enablement, explicit confirmation, reconciliation and duplicate checks remain server-side.
- **Analytics and strategy.** The API scopes history to verified uploads on the connected channel and the existing snapshot retention period. Collection and provider processing lookup are operator actions, avoiding background provider calls from polling. Strategy approval uses the existing compare-and-set service. Historical strategy cards link to the research inputs that copied the approved direction. Provider configuration and local cooldowns are reported without making billable health probes.

## Phase 7 decisions

- **Schedule and journal.** Migration `0008_automation` adds a singleton schedule and a durable row for each reserved local day. The scheduler thread waits between local DB checks and wakes on operator actions. One workspace admission lock and a unique daily slot coordinate API and background dispatch. The most recent due slot can claim today's capacity after an outage. Prior missed slots are not replayed. Wall times use the first fall-back occurrence and shift forward through a spring DST gap.
- **Production and recovery.** The scheduled execution UUID is the research ID and deterministically identifies the primary production and any strategy draft. The Analytics Agent uses persisted snapshots. Strategy consumes an eligible unused human-approved recommendation or drafts a separate recommendation for review. Topic selection excludes previously completed normalized titles and checks similarity against recent runs. Existing synchronous research, media, and review checkpoints drive retries. Cached visual assets, narration, captions, and verified exports are reused. Local draft metadata lets a finished QA-passed Short reach the Approval Queue after LLM quota runs out. The scheduler has no approval or upload step.
- **Concurrency and quotas.** A host-local advisory media lock covers the scheduled chain, dashboard jobs, and research and video runner entry points. The kernel releases the descriptor on process exit, including FFmpeg's inherited descriptor. A durable running attempt can be reclaimed after interrupted execution within the three-attempt cap. Recovery respects the recorded Retry-After value, exponential backoff, and the next UTC shared-budget reset. The existing Cloudflare ledger keeps its 9,000-Neuron ceiling. Provider-specific circuits and YouTube analytics collection cooldowns retain their existing safeguards. The scheduler does not poll remote APIs for analytics or health.
- **Operations.** SQLite keeps the schedule, history, elapsed and active durations, CPU and peak process RSS counters, and artifact sizes. The managed launcher uses one server worker, rotating local logs, and synchronous migration. SQLite backups capture committed WAL state and can restore into empty paths. Retention only removes expired known scratch files. See [deployment and recovery](deployment.md) for the macOS service, storage layout, and cloud limitations.

## Current system map

```mermaid
flowchart LR
    User["Operator"] --> Browser["React dashboard"]
    Browser --> FastAPI["FastAPI and same-origin session"]
    CLI["CLI"] --> Runners["Research, Video and Publications services"]
    FastAPI --> Runners
    FastAPI --> Schedule["Schedule and durable daily journal"]
    Schedule --> Runners
    Runners --> Runs[("SQLAlchemy / Alembic application DB")]
    Runners --> LangGraph["Research, video and review graphs"]
    LangGraph --> Checkpoints[("Independent SQLite checkpoint stores")]
    LangGraph --> Media["Local Kokoro, Pillow, FFmpeg and artifacts"]
    LangGraph --> Feeds["Approved NASA feeds"]
    LangGraph --> LLM["Groq / Gemini JSON schemas"]
    LangGraph --> Images["Cloudflare Workers AI"]
    Images --- Ledger[("Neuron reservations")]
    Runners --> Gate9["Autonomous publishing safety gate"]
    Gate9 --> YouTube["OAuth, resumable private upload and public readback"]
    Runners --> YouTube
    YouTube --> Analytics["Stored analytics snapshots"]
    Analytics --> Strategy["Descriptive cohorts and strategy hypotheses"]
    Strategy -->|Operator-approved direction| Runners
```

## Agent decision boundaries

```mermaid
flowchart TD
    Start["Channel settings and optional approved strategy"] --> Select["Research model proposes topics"]
    Select --> Filter["Application ranks eligible topics"]
    Filter --> Gather["Evidence model proposes excerpts"]
    Gather --> Verify{"Verbatim evidence check"}
    Verify -->|Insufficient and retry available| Gather
    Verify -->|Exhausted| Failed["Record failure"]
    Verify -->|Pass| Draft["Script model drafts with citations"]
    Draft --> Critic["Critic evaluates claim support"]
    Critic --> Gate{"Evidence and script gate"}
    Gate -->|Evidence contradiction| Gather
    Gate -->|Script rejection| Draft
    Gate -->|Pass| Shots["Visual Director proposes shots"]
    Gate -->|Exhausted| Failed
    Shots --> Media["Cloudflare or local images"]
    Media --> Narrate["Kokoro and timed captions"]
    Narrate -->|Small duration mismatch| Narrate
    Narrate -->|Large mismatch with live model| Draft
    Narrate --> Render["Render candidate"]
    Render --> QA{"Decode, media and sync QA"}
    QA -->|Recoverable issue| Render
    QA -->|Manual or semi-autonomous| Review{"Human review interrupt"}
    QA -->|Fully autonomous| AutoReview{"Publishing safety gate"}
    AutoReview -->|Pass| Private["Private upload, verify processing, then release"]
    AutoReview -->|Fail| Failed
    Review -->|Request revision| Shots
    Review -->|Approve| Consent["Separate explicit upload authorization"]
```

A pause keeps the workflow thread and pending stage. The application DB is authoritative for external side effects, including reservations, approvals and upload receipts. Checkpoint replay restores production inputs and intermediate decisions. File promotion, durable counters, uniqueness constraints and workspace locks cover different failure windows. Keep all database files and the original artifact paths together for recovery. Phase 8 enabled declared foreign keys on every application SQLite connection and routed full upload acknowledgements without a receipt to marker reconciliation.

The elapsed-time scheduler, RSS fetcher, quota reservations, fallback rules, and renderer use fixed application logic. The model determines candidate topics, excerpts, script wording, critique, visual prompts, and optional strategy drafts through typed responses. The domain and recovery details are summarized in the [evaluation](evaluation.md).

## Phase 9 decisions

- **Persistent controls.** Migration `0009_autonomous_publishing` adds operating mode, optional earliest release time, one-time authorization, emergency stop, suspension, safety results and release receipts. The audit table records settings changes, authorization, workflow transitions, attempts, gate outcomes and release verification. The migration disables the inherited schedule and preserves existing run, review and upload rows.
- **Workflow ownership.** The journal freezes the mode at reservation. Manual and semi-autonomous runs still use the human review interrupt. Scheduled public runs require a passing safety result and express approval of the exact MP4 SHA-256 and complete YouTube request for EpochByte.
- **Gate.** The research critic checks cited facts. The publication gate checks evidence snapshots and two references, media provenance, variety, an MP4 digest and duplicate topics, render QA, speech and captions. A text critic evaluates claims, copy, policy risk, originality and audience. A second model examines the actual illustration contact sheet. Uncertain or failed checks block upload. Metadata-only failures allow one correction and another review. Graph-level corrections handle evidence, script and audiovisual faults.
- **Remote state.** One channel-scoped marker and the resumable transfer journal cover interruptions. The mutation lock checks the IST slot and emergency controls before transfer. The final chunk and the public slot reservation are journaled together. The public `videos.insert` requests both content disclosures. Owner readback checks the ID, channel, marker, public visibility, successful processing and disclosures. Ambiguous mutations reserve capacity until reconciliation.
- **Analytics.** Each autonomous day collects cached or eligible snapshots for up to 12 recent verified public uploads. First-week cohorts require at least three eligible videos per group and 100 engaged views per video. Observational evidence can guide an editorial trial, such as narration pacing or metadata presentation. The dashboard can report a publishing window with a qualifying observation. The chosen schedule remains under operator control. Cold-start direction stays in effect when metrics are absent or the samples are insufficient.

```mermaid
flowchart TD
    Timer["Daily scheduler or Run now"] --> Journal["Reserve the local day"]
    Journal --> Analytics["Collect eligible analytics"]
    Analytics --> Strategy["Choose approved or evidence-backed direction"]
    Strategy --> Research["LangGraph topic, research and evidence"]
    Research --> Script["Script and independent critic"]
    Script --> Production["Visual Director, illustrations, narration and captions"]
    Production --> Render["FFmpeg render and QA"]
    Render --> Mode{"Reserved operating mode"}
    Mode -->|Manual or semi-autonomous| Review["Existing human review and upload authorization"]
    Mode -->|Fully autonomous| Gate{"Publishing safety gate"}
    Gate -->|Eligible correction| Gate
    Gate -->|Fail or uncertain| Skip["Record the reason and skip release"]
    Gate -->|Pass| Approval["Review and approve exact Short and YouTube metadata"]
    Approval --> Slot{"17:00 IST slot and emergency controls"}
    Slot -->|Authorized| Release["Resumable public videos.insert"]
    Release --> Readback["Verify public visibility, processing, identity and disclosures"]
    Readback --> Receipt["Save YouTube URL and timestamp"]
    Receipt --> Analytics
```
