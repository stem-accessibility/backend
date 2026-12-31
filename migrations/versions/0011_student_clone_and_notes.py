"""student cloning provenance and private study notes on shared STEM images

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-31

Adds `cloned_from_id` and `cloned_from_slug` to `flowchart` so a student's cloned copy keeps
provenance back to the shared diagram it came from, and creates `student_notes` for private
per-user notes (whole-diagram or element-anchored) on shared STEM images.
"""
from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def _is_supabase(bind) -> bool:
    if bind.dialect.name != "postgresql":
        return False
    return bool(
        bind.execute(
            sa.text("select 1 from information_schema.schemata where schema_name = 'auth'")
        ).scalar()
    )


def upgrade():
    with op.batch_alter_table("flowchart") as batch:
        batch.add_column(sa.Column("cloned_from_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("cloned_from_slug", sa.String(64), nullable=True))
    op.create_index("ix_flowchart_cloned_from_id", "flowchart", ["cloned_from_id"])

    op.create_table(
        "student_notes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("note_id", sa.String(36), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("flowchart_id", sa.String(36), nullable=False),
        sa.Column("target_key", sa.String(128), nullable=True),
        sa.Column("target_label", sa.String(200), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("note_id", name="uq_student_notes_note_id"),
    )
    op.create_index("ix_student_notes_user_id", "student_notes", ["user_id"])
    op.create_index("ix_student_notes_flowchart_id", "student_notes", ["flowchart_id"])
    op.create_index("ix_student_notes_user_flowchart", "student_notes", ["user_id", "flowchart_id"])

    if _is_supabase(op.get_bind()):
        op.execute("alter table student_notes enable row level security")


def downgrade():
    op.drop_index("ix_student_notes_user_flowchart", table_name="student_notes")
    op.drop_index("ix_student_notes_flowchart_id", table_name="student_notes")
    op.drop_index("ix_student_notes_user_id", table_name="student_notes")
    op.drop_table("student_notes")

    op.drop_index("ix_flowchart_cloned_from_id", table_name="flowchart")
    with op.batch_alter_table("flowchart") as batch:
        batch.drop_column("cloned_from_slug")
        batch.drop_column("cloned_from_id")
