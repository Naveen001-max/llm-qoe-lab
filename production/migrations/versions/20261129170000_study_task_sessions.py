"""Add generic staged task sessions and task asset provenance."""
from alembic import op
import sqlalchemy as sa

revision = "20261129170000"
down_revision = "20261125154441"
branch_labels = None
depends_on = None


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    if "asset_sha256" not in _columns("tasks"):
        op.add_column("tasks", sa.Column("asset_sha256", sa.String(64), nullable=True))
    if "asset_filename" not in _columns("tasks"):
        op.add_column("tasks", sa.Column("asset_filename", sa.String(255), nullable=True))
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "study_task_sessions" not in tables:
        op.create_table(
            "study_task_sessions",
            sa.Column("id", sa.String(40), primary_key=True),
            sa.Column("experiment_id", sa.String(40), sa.ForeignKey("experiments.id", ondelete="CASCADE"), nullable=False),
            sa.Column("assignment_id", sa.String(40), sa.ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("trace_id", sa.String(40), sa.ForeignKey("traces.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("participant_id", sa.String(40), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("task_version", sa.String(40), nullable=False),
            sa.Column("task_source_sha256", sa.String(64), nullable=False),
            sa.Column("active_stage", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(24), nullable=False, server_default="active"),
            sa.Column("transcript", sa.JSON(), nullable=False),
            sa.Column("final_reflection_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_study_task_sessions_experiment_id", "study_task_sessions", ["experiment_id"])
        op.create_index("ix_study_task_sessions_participant_id", "study_task_sessions", ["participant_id"])
        op.create_index("ix_study_task_sessions_status", "study_task_sessions", ["status"])


def downgrade():
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "study_task_sessions" in tables:
        op.drop_index("ix_study_task_sessions_status", table_name="study_task_sessions")
        op.drop_index("ix_study_task_sessions_participant_id", table_name="study_task_sessions")
        op.drop_index("ix_study_task_sessions_experiment_id", table_name="study_task_sessions")
        op.drop_table("study_task_sessions")
    columns = _columns("tasks")
    if "asset_filename" in columns:
        op.drop_column("tasks", "asset_filename")
    if "asset_sha256" in columns:
        op.drop_column("tasks", "asset_sha256")
