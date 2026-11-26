# Architecture

AutoTube supports one channel in its first release. The backend owns channel settings and run records. The workflow will orchestrate generation separately so a future CLI and API can trigger the same logic.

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
- **Audio and timing.** Kokoro generates individual caption phrases, and the renderer measures their PCM offsets before joining them. A small timing mismatch can be recovered by pitch-preserving retiming with new cue offsets. Larger mismatches route to an evidence-checked script revision when live Gemini is configured.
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

## Later module boundaries

| Module | Responsibility |
| --- | --- |
| Analytics | Collect authorized metrics and use available evidence to update strategy. |
| Dashboard | Show progress, approvals, video artifacts, metrics, and settings. |
| Automation | Run the same workflow on a schedule with durable state and artifact storage. |

Source and provider permissions are applied by each adapter. The media and publishing modules will apply their own licensing and approval checks.
