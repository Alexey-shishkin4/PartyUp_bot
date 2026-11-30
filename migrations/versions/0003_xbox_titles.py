"""Store Xbox title history and nullable playtime."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "xbox_titles",
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("game_accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("title_id", sa.BigInteger(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("platforms", JSONB, nullable=False),
        sa.Column("last_played", sa.DateTime()),
        sa.Column("minutes", sa.BigInteger()),
        sa.Column("minutes_retry_at", sa.DateTime()),
        sa.Column("stats_activity", sa.DateTime()),
        sa.CheckConstraint("minutes >= 0", name="ck_xbox_titles_minutes"),
    )


def downgrade():
    op.drop_table("xbox_titles")
