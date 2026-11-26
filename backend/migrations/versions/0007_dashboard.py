"""Store dashboard workflow inputs and revision requests."""

import sqlalchemy as sa
from alembic import op

revision = "0007_dashboard"
down_revision = "0006_analytics_strategy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("manual_topic", sa.String(160)))
    op.add_column("workflow_runs", sa.Column("dashboard_managed", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("workflow_runs", sa.Column("dashboard_error", sa.JSON(none_as_null=True)))
    op.create_table(
        "dashboard_revision_requests",
        sa.Column("video_id", sa.String(36), sa.ForeignKey("youtube_publications.video_id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("note", sa.String(400), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("dashboard_revision_requests")
    op.drop_column("workflow_runs", "dashboard_error")
    op.drop_column("workflow_runs", "dashboard_managed")
    op.drop_column("workflow_runs", "manual_topic")
