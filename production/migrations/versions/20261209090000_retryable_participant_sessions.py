"""Allow retry attempts without overwriting historical participant records.

Revision ID: 20261209090000_retry_sessions
Revises: 20261203090000_pnet_timer
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209090000_retry_sessions"
down_revision = "20261203090000_pnet_timer"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "assignments",
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
    )
    op.drop_constraint(
        "assignments_task_id_participant_id_key",
        "assignments",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_assignments_task_participant_attempt",
        "assignments",
        ["task_id", "participant_id", "attempt_no"],
    )

    op.add_column(
        "participant_experiment_sessions",
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
    )
    op.drop_constraint(
        "uq_participant_experiment_session",
        "participant_experiment_sessions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_participant_experiment_sessions_attempt",
        "participant_experiment_sessions",
        ["experiment_id", "participant_id", "attempt_no"],
    )


def downgrade():
    bind = op.get_bind()
    duplicate_assignment = bind.execute(sa.text("""
        SELECT 1 FROM assignments
        GROUP BY task_id, participant_id
        HAVING COUNT(*) > 1
        LIMIT 1
    """)).first()
    duplicate_session = bind.execute(sa.text("""
        SELECT 1 FROM participant_experiment_sessions
        GROUP BY experiment_id, participant_id
        HAVING COUNT(*) > 1
        LIMIT 1
    """)).first()
    if duplicate_assignment or duplicate_session:
        raise RuntimeError(
            "Cannot downgrade: retry attempts exist. Preserve the attempt history "
            "and remain on this migration revision."
        )

    op.drop_constraint(
        "uq_assignments_task_participant_attempt",
        "assignments",
        type_="unique",
    )
    op.create_unique_constraint(
        "assignments_task_id_participant_id_key",
        "assignments",
        ["task_id", "participant_id"],
    )
    op.drop_column("assignments", "attempt_no")

    op.drop_constraint(
        "uq_participant_experiment_sessions_attempt",
        "participant_experiment_sessions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_participant_experiment_session",
        "participant_experiment_sessions",
        ["experiment_id", "participant_id"],
    )
    op.drop_column("participant_experiment_sessions", "attempt_no")
