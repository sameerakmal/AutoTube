"""Validate the exact artifact and metadata destined for autonomous publication."""

import re
from functools import partial
from io import BytesIO
from typing import Literal
from uuid import UUID

from PIL import Image, ImageDraw, ImageOps, ImageStat
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.analytics import observed_winner
from app.agents.gemini import GeminiModel
from app.agents.provider import ModelTask, ResearchProblem, utc_now
from app.agents.research import duplicate
from app.agents.routing import build_model
from app.models.database import AutomationRunRow, WorkflowRunRow, YouTubePublicationRow, YouTubeUploadRow
from app.schemas.research import ResearchMode
from app.schemas.settings import Visibility
from app.schemas.youtube import PublicationStatus, YouTubeMetadata
from app.services.analytics_reports import performance_report
from app.services.publishing_controls import EPOCHBYTE, active_test_production, audit
from app.services.research_runs import record_model_tokens, reserve_model_request
from app.services.video_runs import VideoRunner
from app.services.youtube_publications import Publications, compose_description, fingerprint, provenance, publication_lock
from app.tools.youtube import YouTubeProblem


class PublishingReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factual: StrictBool
    metadata: StrictBool
    visual_relevance: StrictBool
    community_guidelines: StrictBool
    original_value: StrictBool
    audience: Literal["general", "made_for_kids", "uncertain"]
    issues: list[str] = Field(max_length=12)


class VisualPublishingReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: StrictBool
    issues: list[str] = Field(max_length=12)


