"""per-account reading and download settings for students

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-31

One row per account in `student_preferences`; the settings are JSON text, checked by src/preferences.py.
"""
from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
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
    op.create_table(
        "student_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("data", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_student_preferences_user_id"),
    )
    op.create_index("ix_student_preferences_user_id", "student_preferences", ["user_id"])

    if _is_supabase(op.get_bind()):
        op.execute("alter table student_preferences enable row level security")


def downgrade():
    op.drop_index("ix_student_preferences_user_id", table_name="student_preferences")
    op.drop_table("student_preferences")
