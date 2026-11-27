# Portfolio materials

## GitHub repository description

Local, checkpointed AI workflow for researching, producing, and publishing evidence-backed YouTube Shorts with LangGraph, Kokoro, FFmpeg, and configurable approval.

## Resume bullets

- Built a LangGraph pipeline that selects source-backed topics, verifies quoted evidence, and revises scripts after segment-level critique, with durable checkpoints and Groq/Gemini fallback.
- Integrated LLM shot planning and Cloudflare image generation with local Kokoro narration and FFmpeg QA. Verified a 1080 × 1920, 35.733-second private YouTube export using five generated shots and 937.8 reported Neurons across initial images and editorial refinements.
- Built a FastAPI and React operator dashboard with revision-bound approval, resumable upload reconciliation, and analytics-backed strategy drafts. Evaluated against a fixed workflow that stopped on an unsupported claim and an interrupted render, while LangGraph recovered both cases.

- Implemented an opt-in autonomous release path with automated editorial and media checks, private processing verification, one release per local day and duplicate protection across interrupted uploads. Validated release and recovery with mocked providers.

## Two-minute interview explanation

**0:00–0:30** — “I built AutoTube to automate the repetitive parts of creating an educational YouTube Short while keeping factual and publishing decisions visible to an editor. It takes a niche and approved sources, proposes an evidence-backed topic, and produces a previewable vertical video with source credits.”

**0:30–1:10** — “The research model proposes topics and quotes. Python verifies the quote against the saved source and checks the citations. A critic grades each script segment. LangGraph can route an unsupported claim back to script generation, or turn a contradiction into another evidence pass. Visual Director plans shots. Kokoro provides local narration, and FFmpeg renders and validates the Short.”

**1:10–1:40** — “SQLite checkpoints preserve decisions and let a run resume. A separate database journal protects daily quota reservations and remote upload side effects. Human approval is tied to a video hash and revision. The optional autonomous path uses channel-specific authorization, automated validation, private processing and a verified public release.”

**1:40–2:00** — “I compared the graph with a fixed workflow using the same source fixture and model responses. Both passed the clean case. The graph repaired the bad hook at the cost of two extra model calls and recovered a stopped FFmpeg render. I verified a prior private upload. Real audience strategy impact remains unmeasured.”

## Five-minute technical demonstration

| Time | On screen | Narration and action |
| --- | --- | --- |
| 0:00–0:45 | Local dashboard and Automation | Show the schedule disabled, both upload switches off, and the one-Short-per-day target. Explain the difference between the time-based scheduler and model-driven decisions. |
| 0:45–1:45 | Terminal and Agent Pipeline | From `backend/`, run `uv run --locked python -m autotube run --dry-run`. Open the resulting research run in the pipeline. Show the fixture evidence, first failed review and revised script. |
| 1:45–2:40 | Video Library and local QA output | Open a pre-rendered local Short from `uv run --locked --extra media python -m autotube demo --music`. Play a few seconds, show timed captions, source credits and the QA report. |
| 2:40–3:35 | Approval Queue | In an isolated demo workspace, prepare a draft for the offline export and preview its current revision. Explain the separate approval and upload steps. Stop with both switches off. |
| 3:35–4:25 | Paired results | Show the fixed and LangGraph rows side by side. Explain the extra calls for script recovery and the render timeout and retry. Point out which quantities are synthetic and which are real elapsed and QA results. |
| 4:25–5:00 | Architecture and Analytics | Explain the SQL and checkpoint boundaries and the privacy of the earlier real upload. Show the missing-data state and how a human-approved strategy can guide a later run. |

Prepare the offline video before the interview so rendering time fits the demonstration. Run the dashboard and fixtures against an isolated migrated workspace.

## Technical interview questions

**Why does AutoTube qualify as agentic AI?** The system delegates bounded editorial choices to models and uses their evaluated outputs to select the next action. It can change a topic choice, revisit evidence, revise a script based on critique, and plan visuals from the resulting script. LangGraph persists that progression. The daily scheduler and media tooling run deterministic operations.

**How do you prevent unsupported claims?** The source adapter takes an allowlisted snapshot. Proposed excerpts must appear verbatim in that snapshot. The script cites evidence IDs and a separate critic checks every segment. Automated checks guard structure, coverage, length and restrictions. Semantic entailment and final publication still need editorial judgment.

**What makes restart and retry safe?** Stable run IDs let the runners read the same checkpoint threads. Host-local locks keep media work serialized, and durable reservations handle daily request use. The upload journal records the remote session and final-chunk risk before bytes are sent. An uncertain result is probed or reconciled using a marker.

**How did you choose the baseline?** Both arms use the same stage implementations, fixture model responses and QA. The sequential baseline gets one pass through each stage. The graph takes feedback and recovery edges. This isolates the effect of routing in the fixture and leaves real model performance for a larger evaluation.

**How are costs controlled?** Confirmed free-tier providers, a durable shared request cap, a separate 9,000-Neuron budget, image caching and local media fallbacks keep the target at INR 0 in paid services. On the measured prior run, the app recorded provider usage and estimated cost under the free-tier assumptions.

**How do analytics influence generation?** A deterministic report compares eligible cohorts using explicit sample and exposure rules. The Strategy Agent drafts hypotheses from that evidence. Only an operator-approved direction can affect future research, pacing and visuals. The verified private upload had no usable audience sample.

**What would you validate next?** I would expand the labelled benchmark across topics and independent sources, run a longer local reliability trial, and measure audience outcomes using comparable public cohorts once the operator authorizes that work.

[Evaluation and methodology](evaluation.md) · [Architecture](architecture.md) · [Validation status](../PROJECT_STATUS.md)
