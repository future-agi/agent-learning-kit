import sqlalchemy as sa
from alembic import op

revision = "002"
down_revision = "001"


def upgrade() -> None:
    status_enum = sa.Enum("open", "closed", name="ticket_status")
    with op.batch_alter_table("tickets") as batch_op:
        batch_op.add_column(sa.Column("status", status_enum, nullable=False))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE INDEX IF NOT EXISTS ix_tickets_status ON tickets (status)")
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE TABLE sqlite_shadow (id INTEGER PRIMARY KEY AUTOINCREMENT)")
