"""Replace disposable +1 searches with multiplayer lobbies."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "party_lobbies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("leader_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("game_id", sa.BigInteger(), sa.ForeignKey("games.app_id"), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False),
        sa.Column("description", sa.String(200), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("reminded", sa.Boolean(), nullable=False),
        sa.CheckConstraint("capacity BETWEEN 2 AND 64", name="ck_party_lobby_capacity"),
    )
    op.create_table(
        "party_members",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("lobby_id", sa.Integer(), sa.ForeignKey("party_lobbies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seats", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(64)),
        sa.Column("discord", sa.String(32)),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("seats BETWEEN 1 AND 64", name="ck_party_member_seats"),
    )
    op.create_table(
        "party_offers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sender_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("party_lobbies.id", ondelete="CASCADE")),
        sa.Column("target_id", sa.Integer(), sa.ForeignKey("party_lobbies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seats", sa.Integer()),
        sa.Column("capacity", sa.Integer()),
        sa.Column("username", sa.String(64)),
        sa.Column("discord", sa.String(32)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("sender_id", "target_id", name="uq_party_offer_sender_target"),
        sa.CheckConstraint(
            "(source_id IS NULL AND seats IS NOT NULL AND seats BETWEEN 1 AND 64 AND capacity IS NULL) OR "
            "(source_id IS NOT NULL AND source_id <> target_id AND seats IS NULL "
            "AND capacity IS NOT NULL AND capacity BETWEEN 2 AND 64)",
            name="ck_party_offer_terms",
        ),
    )
    op.create_table(
        "party_lobby_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("offer_id", sa.Integer(), sa.ForeignKey("party_offers.id", ondelete="CASCADE")),
        sa.Column("reminder_lobby", sa.Integer(), sa.ForeignKey("party_lobbies.id", ondelete="CASCADE")),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("game", sa.String(160), nullable=False),
        sa.Column("lobby_id", sa.Integer()),
        sa.Column("contact_ids", JSONB(), nullable=False),
        sa.Column("seen_at", sa.DateTime()),
        sa.Column("telegram_at", sa.DateTime()),
        sa.Column("send_after", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    for table, columns in (
        ("party_lobbies", ("game_id", "expires_at")),
        ("party_members", ("lobby_id",)),
        ("party_offers", ("sender_id", "source_id", "target_id")),
        ("party_lobby_notices", ("user_id", "offer_id", "reminder_lobby")),
    ):
        for column in columns:
            op.create_index(f"ix_{table}_{column}", table, [column])
    op.create_index("ix_party_lobby_notice_pending", "party_lobby_notices", ["send_after"],
                    postgresql_where=sa.text("telegram_at IS NULL"))
    for table in ("party_notices", "party_contacts", "party_pairs", "party_searches"):
        op.drop_table(table)
    op.execute("DELETE FROM fsm_records WHERE state LIKE 'PartyForm:%'")


def downgrade():
    for table in ("party_lobby_notices", "party_offers", "party_members", "party_lobbies"):
        op.drop_table(table)
    import_module("migrations.versions.0006_party_search").upgrade()
    import_module("migrations.versions.0007_party_contacts").upgrade()
