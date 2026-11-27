# Evaluation and benchmarking

Phase 8 evaluated the checked-in production stages with closed fixtures and reused prior live receipts. The comparisons made zero live model, image generation, or YouTube upload requests. The target is one Short per day with an INR 0 paid-services budget.

## Agentic capabilities

| Capability | Implementation | Evidence and boundary |
| --- | --- | --- |
| Autonomous topic selection | An LLM proposes and scores candidates from feed snapshots. Application filters and ranks them by eligibility, freshness, novelty, and source coverage. | The prior live Mars run selected its topic from two NASA feeds. The paired benchmark fixes the topic for both arms. |
| Research and evidence verification | The evidence task proposes verbatim excerpts. The app checks source IDs and exact text, and the critic reviews claims against citations and contradictions. | Tests reject invented quotes, unknown citations, absent reviews, and unsupported claims. Semantic support is model-assisted. |
| Structured tool calling | The orchestration layer invokes approved RSS, model, media and YouTube adapters through explicit Python contracts. Groq and Gemini return schema-constrained JSON, locally validated with Pydantic. | The application selects and executes the tools. The configured models have no provider-native function or shell execution. |
| Conditional LangGraph routing | Application routes depend on validated evidence, model critique, measured audio, and operational errors. | Weak evidence can expand research. Critic feedback can redirect revising or research. Local media failures have bounded routes. |
| Critic-driven self-correction | The critic scores and labels each segment. The next script call receives rejected script text and issues. | The paired unsupported-hook fixture succeeded only after the graph revised once. A repeated rejection reached the configured cap. |
| Visual planning and refinement | Visual Director plans prompts, motion and transitions. The pipeline validates the shape, retries recoverable provider responses, fills missing shots locally, and can rerender against the same reviewed audio and captions. | The prior Mars export used a live five-shot plan and four operator-directed image refinements. There is no automatic semantic image critic. |
| Persistent workflow state | Typed graph snapshots and SQLite state preserve input settings, intermediate decisions and source evidence. SQL records run indexes, reservations and remote receipts. | Round-trip and checkpoint history tests preserve state across runner recreation. |
| Checkpoint recovery | Runners reopen stable thread IDs. Pending stages and saved assets survive restarts under local locks. | The restart tests reopen actual SQLite checkpoints with remote inputs mocked. |
| Provider fallback | Error classes, cooldowns, quota and availability govern fallback across Groq and Gemini. Image processing can fall back to local art. | Mock provider tests and the historical Mars research ledger record provider switching and preserved usage. |
| Analytics-driven strategy adaptation | Code computes cohort evidence from stored metrics. A model or local fallback proposes hypotheses, and a human-approved direction reaches research, script and visuals. | Synthetic cohorts exercise the feedback loop. The previous private upload returned zero real analytics rows. Audience impact remains unverified. |
| Human-in-the-loop approval | A persisted LangGraph interrupt captures the decision for the current draft revision. Upload separately requires explicit consent, channel binding and server switches. | Tests verify stale approval and changed bytes are rejected. One historical private transfer was verified. |

The LLM makes bounded editorial decisions that affect later steps. Scheduling, locking, retries, quota enforcement, and media encoding are deterministic application behavior.

## Paired comparison

