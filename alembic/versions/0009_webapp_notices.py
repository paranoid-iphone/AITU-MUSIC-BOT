"""Store dismissible Mini App notifications."""

import sqlalchemy as sa
from alembic import op

revision = "0009_webapp_notices"
down_revision = "0008_webapp_concerts"
branch_labels = None
depends_on = None


def upgrade():
    if "webapp_notices" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "webapp_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.String(2000), nullable=False),
        sa.Column("screen", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_webapp_notices_telegram_id", "webapp_notices", ["telegram_id"])


def downgrade():
    op.drop_table("webapp_notices")
