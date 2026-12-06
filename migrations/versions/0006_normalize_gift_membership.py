"""Use one relational source for current and historical referral gift membership."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    gifts = conn.execute(sa.text("SELECT id, referral_ids, reversed_at FROM referral_gifts"))
    members = []
    active = {}
    for gift_id, raw, reversed_at in gifts:
        for position, referral_id in enumerate(json.loads(raw) if isinstance(raw, str) else raw):
            members.append({"gift_id": gift_id, "referral_id": referral_id, "position": position})
            if reversed_at is None:
                if referral_id in active:
                    raise RuntimeError("Referral belongs to multiple active gifts")
                active[referral_id] = gift_id
    referrals = {
        rid: current
        for rid, current in conn.execute(sa.text("SELECT id, gift_id FROM customer_referrals"))
    }
    if any(member["referral_id"] not in referrals for member in members):
        raise RuntimeError("Gift history references a missing referral")
    previous = {rid: current for rid, current in referrals.items() if current is not None}
    if active != previous:
        raise RuntimeError("Gift membership differs between historical and current records")
    with op.batch_alter_table(
        "customer_referrals", naming_convention={"fk": "fk_%(table_name)s_%(column_0_name)s"}
    ) as batch:
        batch.drop_index("ix_customer_referrals_gift_id")
        constraint = next(
            fk["name"]
            for fk in sa.inspect(conn).get_foreign_keys("customer_referrals")
            if fk["constrained_columns"] == ["gift_id"]
        )
        batch.drop_constraint(constraint or "fk_customer_referrals_gift_id", type_="foreignkey")
        batch.drop_column("gift_id")
    op.drop_column("referral_gifts", "referral_ids")
    table = op.create_table(
        "gift_referrals",
        sa.Column("gift_id", sa.String(36), sa.ForeignKey("referral_gifts.id"), primary_key=True),
        sa.Column(
            "referral_id", sa.String(36), sa.ForeignKey("customer_referrals.id"), primary_key=True
        ),
        sa.Column("position", sa.Integer(), nullable=False),
    )
    op.create_index("ix_gift_referrals_referral_id", "gift_referrals", ["referral_id"])
    if members:
        conn.execute(table.insert(), members)


def downgrade() -> None:
    conn = op.get_bind()
    op.add_column(
        "referral_gifts",
        sa.Column("referral_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    )
    if conn.dialect.name == "sqlite":
        op.execute("""
            ALTER TABLE customer_referrals ADD COLUMN gift_id VARCHAR(36)
            REFERENCES referral_gifts (id)
        """)
    else:
        op.add_column("customer_referrals", sa.Column("gift_id", sa.String(36)))
        op.create_foreign_key(
            "fk_customer_referrals_gift_id",
            "customer_referrals",
            "referral_gifts",
            ["gift_id"],
            ["id"],
        )
    op.create_index("ix_customer_referrals_gift_id", "customer_referrals", ["gift_id"])
    for gift_id, reversed_at in conn.execute(
        sa.text("SELECT id, reversed_at FROM referral_gifts")
    ).all():
        ids = list(
            conn.execute(
                sa.text(
                    "SELECT referral_id FROM gift_referrals WHERE gift_id = :id ORDER BY position"
                ),
                {"id": gift_id},
            ).scalars()
        )
        conn.execute(
            sa.text("UPDATE referral_gifts SET referral_ids = :ids WHERE id = :id"),
            {"ids": json.dumps(ids), "id": gift_id},
        )
        if not reversed_at:
            conn.execute(
                sa.text("""
                UPDATE customer_referrals SET gift_id = :id WHERE id IN (
                    SELECT referral_id FROM gift_referrals WHERE gift_id = :id
                )
            """),
                {"id": gift_id},
            )
    op.drop_table("gift_referrals")