def review_images(config, client, video, payload, reserve, record) -> VisualPublishingReview:
    if not config.gemini_api_key or not config.gemini_free_tier_confirmed:
        raise ResearchProblem("visual_review_setup", "Configure a confirmed free-tier Gemini key for illustration review.")
    columns, width, height = 4, 192, 352
    rows = (len(video.media) + columns - 1) // columns
    contact_sheet = Image.new("RGB", (columns * width, rows * height), "#13151b")
    labels = ImageDraw.Draw(contact_sheet)
    for index, asset in enumerate(video.media):
        left, top = index % columns * width, index // columns * height
        with Image.open(asset.path) as image:
            thumbnail = ImageOps.contain(image.convert("RGB"), (width - 8, height - 24))
            contact_sheet.paste(thumbnail, (left + (width - thumbnail.width) // 2, top + 20))
        labels.text((left + 6, top + 4), str(index + 1), fill="white")
    stream = BytesIO()
    contact_sheet.save(stream, format="JPEG", quality=80)
    model = GeminiModel(
        client, config.gemini_api_key, partial(reserve, GeminiModel.name), 1, partial(record, GeminiModel.name),
    )
    result, _ = model.generate(ModelTask.VISUAL_PUBLISHING_REVIEW, payload, VisualPublishingReview,
                               image=stream.getvalue())
    return result


def deterministic_checks(video, references: list[str], artifact_sha: str, session: Session) -> dict[str, bool]:
    inputs = video.inputs
    evaluation = inputs.script.evaluation
    evidence = {entry.evidence_id: entry for entry in inputs.script.evidence}
    sources = {source.source_id: source.text for source in inputs.sources}
    segments = inputs.script.draft.segments()
    cited = [key for segment in segments.values() for key in segment.evidence_ids]
    quality = video.quality
    settings = inputs.settings
    credits = [credit for asset in video.media for credit in (asset.credit, *asset.additional_credits)]
    authorization = active_test_production(session, str(video.run_id), utc_now())
    references_by_digest = {item["sha256"]: item for item in (authorization or {}).get("reference_shots", {}).values()}
    if video.music:
        credits.append(video.music.credit)
    recent = list(session.scalars(select(WorkflowRunRow.selected_topic).where(
        WorkflowRunRow.id != str(inputs.research_id), WorkflowRunRow.research_mode == ResearchMode.LIVE,
        WorkflowRunRow.selected_topic.is_not(None),
    ).order_by(WorkflowRunRow.created_at.desc()).limit(100)))
    visual_hashes = set()
    for asset in video.media:
        try:
            with Image.open(asset.path) as image:
                sample = image.convert("RGB").resize((24, 24))
                if max(ImageStat.Stat(sample).stddev) >= 8:
                    visual_hashes.add(sample.tobytes())
        except (OSError, ValueError):
            continue
    captions = video.narration.cues if video.narration else []
    return {
        "verified_evidence": bool(
            inputs.mode is ResearchMode.LIVE and evaluation and evaluation.passed and not evaluation.issues
            and len(references) >= 2 and cited and all(
                key in evidence and evidence[key].excerpt in sources.get(evidence[key].source_id, "")
                for key in cited
            )
        ),
        "media_provenance": bool(credits and video.music and all(
            (credit.provider in {"original", "cloudflare"} or (
                credit.provider == "esawebb" and credit.asset_id in references_by_digest
                and credit.license_name == "CC BY 4.0" and credit.source_url
                and credit.source_url.scheme == "https" and credit.source_url.host == "esawebb.org"
                and credit.source_url.path.startswith("/images/")
                and str(credit.source_url) == references_by_digest[credit.asset_id]["source_url"]
            )) and credit.license_name and credit.creator
            and (credit.provider != "cloudflare" or credit.source_url)
            for credit in credits
        )),
        "visual_variety": bool(video.media and len(visual_hashes) == len(video.media)
                               and {asset.segment_id for asset in video.media} == set(segments)),
        "video_export": bool(quality and quality.passed and quality.decoded
                             and (quality.width, quality.height, quality.fps) == (1080, 1920, 30)
                             and settings.min_duration_seconds - 0.04 <= quality.duration_seconds
                             <= settings.max_duration_seconds + 0.04),
        "black_frames": bool(quality and quality.longest_black_seconds is not None
                             and quality.longest_black_seconds < 0.45),
        "audio": bool(quality and video.narration and quality.audio_peak_dbfs is not None
                      and quality.audio_peak_dbfs <= -0.12 and quality.audio_rms_dbfs is not None
                      and -30 <= quality.audio_rms_dbfs <= -11 and quality.longest_silence_seconds is not None
                      and quality.longest_silence_seconds <= 1 and quality.max_cue_onset_delay_ms is not None
                      and quality.max_cue_onset_delay_ms <= 50),
        "captions": bool(quality and captions and quality.caption_count == len(captions)
                         and quality.max_caption_delta_ms is not None and quality.max_caption_delta_ms <= 10
                         and all(len(cue.text) <= 80 and
                                 len(cue.text) * video.narration.sample_rate <= 28 * (cue.end_sample - cue.start_sample)
                                 for cue in captions)),
        "duplicate_content": not duplicate(inputs.title, recent) and not session.scalar(
            select(YouTubeUploadRow.video_id).where(
                YouTubeUploadRow.channel_id == EPOCHBYTE, YouTubeUploadRow.artifact_sha256 == artifact_sha,
                YouTubeUploadRow.video_id != str(video.run_id),
            )
        ),
    }


def review_input(video) -> dict:
    return {
        "topic": video.inputs.title, "intended_audience": video.inputs.settings.target_audience,
        "restrictions": video.inputs.settings.restricted_topics,
        "narration": {name: segment.model_dump() for name, segment in video.inputs.script.draft.segments().items()},
        "evidence": [entry.model_dump() for entry in video.inputs.script.evidence],
        "visual_briefs": [{"image": number, "segment": item.segment_id, "brief": item.query}
                          for number, item in enumerate(video.media, 1)],
    }


def copy_is_safe(metadata: YouTubeMetadata) -> bool:
    return not re.search(r"https?://|www\.", metadata.title + "\n" + metadata.description, re.I)


def review_metadata_edit(engine, config, client, video_id: UUID, metadata: YouTubeMetadata) -> None:
    if not copy_is_safe(metadata):
        raise YouTubeProblem("metadata_safety_failed", "Use plain copy. Research links are included in the final description.")
    video = VideoRunner(engine, config).load(video_id)
    model = build_model(config, client, min(1, video.inputs.settings.retry_limit),
                        partial(reserve_model_request, engine, video_id, video=True),
                        partial(record_model_tokens, engine, video_id))
    result, _ = model.generate(ModelTask.PUBLISHING_REVIEW,
                               review_input(video) | {"metadata": metadata.model_dump(mode="json")}, PublishingReview)
    audience = "made_for_kids" if metadata.made_for_kids else "general"
    if result.audience != audience or result.issues or not all(result.model_dump(exclude={"audience", "issues"}).values()):
        raise YouTubeProblem("metadata_safety_failed", "The metadata did not pass the publishing review.")


def review_release(engine, config, client, run_id: UUID, video_id: UUID) -> None:
    publications = Publications(engine, config, client)
    with publication_lock(config), Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        if run.safety and run.safety.get("passed"):
            return
        path = publications.media_path(video_id)
        checksum, size = fingerprint(path)
        video = VideoRunner(engine, config).load(video_id)
        references, credits, disclosure = provenance(video)
        checks = deterministic_checks(video, references, checksum, session)
        session.rollback()
        result = {"passed": False, "checks": checks, "issues": [key for key, passed in checks.items() if not passed]}
        if all(checks.values()):
            reserve = partial(reserve_model_request, engine, video_id, video=True)
            record = partial(record_model_tokens, engine, video_id)
            model = build_model(config, client, min(1, video.inputs.settings.retry_limit), reserve, record)
            report = performance_report(engine, config)
            editorial_hint = {
                dimension: winner for dimension in ("title_style", "description_style")
                if (winner := observed_winner(report, dimension))
            }
            metadata, provider = publications.generate(video, editorial_hint=editorial_hint)
            metadata = metadata.model_copy(update={"visibility": Visibility.PUBLIC, "publish_at": None})
            payload = review_input(video)
            for attempt in range(2):
                copy = metadata.model_dump(mode="json")
                review, _ = model.generate(ModelTask.PUBLISHING_REVIEW, payload | {"metadata": copy}, PublishingReview)
                findings = review.model_dump(exclude={"audience", "issues"})
                findings["metadata"] = findings["metadata"] and copy_is_safe(metadata)
                result = {
                    "passed": all(findings.values()) and review.audience != "uncertain" and not review.issues,
                    "checks": checks | findings | {"audience": review.audience != "uncertain"},
                    "issues": [*review.issues, *(key for key, passed in findings.items() if not passed)],
                    "audience": review.audience, "contains_synthetic_media": True, "review_attempt": attempt + 1,
                    "critic_provider": model.provider, "artifact_sha256": checksum,
                    "analytics_copy_trials": editorial_hint if attempt == 0 else {},
                }
                audit(session, "safety_review", str(run_id), **result)
                session.commit()
                if result["passed"] or attempt or findings["metadata"] or not all(
                    passed for key, passed in findings.items() if key != "metadata"
                ) or review.audience == "uncertain":
                    break
                # One bounded copy correction. The new copy goes through the same critic.
                metadata, provider = publications.generate(video, allow_model=False)
                metadata = metadata.model_copy(update={"visibility": Visibility.PUBLIC, "publish_at": None})
            if result["passed"]:
                visual = review_images(config, client, video, payload, reserve, record)
                result["checks"]["illustration_review"] = visual.passed and not visual.issues
                result["issues"].extend(visual.issues)
                result["passed"] = result["checks"]["illustration_review"]

        run.safety = result
        if result["passed"]:
            metadata = YouTubeMetadata.model_validate(metadata.model_dump() | {
                "made_for_kids": review.audience == "made_for_kids", "contains_synthetic_media": True,
            })
            compose_description(metadata, references, credits, disclosure)
            session.add(YouTubePublicationRow(
                video_id=str(video_id), status=PublicationStatus.AWAITING_APPROVAL.value, revision=1, review_round=1,
                artifact_sha256=checksum, size_bytes=size, metadata_draft=metadata.model_dump(mode="json"),
                metadata_source=provider, references=references, credits=credits, disclosure=disclosure,
            ))
        audit(session, "safety_result", str(run_id), **result)
        session.commit()
        if not result["passed"]:
            raise YouTubeProblem("publishing_safety_failed", "The automated publishing safety gate failed.")
