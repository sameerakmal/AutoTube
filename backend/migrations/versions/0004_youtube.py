"""Persist encrypted OAuth grants, publication reviews, and resumable upload journals."""

import sqlalchemy as sa
from alembic import op

revision = "0004_youtube"
down_revision = "0003_video"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "youtube_connection",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("channel_id", sa.String(64), nullable=False),
        sa.Column("uploads_playlist_id", sa.String(64), nullable=False),
        sa.Column("encrypted_tokens", sa.Text()),
    )
    op.create_table(
        "youtube_oauth_states",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("browser_digest", sa.String(64), nullable=False),
        sa.Column("encrypted_verifier", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_youtube_oauth_states_expires_at", "youtube_oauth_states", ["expires_at"])
    op.create_table(
        "youtube_publications",
        sa.Column("video_id", sa.String(36), sa.ForeignKey("video_productions.id"), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("review_round", sa.Integer(), nullable=False),
        sa.Column("artifact_sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("metadata_draft", sa.JSON(), nullable=False),
        sa.Column("metadata_source", sa.String(16), nullable=False),
        sa.Column("credits", sa.JSON(), nullable=False),
        sa.Column("references", sa.JSON(), nullable=False),
        sa.Column("disclosure", sa.Text(), nullable=False),
        sa.Column("decision", sa.JSON(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "youtube_uploads",
        sa.Column("video_id", sa.String(36), sa.ForeignKey("youtube_publications.video_id"), primary_key=True),
        sa.Column("channel_id", sa.String(64), nullable=False),
        sa.Column("artifact_sha256", sa.String(64), nullable=False),
        sa.Column("marker", sa.String(70), nullable=False, unique=True),
        sa.Column("encrypted_session", sa.Text()),
        sa.Column("acknowledged_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("final_chunk_possible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("confirm_public", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("youtube_video_id", sa.String(32), unique=True),
        sa.Column("actual_visibility", sa.String(16)),
        sa.Column("actual_publish_at", sa.String(48)),
        sa.Column("last_error", sa.String(64)),
        sa.UniqueConstraint("channel_id", "artifact_sha256", name="uq_youtube_upload_channel_artifact"),
    )
    op.create_table(
        "youtube_upload_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("video_id", sa.String(36), sa.ForeignKey("youtube_uploads.video_id"), nullable=False),
        sa.Column("event", sa.String(48), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_youtube_upload_events_video_id", "youtube_upload_events", ["video_id"])


def downgrade() -> None:
    op.drop_index("ix_youtube_upload_events_video_id", table_name="youtube_upload_events")
    op.drop_table("youtube_upload_events")
    op.drop_table("youtube_uploads")
    op.drop_table("youtube_publications")
    op.drop_index("ix_youtube_oauth_states_expires_at", table_name="youtube_oauth_states")
    op.drop_table("youtube_oauth_states")
    op.drop_table("youtube_connection")
