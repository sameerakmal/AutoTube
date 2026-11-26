"""Store daily automation settings and execution history."""

import sqlalchemy as sa
from alembic import op

revision = "0008_automation"
down_revision = "0007_dashboard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "automation_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("local_time", sa.String(5), server_default="09:00", nullable=False),
        sa.Column("timezone", sa.String(64), server_default="Asia/Kolkata", nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("id = 1", name="ck_automation_settings_singleton"),
    )
    op.execute("INSERT INTO automation_settings (id) VALUES (1)")
    op.create_table(
        "automation_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("day", sa.Date(), unique=True, nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("error", sa.JSON(none_as_null=True)),
        sa.Column("resources", sa.JSON(none_as_null=True)),
    )


def downgrade() -> None:
    op.drop_table("automation_runs")
    op.drop_table("automation_settings")
