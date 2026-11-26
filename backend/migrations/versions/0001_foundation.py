"""Create channel configuration and workflow run tables."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0001_foundation"
down_revision = None
branch_labels = None
depends_on = None

# Freeze the original defaults for repeatable installs after app defaults change.
INITIAL_SETTINGS = {
    "channel_name": "AutoTube",
    "niche": None,
    "target_audience": "General audience",
    "language": "English",
    "min_duration_seconds": 30,
    "max_duration_seconds": 60,
    "width": 1080,
    "height": 1920,
    "frames_per_second": 30,
    "narration_voice": "af_heart",
    "narration_speed": 1.0,
    "caption_style": "standard",
    "music_preferences": None,
    "daily_video_count": 1,
    "publishing_time": "08:00",
    "timezone": "Asia/Kolkata",
    "visibility": "private",
    "approval_mode": "manual",
    "restricted_topics": [],
    "preferred_sources": [],
    "retry_limit": 3,
    "daily_api_request_limit": None,
    "daily_budget_inr": 0.0,
}


def upgrade() -> None:
    op.create_table(
        "channel_config",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint("id = 1", name="ck_channel_config_singleton"),
        sa.CheckConstraint("version >= 1", name="ck_channel_config_version"),
    )
    # A JSON string literal works with both SQLite and PostgreSQL and supports offline SQL.
    settings = sa.table("channel_config", sa.column("id", sa.Integer()), sa.column("settings"))
    op.execute(
        settings.insert().values(id=1, settings=op.inline_literal(json.dumps(INITIAL_SETTINGS)))
    )

    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_workflow_runs_status_created_at", "workflow_runs", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_workflow_runs_status_created_at", table_name="workflow_runs")
    op.drop_table("workflow_runs")
    op.drop_table("channel_config")
