"""Persist autonomous publishing controls, validation and release receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0009_autonomous_publishing"
down_revision = "0008_automation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("automation_settings", sa.Column("mode", sa.String(24), server_default="manual", nullable=False))
    op.add_column("automation_settings", sa.Column("publish_time", sa.String(5)))
    op.add_column("automation_settings", sa.Column("public_enabled", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("automation_settings", sa.Column("emergency_stop", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("automation_settings", sa.Column("authorized_at", sa.DateTime(timezone=True)))
    op.add_column("automation_settings", sa.Column("suspended", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.execute("UPDATE automation_settings SET mode = CASE WHEN enabled THEN 'semi_autonomous' ELSE 'manual' END, enabled = 0")
    op.execute("UPDATE automation_settings SET local_time = '17:00' WHERE effective_at IS NULL AND local_time = '09:00'")
    op.add_column("automation_runs", sa.Column("mode", sa.String(24), server_default="semi_autonomous", nullable=False))
    op.add_column("automation_runs", sa.Column("safety", sa.JSON(none_as_null=True)))
    op.add_column("automation_runs", sa.Column("release_started_at", sa.DateTime(timezone=True)))
    op.add_column("automation_runs", sa.Column("published_at", sa.DateTime(timezone=True)))
    op.add_column("automation_runs", sa.Column("youtube_video_id", sa.String(11)))
    op.create_table(
        "automation_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("automation_runs.id")),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("automation_events")
    for name in ("youtube_video_id", "published_at", "release_started_at", "safety", "mode"):
        op.drop_column("automation_runs", name)
    for name in ("suspended", "authorized_at", "emergency_stop", "public_enabled", "publish_time", "mode"):
        op.drop_column("automation_settings", name)
