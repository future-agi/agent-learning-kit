import sqlalchemy as sa
from alembic import op
from app.types import EncryptedBlobType

revision = "001"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "secrets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payload", EncryptedBlobType(), nullable=False),
    )
