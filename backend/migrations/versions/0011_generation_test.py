"""Allow a single generation test alongside an existing daily receipt."""

from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision = "0011_generation_test"
down_revision = "0010_daily_public_review"
branch_labels = None
depends_on = None

NAMING = {"uq": "uq_%(table_name)s_%(column_0_name)s"}
SLOTS = "uq_automation_runs_day_generation_test"


def runs_schema(*, generation_test: bool) -> sa.Table:
    columns = [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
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
        sa.Column("error", sa.JSON()),
        sa.Column("resources", sa.JSON()),
        sa.Column("mode", sa.String(24), server_default="semi_autonomous", nullable=False),
        sa.Column("safety", sa.JSON()),
        sa.Column("release_started_at", sa.DateTime(timezone=True)),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("youtube_video_id", sa.String(11)),
        sa.Column("dashboard_public", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("correction", sa.Integer(), server_default="0", nullable=False),
    ]
    if generation_test:
        columns.extend([sa.Column("generation_test", sa.Boolean(), nullable=False, server_default=sa.false()),
                        sa.UniqueConstraint("day", "generation_test", name=SLOTS)])
    else:
        columns.append(sa.UniqueConstraint("day", name="uq_automation_runs_day"))
    return sa.Table("automation_runs", sa.MetaData(), *columns)


@contextmanager
def rebuild_runs(*, generation_test: bool):
    connection = op.get_bind()
    if connection.dialect.name != "sqlite":
        with op.batch_alter_table("automation_runs") as batch:
            yield batch
        return

    if op.get_context().as_sql:
        op.execute("SAVEPOINT rebuild_automation_runs")
        op.execute("PRAGMA defer_foreign_keys = ON")
        with op.batch_alter_table("automation_runs", copy_from=runs_schema(generation_test=generation_test)) as batch:
            yield batch
        op.execute("PRAGMA defer_foreign_keys = OFF")
        op.execute("RELEASE SAVEPOINT rebuild_automation_runs")
        return

    # Audit events reference the runs table. Validate their foreign keys after
    # Alembic replaces the parent table, within the same savepoint.
    with connection.begin_nested():
        connection.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
        try:
            with op.batch_alter_table("automation_runs", naming_convention=NAMING) as batch:
                yield batch
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise RuntimeError("Automation migration would break an existing foreign key.")
        finally:
            connection.exec_driver_sql("PRAGMA defer_foreign_keys = OFF")


def upgrade() -> None:
    with rebuild_runs(generation_test=False) as batch:
        old_constraint = ("uq_automation_runs_day" if op.get_bind().dialect.name == "sqlite"
                          else "automation_runs_day_key")
        batch.drop_constraint(old_constraint, type_="unique")
        batch.add_column(sa.Column("generation_test", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.create_unique_constraint(SLOTS, ["day", "generation_test"])


def downgrade() -> None:
    with rebuild_runs(generation_test=True) as batch:
        batch.drop_constraint(SLOTS, type_="unique")
        batch.drop_column("generation_test")
        constraint = ("uq_automation_runs_day" if op.get_bind().dialect.name == "sqlite"
                      else "automation_runs_day_key")
        batch.create_unique_constraint(constraint, ["day"])
