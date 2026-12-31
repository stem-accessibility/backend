"""lecture decks: slide text and picture edges, and draft words for a found figure

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-31

lecture_slides gains `text` (the words in the PDF's own text layer, kept so the model can use the whole
slide as context) and `image_boxes_json` (the exact edges of the pictures embedded in the page, so a found
box can be snapped to them). The PDF itself is still never stored. Both are null for slides made before
this and for slides that came from somewhere with no text layer.

lecture_diagrams gains `draft_alt` and `draft_summary`: the alt text and long description the model wrote
for a found figure while it was looking at the whole slide. They are a starting point for the TA, not saved
words, so they live apart from `result_json`.
"""
from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("lecture_slides") as batch:
        batch.add_column(sa.Column("text", sa.Text(), nullable=True))
        batch.add_column(sa.Column("image_boxes_json", sa.Text(), nullable=True))
    with op.batch_alter_table("lecture_diagrams") as batch:
        batch.add_column(sa.Column("draft_alt", sa.Text(), nullable=True))
        batch.add_column(sa.Column("draft_summary", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("lecture_diagrams") as batch:
        batch.drop_column("draft_summary")
        batch.drop_column("draft_alt")
    with op.batch_alter_table("lecture_slides") as batch:
        batch.drop_column("image_boxes_json")
        batch.drop_column("text")
