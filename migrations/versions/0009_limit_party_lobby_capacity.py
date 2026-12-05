"""Limit +1 lobbies to five places."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def set_capacity_constraints(limit):
    checks = (
        ("party_lobbies", "ck_party_lobby_capacity", f"capacity BETWEEN 2 AND {limit}"),
        ("party_members", "ck_party_member_seats", f"seats BETWEEN 1 AND {limit}"),
        (
            "party_offers",
            "ck_party_offer_terms",
            f"(source_id IS NULL AND seats IS NOT NULL AND seats BETWEEN 1 AND {limit} AND capacity IS NULL) OR "
            "(source_id IS NOT NULL AND source_id <> target_id AND seats IS NULL "
            f"AND capacity IS NOT NULL AND capacity BETWEEN 2 AND {limit})",
        ),
    )
    for table, name, condition in checks:
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, condition)


def upgrade():
    op.execute("""
        DELETE FROM party_lobbies WHERE id IN (
            SELECT lobby_id FROM party_members GROUP BY lobby_id HAVING SUM(seats) > 5
        )
    """)
    op.execute("UPDATE party_lobbies SET capacity = 5 WHERE capacity > 5")
    op.execute("""
        DELETE FROM party_offers AS offer USING party_lobbies AS lobby
        WHERE offer.target_id = lobby.id
            AND (offer.capacity > 5 OR offer.seats + COALESCE((
                SELECT SUM(member.seats) FROM party_members AS member WHERE member.lobby_id = lobby.id
            ), 0) > lobby.capacity)
    """)
    set_capacity_constraints(5)


def downgrade():
    set_capacity_constraints(64)
