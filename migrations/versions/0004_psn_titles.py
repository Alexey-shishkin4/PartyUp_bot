"""Store PlayStation title history and nullable playtime."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "psn_titles",
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("game_accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("title_id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("category", sa.String(64)),
        sa.Column("last_played", sa.DateTime()),
        sa.Column("playtime_seconds", sa.BigInteger()),
        sa.CheckConstraint("playtime_seconds >= 0", name="ck_psn_titles_playtime_seconds"),
    )


def downgrade():
    op.drop_table("psn_titles")
