"""Store +1 searches, matches and notifications."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "party_searches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("game_id", sa.BigInteger(), sa.ForeignKey("games.app_id"), nullable=False),
        sa.Column("sizes", JSONB, nullable=False),
        sa.Column("description", sa.String(200), nullable=False),
        sa.Column("username", sa.String(64)),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime()),
        sa.Column("reminded", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_party_searches_user_id", "party_searches", ["user_id"])
    op.create_index("uq_party_search_open", "party_searches", ["user_id"], unique=True,
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.create_index("ix_party_search_game_expiry", "party_searches", ["game_id", "expires_at"],
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.create_table(
        "party_pairs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("left_id", sa.Integer(), sa.ForeignKey("party_searches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("right_id", sa.Integer(), sa.ForeignKey("party_searches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("matched_at", sa.DateTime(), nullable=False),
        sa.Column("exchanged_at", sa.DateTime()),
        sa.CheckConstraint("left_id < right_id", name="ck_party_pair_order"),
        sa.UniqueConstraint("left_id", "right_id", name="uq_party_pair_searches"),
    )
    for column in ("left_id", "right_id"):
        op.create_index(f"ix_party_pairs_{column}", "party_pairs", [column])
    op.create_table(
        "party_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("search_id", sa.Integer(), sa.ForeignKey("party_searches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pair_id", sa.Integer(), sa.ForeignKey("party_pairs.id", ondelete="CASCADE")),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("deadline", sa.DateTime()),
        sa.Column("seen_at", sa.DateTime()),
        sa.Column("telegram_at", sa.DateTime()),
        sa.Column("send_after", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_party_notices_search_id", "party_notices", ["search_id"])
    op.create_index("ix_party_notices_pair_id", "party_notices", ["pair_id"])
    op.create_index("ix_party_notice_pending", "party_notices", ["send_after"],
                    postgresql_where=sa.text("telegram_at IS NULL"))


def downgrade():
    for name in ("party_notices", "party_pairs", "party_searches"):
        op.drop_table(name)
