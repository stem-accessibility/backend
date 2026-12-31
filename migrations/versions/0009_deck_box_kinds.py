"""lecture decks: a box for every kind of figure, which can be skipped

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-30

lecture_diagrams gains `skipped` (the TA set this box aside, or it is decorative), and `what` and
`context` (the model's few words about the figure, and the slide's own words that explain it).
`kind` already exists; it now holds the figure kind (circuit, flowchart, ..., photograph) and
widens to 24 characters.
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("lecture_diagrams") as batch:
        batch.add_column(sa.Column("skipped", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("what", sa.String(200), nullable=True))
        batch.add_column(sa.Column("context", sa.String(300), nullable=True))
        batch.alter_column("kind", existing_type=sa.String(16), type_=sa.String(24), existing_nullable=False)


def downgrade():
    with op.batch_alter_table("lecture_diagrams") as batch:
        batch.alter_column("kind", existing_type=sa.String(24), type_=sa.String(16), existing_nullable=False)
        batch.drop_column("context")
        batch.drop_column("what")
        batch.drop_column("skipped")
