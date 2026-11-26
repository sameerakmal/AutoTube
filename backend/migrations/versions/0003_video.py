"""Persist video production runs and their relationship to evaluated scripts."""

import sqlalchemy as sa
from alembic import op

revision = "0003_video"
down_revision = "0002_research"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "video_productions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("research_run_id", sa.String(36), sa.ForeignKey("workflow_runs.id"), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("input_data", sa.JSON(), nullable=False),
        sa.Column("video_path", sa.Text()),
        sa.Column("last_error", sa.JSON(none_as_null=True)),
        sa.Column("model_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_video_productions_research_run_id", "video_productions", ["research_run_id"])


def downgrade() -> None:
    op.drop_index("ix_video_productions_research_run_id", table_name="video_productions")
    op.drop_table("video_productions")
