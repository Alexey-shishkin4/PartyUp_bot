"""Retain exchanged contacts separately and discard closed party searches."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "party_contacts",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("peer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("username", sa.String(64)),
        sa.Column("exchanged_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_party_contacts_peer_id", "party_contacts", ["peer_id"])
    op.execute("""
        INSERT INTO party_contacts (user_id, peer_id, username, exchanged_at)
        SELECT DISTINCT ON (own.user_id, peer.user_id) own.user_id, peer.user_id, peer.username, pair.exchanged_at
        FROM party_pairs AS pair
        JOIN party_searches AS own ON own.id IN (pair.left_id, pair.right_id)
        JOIN party_searches AS peer ON peer.id IN (pair.left_id, pair.right_id) AND peer.id <> own.id
        WHERE pair.exchanged_at IS NOT NULL
        ORDER BY own.user_id, peer.user_id, pair.exchanged_at DESC, pair.id DESC
    """)
    op.add_column("party_notices", sa.Column("user_id", sa.Integer()))
    op.add_column("party_notices", sa.Column("peer_id", sa.Integer()))
    op.add_column("party_notices", sa.Column("game_id", sa.BigInteger()))
    op.alter_column("party_notices", "search_id", nullable=True)
    op.execute("""
        UPDATE party_notices AS notice SET user_id = search.user_id, game_id = search.game_id
        FROM party_searches AS search WHERE search.id = notice.search_id
    """)
    op.execute("""
        UPDATE party_notices AS notice SET peer_id = peer.user_id
        FROM party_pairs AS pair JOIN party_searches AS peer ON peer.id IN (pair.left_id, pair.right_id)
        WHERE pair.id = notice.pair_id AND peer.id <> notice.search_id
    """)
    op.execute("UPDATE party_notices SET search_id = NULL, pair_id = NULL WHERE kind = 'contact'")
    op.alter_column("party_notices", "user_id", nullable=False)
    op.alter_column("party_notices", "game_id", nullable=False)
    op.create_foreign_key("party_notices_user_id_fkey", "party_notices", "users", ["user_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("party_notices_peer_id_fkey", "party_notices", "users", ["peer_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("party_notices_game_id_fkey", "party_notices", "games", ["game_id"], ["app_id"])
    op.create_index("ix_party_notices_user_id", "party_notices", ["user_id"])
    op.create_index("ix_party_notices_peer_id", "party_notices", ["peer_id"])
    op.execute("DELETE FROM party_searches WHERE closed_at IS NOT NULL OR expires_at <= timezone('UTC', now())")
    op.drop_index("uq_party_search_open", table_name="party_searches")
    op.drop_index("ix_party_search_game_expiry", table_name="party_searches")
    op.drop_column("party_searches", "closed_at")
    op.create_index("uq_party_search_open", "party_searches", ["user_id"], unique=True)
    op.create_index("ix_party_search_game_expiry", "party_searches", ["game_id", "expires_at"])


def downgrade():
    op.drop_index("uq_party_search_open", table_name="party_searches")
    op.drop_index("ix_party_search_game_expiry", table_name="party_searches")
    op.add_column("party_searches", sa.Column("closed_at", sa.DateTime()))
    op.create_index("uq_party_search_open", "party_searches", ["user_id"], unique=True,
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.create_index("ix_party_search_game_expiry", "party_searches", ["game_id", "expires_at"],
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.execute("DELETE FROM party_notices WHERE search_id IS NULL")
    op.alter_column("party_notices", "search_id", nullable=False)
    for column in ("user_id", "peer_id", "game_id"):
        op.drop_column("party_notices", column)
    op.drop_table("party_contacts")
