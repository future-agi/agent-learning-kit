import sqlalchemy as sa
from alembic import op

revision = "001"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "notes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), server_default=sa.text("(datetime('now'))")),
    )
    op.execute(
        "CREATE TABLE raw_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT)"
    )
