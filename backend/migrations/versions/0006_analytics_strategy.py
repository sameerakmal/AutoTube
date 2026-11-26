"""Store analytics snapshots and editorial strategy decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0006_analytics_strategy"
down_revision = "0005_llm_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("strategy", sa.JSON(none_as_null=True)))
    op.create_table(
        "youtube_analytics_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("channel_id", sa.String(64), nullable=False),
        sa.Column("video_id", sa.String(36), sa.ForeignKey("youtube_uploads.video_id"), nullable=False),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
    )
    op.create_index("ix_analytics_channel_video_collected", "youtube_analytics_snapshots",
                    ["channel_id", "video_id", "collected_at"])
    op.create_table(
        "youtube_analytics_cooldowns",
        sa.Column("channel_id", sa.String(64), primary_key=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "strategy_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64)),
        sa.Column("recommendations", sa.JSON(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("decision", sa.JSON(none_as_null=True)),
    )


def downgrade() -> None:
    op.drop_table("strategy_runs")
    op.drop_table("youtube_analytics_cooldowns")
    op.drop_index("ix_analytics_channel_video_collected", table_name="youtube_analytics_snapshots")
    op.drop_table("youtube_analytics_snapshots")
    op.drop_column("workflow_runs", "strategy")
