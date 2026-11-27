from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, timedelta
from fcntl import LOCK_EX, LOCK_NB, flock
from functools import partial
from hashlib import file_digest
from os import fstat
from pathlib import Path
from uuid import UUID

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from langsmith import tracing_context
from pydantic import ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.agents.provider import ModelTask, ResearchProblem, utc_now
from app.agents.routing import build_model, configured_providers
from app.core.config import AppConfig
from app.graph.state import RunStatus
from app.graph.video_state import VideoState
from app.graph.youtube_review import build_review_graph
from app.models.database import (
    DashboardRevisionRequestRow, VideoProductionRow, YouTubePublicationRow, YouTubeUploadEventRow, YouTubeUploadRow,
)
from app.schemas.research import ResearchMode
from app.schemas.settings import Visibility
from app.schemas.youtube import (
    MetadataCopy, MetadataEdit, PublicationStatus, PublicationView, ReviewDecision, UploadEvent, UploadSummary,
    YouTubeMetadata, validate_text,
)
from app.services.publishing_controls import autonomous_run
from app.services.research_runs import record_model_tokens, reserve_model_request
from app.services.video_runs import VideoRunner
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MIN_SCHEDULE_LEAD = timedelta(minutes=5)


@contextmanager
def publication_lock(config: AppConfig) -> Iterator[None]:
    path = config.youtube_checkpoint_path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with Path(f"{path}.lock").open("a", encoding="utf-8") as handle:
        try:
            flock(handle.fileno(), LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise YouTubeProblem("youtube_busy", "A YouTube connection or publishing operation is already active.", 409) from None
        yield


def safe_artifact(config: AppConfig, video_id: UUID, saved_path: str | Path | None) -> Path:
    expected = config.video_output_dir.resolve() / str(video_id) / "autotube.mp4"
    if (
        not saved_path or Path(saved_path).resolve() != expected or expected.resolve() != expected
        or not expected.is_file()
    ):
        raise YouTubeProblem("video_artifact_missing", "The verified MP4 is unavailable in the configured video directory.", 404)
    return expected


def fingerprint(path: Path) -> tuple[str, int]:
    try:
        with path.open("rb") as source:
            size = fstat(source.fileno()).st_size
            if not 0 < size <= MAX_UPLOAD_BYTES:
                raise YouTubeProblem("video_size", "The verified MP4 exceeds AutoTube's supported upload size.", 422)
            return file_digest(source, "sha256").hexdigest(), size
    except OSError:
        raise YouTubeProblem("video_artifact_missing", "The verified MP4 could not be opened.", 404) from None


def compose_description(metadata: YouTubeMetadata, references: list[str], credits: list[str], disclosure: str) -> str:
    parts = [metadata.description]
    if metadata.hashtags:
        parts.append(" ".join(f"#{tag}" for tag in metadata.hashtags))
    if references:
        parts.append("Research references\n" + "\n".join(references))
    if credits:
        parts.append("Media credits\n" + "\n".join(credits))
    parts.append(disclosure)
    text = "\n\n".join(parts)
    try:
        validate_text(text, multiline=True)
    except ValueError:
        raise YouTubeProblem("invalid_description", "The description or a required credit contains unsupported characters.", 422) from None
    if len(text.encode("utf-8")) > 5000:
        raise YouTubeProblem("description_length", "The full description with references and credits exceeds 5,000 UTF-8 bytes.", 422)
    return text


def validate_schedule(metadata: YouTubeMetadata, *, minimum_lead: timedelta = timedelta()) -> None:
    if metadata.publish_at and metadata.publish_at <= utc_now() + minimum_lead:
        raise YouTubeProblem("schedule_expired", "Choose a future publishing time far enough ahead of the upload.")


def require_disclosures(metadata: YouTubeMetadata) -> None:
    if metadata.made_for_kids is None or metadata.contains_synthetic_media is None:
        raise YouTubeProblem("disclosures_required", "Review the audience and altered or synthetic media settings before approval.", 422)


def provenance(video: VideoState) -> tuple[list[str], list[str], str]:
    script = video.inputs.script
    referenced_ids = {entry for segment in script.draft.segments().values() for entry in segment.evidence_ids}
    source_ids = {entry.source_id for entry in script.evidence if entry.evidence_id in referenced_ids}
    references = []
    if video.inputs.mode is ResearchMode.LIVE:
        references = list(dict.fromkeys(
            str(source.url) for source in video.inputs.sources
            if source.source_id in source_ids and source.url.scheme == "https"
            and not source.url.username and not source.url.password
            and not (source.url.host or "").endswith(".example")
        ))
    credit_items = [credit for asset in video.media for credit in (asset.credit, *asset.additional_credits)]
    if video.music:
        credit_items.append(video.music.credit)
    credits: list[str] = []
    for credit in credit_items:
        urls = [str(url) for url in (credit.source_url, credit.creator_url, credit.license_url) if url]
        details = [credit.title, credit.creator, credit.license_name, *urls, credit.modifications]
        entry = " • ".join(detail for detail in details if detail)
        if entry not in credits:
            credits.append(entry)
    disclosure = "Production disclosure • AI-assisted script development and synthetic narration."
    if video.inputs.mode is ResearchMode.OFFLINE:
        disclosure = (
            "Production disclosure • Offline demonstration using fixture research and synthetic narration. "
            "Visuals are for educational use."
        )
    if any(asset.credit.provider == "cloudflare" for asset in video.media):
        disclosure += (
            " Visuals include AI-generated illustrations made with Cloudflare Workers AI and "
            "Black Forest Labs FLUX.2 Klein 4B. Hypothetical scenes are illustrative."
        )
    return references, credits, disclosure


def publication_row(session: Session, video_id: UUID) -> YouTubePublicationRow:
    row = session.get(YouTubePublicationRow, str(video_id))
    if row is None:
        raise YouTubeProblem("publication_missing", "Prepare the video's YouTube metadata first.", 404)
    return row


class Publications:
    def __init__(self, engine: Engine, config: AppConfig, client: httpx.Client):
        self.engine, self.config, self.client = engine, config, client

    def media_path(self, video_id: UUID) -> Path:
        with Session(self.engine) as session:
            video = session.get(VideoProductionRow, str(video_id))
            if video is None or video.status != RunStatus.SUCCEEDED:
                raise YouTubeProblem("video_not_ready", "A completed, verified video is required.", 404)
            return safe_artifact(self.config, video_id, video.video_path)

    def generate(self, video: VideoState, *, allow_model: bool = True, editorial_hint: dict | None = None) -> tuple[YouTubeMetadata, str]:
        if allow_model and video.inputs.mode is ResearchMode.LIVE and configured_providers(self.config):
            model = build_model(
                self.config, self.client, video.inputs.settings.retry_limit,
                partial(reserve_model_request, self.engine, video.run_id, video=True),
                partial(record_model_tokens, self.engine, video.run_id),
            )
            copy, _ = model.generate(ModelTask.METADATA, {
                "topic": video.inputs.title, "language": video.inputs.settings.language,
                "audience": video.inputs.settings.target_audience,
                "script": [segment.narration for segment in video.inputs.script.draft.segments().values()],
                **({"editorial_hint": editorial_hint} if editorial_hint else {}),
            }, MetadataCopy)
            return YouTubeMetadata(**copy.model_dump()), model.provider
        title = " ".join(
            "".join(char for char in video.inputs.title if char not in "<>").split()
        )[:100].strip()
        draft = YouTubeMetadata(
            title=title or "AutoTube Short",
            description=video.inputs.script.draft.hook.narration.replace("<", "").replace(">", ""),
            hashtags=["Shorts"],
        )
        return draft, "template"

    def checkpoint(self, row: YouTubePublicationRow, decision: ReviewDecision | None = None) -> None:
        """Keep replayable approval in LangGraph and project its terminal decision into SQL."""
        configuration = {"configurable": {"thread_id": f"{row.video_id}:{row.review_round}"}}
        with (
            SqliteSaver.from_conn_string(str(self.config.youtube_checkpoint_path.resolve())) as saver,
            tracing_context(enabled=False),
        ):
            graph = build_review_graph().compile(checkpointer=saver)
            snapshot = graph.get_state(configuration)
            if not snapshot.values:
                graph.invoke({"video_id": row.video_id, "review_round": row.review_round}, configuration, durability="sync")
                snapshot = graph.get_state(configuration)
            if decision is not None and snapshot.next:
                graph.invoke(Command(resume=decision.model_dump(mode="json")), configuration, durability="sync")
                snapshot = graph.get_state(configuration)
            saved = snapshot.values.get("decision")
        if saved and row.status == PublicationStatus.AWAITING_APPROVAL:
            accepted = ReviewDecision.model_validate(saved)
            if accepted.revision != row.revision:
                raise YouTubeProblem("approval_stale", "The approval no longer matches the current metadata revision.")
            row.decision = accepted.model_dump(mode="json")
            row.status = PublicationStatus.APPROVED if accepted.approved else PublicationStatus.REJECTED
            row.updated_at = utc_now()

    def prepare(self, video_id: UUID, *, allow_model: bool = True) -> PublicationView:
        with publication_lock(self.config), Session(self.engine) as session:
            if autonomous_run(session, str(video_id)):
                raise YouTubeProblem("autonomous_upload_owned", "Use Automation for this autonomous production.")
            row = session.get(YouTubePublicationRow, str(video_id))
            if row is None:
                path = self.media_path(video_id)
                checksum, size = fingerprint(path)
                try:
                    video = VideoRunner(self.engine, self.config).load(video_id)
                except VideoProblem:
                    raise YouTubeProblem("video_not_ready", "The verified production checkpoint is unavailable.", 404) from None
                if not video.quality or not video.quality.passed:
                    raise YouTubeProblem("video_not_ready", "The production must pass video quality checks.")
                metadata, provider = self.generate(video) if allow_model else self.generate(video, allow_model=False)
                if any(asset.credit.provider == "cloudflare" for asset in video.media):
                    metadata.contains_synthetic_media = True
                references, credits, disclosure = provenance(video)
                compose_description(metadata, references, credits, disclosure)
                row = YouTubePublicationRow(
                    video_id=str(video_id), status=PublicationStatus.AWAITING_APPROVAL.value,
                    revision=1, review_round=1, artifact_sha256=checksum, size_bytes=size,
                    metadata_draft=metadata.model_dump(mode="json"), metadata_source=provider,
                    references=references, credits=credits, disclosure=disclosure,
                )
                session.add(row)
                session.commit()
            if row.status == PublicationStatus.AWAITING_APPROVAL:
                self.checkpoint(row)
                session.commit()
            return self.view(session, row)

    def supersede(
        self, video_id: UUID, replacement_id: UUID, revision: int, *, made_for_kids: bool | None = None,
    ) -> PublicationView:
        with publication_lock(self.config), Session(self.engine) as session:
            if autonomous_run(session, str(video_id)) or autonomous_run(session, str(replacement_id)):
                raise YouTubeProblem("autonomous_upload_owned", "Use Automation for this autonomous production.")
            previous = publication_row(session, video_id)
            if previous.revision != revision:
                raise YouTubeProblem("approval_stale", "Reload the current metadata revision.", 409)
            if previous.status not in {
                PublicationStatus.AWAITING_APPROVAL, PublicationStatus.APPROVED, PublicationStatus.REJECTED,
            } or session.get(YouTubeUploadRow, previous.video_id):
                raise YouTubeProblem("draft_locked", "Only an unreserved draft can be superseded.", 409)
            if session.get(YouTubePublicationRow, str(replacement_id)):
                raise YouTubeProblem("replacement_already_staged", "The replacement video already has a draft.", 409)

            path = self.media_path(replacement_id)
            checksum, size = fingerprint(path)
            runner = VideoRunner(self.engine, self.config)
            try:
                video = runner.load(replacement_id)
                original = runner.load(video_id)
            except VideoProblem:
                raise YouTubeProblem("video_not_ready", "The verified production checkpoint is unavailable.", 404) from None
            if not video.quality or not video.quality.passed or checksum == previous.artifact_sha256:
                raise YouTubeProblem("video_not_ready", "Use a distinct replacement that passed video quality checks.", 422)
            if (
                video.inputs.research_id != original.inputs.research_id
                or video.inputs.script != original.inputs.script
            ):
                raise YouTubeProblem("script_mismatch", "The replacement must preserve the reviewed research and script.", 422)

            _, credits, disclosure = provenance(video)
            generated = any(asset.credit.provider == "cloudflare" for asset in video.media)
            changes = {"visibility": Visibility.PRIVATE, "publish_at": None}
            if generated:
                changes["contains_synthetic_media"] = True
            if made_for_kids is not None:
                changes["made_for_kids"] = made_for_kids
            metadata = YouTubeMetadata.model_validate(previous.metadata_draft | changes)
            compose_description(metadata, previous.references, credits, disclosure)
            row = YouTubePublicationRow(
                video_id=str(replacement_id), status=PublicationStatus.AWAITING_APPROVAL.value,
                revision=previous.revision + 1, review_round=1, artifact_sha256=checksum, size_bytes=size,
                metadata_draft=metadata.model_dump(mode="json"), metadata_source=previous.metadata_source,
                references=list(previous.references), credits=credits, disclosure=disclosure,
            )
            previous.status = PublicationStatus.SUPERSEDED.value
            previous.decision = None
            previous.updated_at = utc_now()
            session.add(row)
            session.commit()
            self.checkpoint(row)
            session.commit()
            return self.view(session, row)

    def edit(self, video_id: UUID, edit: MetadataEdit) -> PublicationView:
        with publication_lock(self.config), Session(self.engine) as session:
            if autonomous_run(session, str(video_id)):
                raise YouTubeProblem("autonomous_upload_owned", "Use Automation for this autonomous production.")
            row = publication_row(session, video_id)
            if row.status == PublicationStatus.AWAITING_APPROVAL:
                self.checkpoint(row)
            upload = session.get(YouTubeUploadRow, row.video_id)
            if row.status not in {
                PublicationStatus.AWAITING_APPROVAL, PublicationStatus.APPROVED,
                PublicationStatus.REJECTED, PublicationStatus.FAILED,
            } or (upload and (upload.encrypted_session or upload.final_chunk_possible or upload.youtube_video_id)):
                raise YouTubeProblem("metadata_locked", "Metadata is locked because an upload has already been reserved.")
            if edit.revision != row.revision:
                raise YouTubeProblem("approval_stale", "Reload the current metadata revision.")
            changes = edit.model_dump(exclude_unset=True, exclude={"revision"})
            try:
                metadata = YouTubeMetadata.model_validate(row.metadata_draft | changes)
            except ValidationError:
                raise YouTubeProblem("invalid_metadata", "Check the title, description, hashtags and publishing settings.", 422) from None
            compose_description(metadata, row.references, row.credits, row.disclosure)
            validate_schedule(metadata)
            updated = metadata.model_dump(mode="json")
            if updated != row.metadata_draft or row.status in {PublicationStatus.REJECTED, PublicationStatus.FAILED}:
                if row.status != PublicationStatus.AWAITING_APPROVAL:
                    row.review_round += 1
                row.status = PublicationStatus.AWAITING_APPROVAL.value
                row.revision += 1
                row.decision = None
                row.metadata_draft = updated
                row.updated_at = utc_now()
                session.commit()
                self.checkpoint(row)
            session.commit()
            return self.view(session, row)

    def decide(
        self, video_id: UUID, decision: ReviewDecision, *, revision_note: str | None = None,
    ) -> PublicationView:
        with publication_lock(self.config), Session(self.engine) as session:
            if autonomous_run(session, str(video_id)):
                raise YouTubeProblem("autonomous_upload_owned", "Use Automation for this autonomous production.")
            row = publication_row(session, video_id)
            if decision.revision != row.revision:
                raise YouTubeProblem("approval_stale", "Reload the current metadata revision.")
            if row.status == PublicationStatus.AWAITING_APPROVAL:
                self.checkpoint(row)
            requested = session.get(DashboardRevisionRequestRow, (row.video_id, row.revision))
            if requested and decision.approved:
                raise YouTubeProblem("revision_requested", "Edit or replace this draft before approving it.")
            if revision_note is not None:
                if decision.approved or (not requested and row.status != PublicationStatus.AWAITING_APPROVAL):
                    raise YouTubeProblem("approval_not_pending", "This video has no pending review.")
                if requested and requested.note != revision_note:
                    raise YouTubeProblem("revision_requested", "A different revision request is already recorded.")
                if requested is None:
                    session.add(DashboardRevisionRequestRow(video_id=row.video_id, revision=row.revision, note=revision_note))
                    # Persist the note before writing the decision to the separate checkpoint database.
                    session.commit()
            if row.decision:
                if row.decision != decision.model_dump(mode="json"):
                    raise YouTubeProblem("approval_decided", "The review already has a different decision.")
            elif row.status == PublicationStatus.AWAITING_APPROVAL:
                if decision.approved:
                    metadata = YouTubeMetadata.model_validate(row.metadata_draft)
                    require_disclosures(metadata)
                    validate_schedule(metadata)
                    if fingerprint(self.media_path(video_id)) != (row.artifact_sha256, row.size_bytes):
                        raise YouTubeProblem("artifact_changed", "The video changed after review preparation.")
                self.checkpoint(row, decision)
            else:
                raise YouTubeProblem("approval_not_pending", "This video has no pending review.")
            session.commit()
            return self.view(session, row)

    def read(self, video_id: UUID) -> PublicationView | None:
        with Session(self.engine) as session:
            row = session.get(YouTubePublicationRow, str(video_id))
            return self.view(session, row) if row else None

    def view(self, session: Session, row: YouTubePublicationRow) -> PublicationView:
        metadata = YouTubeMetadata.model_validate(row.metadata_draft)
        upload = session.get(YouTubeUploadRow, row.video_id)
        metrics = None
        history: list[UploadEvent] = []
        if upload:
            metrics = UploadSummary(
                channel_id=upload.channel_id, acknowledged_bytes=upload.acknowledged_bytes,
                total_bytes=row.size_bytes, youtube_video_id=upload.youtube_video_id,
                actual_visibility=upload.actual_visibility, actual_publish_at=upload.actual_publish_at,
                last_error=upload.last_error,
            )
            entries = list(session.scalars(
                select(YouTubeUploadEventRow).where(YouTubeUploadEventRow.video_id == row.video_id)
                .order_by(YouTubeUploadEventRow.id.desc()).limit(50)
            ))
            history = [UploadEvent(
                event=event.event, details=event.details,
                created_at=event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC),
            ) for event in reversed(entries)]
        return PublicationView(
            video_id=row.video_id, status=row.status, revision=row.revision, metadata=metadata,
            metadata_source=row.metadata_source,
            description_preview=compose_description(metadata, row.references, row.credits, row.disclosure),
            references=row.references, credits=row.credits, disclosure=row.disclosure, upload=metrics, history=history,
        )