Run from `backend/` with Python and local media dependencies installed per the [README](../README.md#generate-a-video).

```sh
uv run --locked --extra media python -m evaluation
uv run --locked python -m evaluation --research-only
uv run --locked --extra media python -m evaluation --local-benchmark
```

Both arms reuse the production research and video node functions. The fixed workflow executes each stage at most once in a preset order, stopping at a failed gate. The LangGraph arm uses the production topology with an in-memory checkpointer for the paired run. Separate tests cover durable SQLite recovery. The comparison ends at media QA. Publishing, scheduler operation, and analytics are evaluated separately.

The fixture fixes one lunar topic, a two-source snapshot and the same Groq adapter, schema, reasoning configuration and scripted model responses in both arms. HTTP is intercepted by `httpx.MockTransport`. The synthetic token values are fixed per response type. The clean draft is identical in both arms. The unsupported-hook fixture returns an unsupported first draft, then changes the hook when feedback is present. The media comparison starts from the same accepted script in each arm, uses the same five portrait responses and real Kokoro, FFmpeg and QA, and sets a 25-second minimum so the fixture isolates rendering. In the interrupted case the first real FFmpeg render has a 0.5-second subprocess deadline. The ordinary media profile is used for the retry.

The independent claim rubric labels two supported factual clauses and the intentionally unsupported hook. Source coverage counts unique sources cited in the last candidate. Script quality counts a question hook, two distinct scenes, a closing invitation, and an in-range estimated duration. The script critic score is displayed separately because the fixture returns 92 even for the rejected draft. Visual relevance counts expected prompt cues in the planned shot positions using locally constructed response images. A blinded review of live generated pixels would be needed to evaluate semantic visual relevance.

### Research and script results

| Case | Arm | Supported claims in last draft | Sources cited | Script rubric | Script QA | Median wall (5 runs) | Fixture requests / input / output tokens |
| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |
| Clean | Fixed | 2/2 | 2/2 | 4/4 | Pass | 1.42 ms | 4 / 3,300 / 830 |
| Clean | LangGraph | 2/2 | 2/2 | 4/4 | Pass | 4.30 ms | 4 / 3,300 / 830 |
| Unsupported hook | Fixed | 2/3 | 2/2 | 3/4 | Fail | 1.39 ms | 4 / 3,300 / 830 |
| Unsupported hook | LangGraph | 2/2 | 2/2 | 4/4 | Pass | 5.47 ms | 6 / 5,150 / 1,360 |

### Media results

| Case | Arm | Prompt relevance | Video QA | Wall time (1 run) | Fixture image requests / Neurons |
| --- | --- | ---: | --- | ---: | ---: |
| Clean | Fixed | 5/5 | Pass | 26.14 s | 5 / 521.0 |
| Clean | LangGraph | 5/5 | Pass | 20.42 s | 5 / 521.0 |
| FFmpeg timeout | Fixed | 5/5 | No export | 8.72 s | 5 / 521.0 |
| FFmpeg timeout | LangGraph | 5/5 | Pass | 18.47 s | 5 / 521.0 |

In the four case types above, the fixed arm cleared 2/4 final gates and LangGraph cleared 4/4. For the two injected failures, the fixed arm recovered 0/2 and LangGraph 2/2. Both media arms used one fixture Visual Director call with 900 input and 220 output tokens per scenario. The successful outputs measured 27.200 seconds. The fixed arm stopped before video QA in the timeout case.

The estimated API cost is USD 0 in every fixture arm. A hypothetical paid-rate substitution for scripted usage gives USD 0.000993 per clean research run, USD 0.001589 for the revised graph run, and USD 0.005998 per media attempt in the comparison. The rate sources appear below.

The two successes under injected failures describe fixture behavior. They are insufficient for a population-level accuracy, quality, reliability, or speed claim. Relative media timings are single-run measurements. The fixed arm can return faster by stopping early. The comparison was entirely local.

## Failure and recovery matrix

Each result checks that the expected recovery or safe stop occurred.

| Scenario | Expected behavior | Observed behavior | Result and evidence |
| --- | --- | --- | --- |
| LLM provider failure | Fall back or pause if no configured provider is ready | Cooldown skipped the primary, the fallback completed, and the primary became eligible after Retry-After. The prior live evidence run paused after repeated Gemini 503s and read timeouts. | Pass. [Provider regressions](../backend/tests/test_research_providers.py) and [historical live run](../PROJECT_STATUS.md#phase-45--keyless-media-and-publishing-readiness) |
| Invalid structured output | Reject invalid data before it enters state | Invalid topic schema failed at topic selection and recorded usage. The visual planner test also recovered from an invalid Groq plan using Gemini. | Pass. [Research regressions](../backend/tests/test_research_graph.py), [visual regressions](../backend/tests/test_visual_generation.py) |
| Unsupported factual claim | Reject the first script and revise if possible | The green-cheese hook was rejected. LangGraph removed it on the second draft. The fixed workflow surfaced rejection. | Pass. [Paired experiment](#paired-comparison) |
| Critic rejection | Stop after bounded revisions if the draft remains unacceptable | The always-rejecting fixture exhausted its cap and returned `revision_limit`. Contradiction tests also routed back to research. | Pass. [Research regressions](../backend/tests/test_research_graph.py) |
| Cloudflare quota exhaustion | Reserve conservatively and stop sending once blocked | A reopened ledger refused a reservation above the daily allowance and reopened eligibility after UTC reset. A mocked HTTP 429 blocked a second outbound request for the same day. | Pass. [Visual regressions](../backend/tests/test_visual_generation.py) |
| Image generation failure | Reject malformed output, preserve accounting and allow local art | Wrong-size responses produced no generated portrait. The ledger counted the reported Neurons or retained the reservation. When the image path was unavailable, the media stage used five local originals. | Pass. [Visual regressions](../backend/tests/test_visual_generation.py) |
| Interrupted video rendering | Clean up scratch data and retry through the render route | The first FFmpeg subprocess timed out. LangGraph rerendered and passed QA. The fixed arm surfaced the failure and neither left the scratch MP4 behind. | Pass. [Paired experiment](#paired-comparison), [video regressions](../backend/tests/test_video_pipeline.py) |
| Application restart | Resume the saved stage without redoing completed work | New runners reopened saved research and video checkpoints. A restarted scheduler resumed the existing execution and staged a private draft in a mocked-provider test. | Pass. [Video regressions](../backend/tests/test_video_pipeline.py), [automation regressions](../backend/tests/test_automation.py) |
| Duplicate scheduler execution | Reserve one daily slot and allow one active worker | Concurrent schedulers recorded one run and one attempt. A killed lock-holding child released the lock. A repeated manual request reused the slot. | Pass. [Automation regressions](../backend/tests/test_automation.py) |
| Superseded draft approval | Reject stale approval and require review of the replacement | The API returned HTTP 409 for approval of the old revision, kept the replacement pending, and started zero transfers. | Pass. [YouTube regressions](../backend/tests/test_youtube.py) |
| YouTube upload interruption | Resume at the remote offset or reconcile the uncertain final state without a duplicate insert | The mock transfer resumed at 262,144 bytes after reopening the app. Ambiguous completion and full byte acknowledgement without receipt reconciled through the marker with a single insert. | Pass. [YouTube regressions](../backend/tests/test_youtube.py) |

## Performance and cost

| Measurement | Value | Origin |
| --- | --- | --- |
| Earlier live research attempt | 140.31 s network time in a 668.82 s audit window with cooldowns. That attempt paused during evidence collection. | Phase 4.5 request audit, `output/phase-4-5-live/api-requests.jsonl` and checkpoint export `research-evidence-resume.json`. |
| Completed Mars research and script | Groq 26 requests, 38,758 input and 12,928 output tokens. Gemini 21 requests, 9,247 input and 1,303 output tokens. 62,236 reported tokens total. | Phase 4.5 `research-groq-reviewed.json`. Its request audit recorded 248.04 s across 48 model POSTs inside the run’s 2 h 42 m 41 s elapsed window, including one diagnostic outside the workflow ledger. The long window includes pauses, multiple sessions and editorial intervention. The logs lack per-stage tags for isolating live script-only latency. |
| Single Cloudflare smoke request | 7.76 s for a 576 × 1024 image. | Phase 4.6B `cloudflare-smoke.json`. |
| Production portrait stage | 48.53 s for combined Groq planning, Cloudflare calls and local media selection. The log has no isolated per-image latency for this batch. | Phase 4.6B `mars-cloudflare.json`. Visual Director recorded one Groq request and 913 input plus 723 output tokens. |
| Cloudflare image use | 5 initial portraits plus 4 operator-directed refinements, each with 104.2 reported Neurons. 937.8 for the reviewed export. 1,042.0 for that UTC day including the smoke test. | Phase 4.6B `cloudflare-portrait-usage.json`. |
| Earlier full local media stages | 40.63 s summed stages with 8.62 s Kokoro, 10.59 s render and 0.72 s QA. | Phase 4.5 `mars-video.json`, using catalog media and original illustrations. The output measured 35.733 s. |
| Earlier isolated Kokoro and FFmpeg | 6.90 s isolated Kokoro, 7.40 s narration plus retiming in the complete run, 10.32 s FFmpeg for 919 frames, and 0.52 s QA. | Phase 3 Apple Silicon measurement as recorded in [project status](../PROJECT_STATUS.md#phase-3--media-and-video-generation). |
| Local graph benchmark | 23.60 s combined research and media wall time, with 9.58 s Kokoro plus retiming, 12.65 s FFmpeg render, and 0.66 s QA. 30.633 s output. | Phase 8 `python -m evaluation --local-benchmark`, Apple Silicon, Python 3.12.16, FFmpeg 9.1. Research responses were replayed locally. The benchmark times active graph work without scheduler waits or operator review. |
| CPU and memory | 118.82 CPU-seconds during 23.59 s of media, or 5.04 average occupied cores. Python peak RSS 745.5 MiB. Largest terminated child peak RSS 707.9 MiB. | Phase 8, isolated benchmark process, `getrusage` for the application and reaped subprocesses. |
| End-to-end local CLI | 21.59 s from process launch through a QA-passed 30.633 s Short. Kokoro and retiming 7.71 s and rendering 11.66 s. | Phase 8 fresh SQLite workspace, `python -m autotube demo --music`, including persisted research and video checkpoints. Subsequent inspect and resume returned the completed run. |

CPU seconds are summed user and system time for Python and reaped subprocesses. Mean occupied core equivalents can be calculated as CPU seconds divided by wall seconds. Each RSS figure is a separate high-water mark. The figures do not measure a simultaneous process-tree peak. The result describes one Apple Silicon host and fixture.

**Cost estimate per Short.** The fixture runs made zero network generation calls, with USD 0 API cost. The historical live Short is estimated at USD 0 under the operator-confirmed free tiers and available allocations. This estimate excludes electricity and hardware and is based on usage records rather than billing statements. At published paid rates, the observable Mars research, visual plan and image receipts would price at about USD 0.029 using uncached input rates. This illustrative substitution excludes the historical metadata request with unreported token totals and any other unreported usage. The workspace’s paid-services budget stays at INR 0. [Groq GPT-OSS 120B pricing](https://console.groq.com/docs/model/openai/gpt-oss-120b) · [Gemini 3.1 Flash-Lite pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-lite) · [Cloudflare Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/)

The live artifacts named in the table are ignored local evidence. The measured Phase 8 rows and fixture outputs are available in the [checked-in result snapshot](evaluation-results.json). The [completion report](../PROJECT_STATUS.md#phase-8--evaluation-and-final-validation) records application checks and unverified deployments.

## Final application audit

| Area | Checks and observed outcome |
| --- | --- |
| Credentials and server boundaries | Scanned the working tree and reachable Git history for sensitive paths, common credential patterns, and exact matches to current secret values. Examined the scoped dashboard session, bearer-only settings writes, OAuth state and PKCE, encrypted grants and session URLs, and cache and access-log behavior. Invalid Origin headers now receive a controlled 403. |
| Database and checkpoint consistency | Checked fresh migration, schema drift, integrity and foreign-key violations on the existing databases. Enabled application foreign-key enforcement. Exercised JSON checkpoint round trips, recovery with saved IDs, revision binding, and separate checkpoint stores. |
| Concurrent writes and duplicate work | Exercised daily slot contention, host file locks, idempotent dashboard starts, publication revision checks and the upload journal’s unique file reservation. Added regression coverage for the full-acknowledgement reconciliation paths. |
| Errors, cleanup and resources | Exercised provider cooldowns, malformed responses, render timeout and scratch cleanup, and service SIGTERM. Reviewed context-managed provider clients, SQLite sessions, file descriptors and subprocess lifecycle. The RSS and CPU sample describes one offline workload. |
| Quotas and account boundaries | Exercised shared UTC request reservation, the Cloudflare account ledger and 429 persistence, and private-only dashboard transfer authorization. The live configuration stays disabled for daily automation and both upload switches. |
| Dashboard and documentation | Checked the production build with an isolated service and headless Chrome. Verified desktop navigation, mobile menu, session lifecycle and local setup commands. Updated the README, deployment guide and portfolio claims to reflect the measured scope. |

## Phase 9 autonomous release validation

| Boundary | Evidence |
| --- | --- |
| Daily scheduling | A mocked clock crossed 17:00 Asia/Kolkata, recovered the latest missed slot after restart, and exercised same-day catch-up. A second scheduler or Run now reused the reserved day. |
| Safety | Mocked evidence, script critique, visual review, video QA, narration, rendering and image quota failures blocked upload. A metadata-only failure received one correction and another review. An actual local render used Kokoro, FFmpeg and original music and passed at 30.633 seconds, 1080 × 1920, 30 FPS with 14 captions. |
| Release | Mocked YouTube confirmed upload started private, both disclosures survived processing, the exact same ID went public and a follow-up read confirmed it. A lost public update response reconciled on restart with one update and one insert. A missing upload receipt was found using the unique marker. |
| Controls | A processing failure, repeated terminal failures, emergency stop and a consumed public slot prevented unauthorized writes. Browser checks confirmed the schedule default, mode selector, state changes and rejection of activation with the server switches disabled. |
| OAuth | A live refresh and read-only channel check verified EpochByte. The current encrypted grant has upload and read-only scopes. A new grant is required for visibility updates and for Analytics. The Google Cloud project’s production status and public account eligibility still need operator confirmation. |
| Persistence | Both workspace databases passed SQLite integrity and Alembic checks after verified SQLite backups and migration. The previous Mars receipt remained private. Production macOS login, sleep and network behavior still need the device verification in the deployment runbook. |

Automated checks use source snapshots, critic decisions, decoded media and sampled actual illustrations. They cannot certify factual accuracy for every claim, guarantee accessibility or Community Guidelines compliance, replace rights clearance, or predict YouTube enforcement. The no-audience-data and insufficient-cohort states keep editorial suggestions experimental. Only cohort evidence or live metrics actually returned by YouTube enter recommendations.

Run `.venv/bin/pytest -q` from `backend/`, then run `npm --prefix frontend test` from the repository root. The live grant check uses `python -m autotube youtube-publishing-check --refresh` in the EpochByte workspace and performs no video mutation.
