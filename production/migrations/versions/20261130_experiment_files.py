"""Add uploaded experiment instructions and staged-task metadata."""
from alembic import op
import sqlalchemy as sa

revision = "20261130_experiment_files"
down_revision = "20261125154441"
branch_labels = None
depends_on = None

def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}

def upgrade():
    if "experiments" in sa.inspect(op.get_bind()).get_table_names():
        cols = _columns("experiments")
        if "instructions_prompt" not in cols: op.add_column("experiments", sa.Column("instructions_prompt", sa.Text(), nullable=True))
        if "instruction_filename" not in cols: op.add_column("experiments", sa.Column("instruction_filename", sa.String(255), nullable=True))
        if "instruction_sha256" not in cols: op.add_column("experiments", sa.Column("instruction_sha256", sa.String(64), nullable=True))
    if "tasks" in sa.inspect(op.get_bind()).get_table_names():
        cols = _columns("tasks")
        if "asset_filename" not in cols: op.add_column("tasks", sa.Column("asset_filename", sa.String(255), nullable=True))
        if "asset_sha256" not in cols: op.add_column("tasks", sa.Column("asset_sha256", sa.String(64), nullable=True))
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "study_task_sessions" not in tables:
        op.create_table("study_task_sessions",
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
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index("ix_study_task_sessions_experiment_id", "study_task_sessions", ["experiment_id"])
        op.create_index("ix_study_task_sessions_participant_id", "study_task_sessions", ["participant_id"])
        op.create_index("ix_study_task_sessions_status", "study_task_sessions", ["status"])

def downgrade():
    # Intentionally non-destructive: keep uploaded instructions and task provenance.
    pass
