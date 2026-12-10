"""Support shared organization invitations and record each recipient's decision."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_35"
down_revision = "20261210_34"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("base_organization_invite",
                  sa.Column("join_mode", sa.String(12), nullable=False, server_default="targeted"))
    op.create_table(
        "base_organization_join_request",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("tenant_id", sa.BigInteger, nullable=False),
        sa.Column("app_id", sa.BigInteger, nullable=False),
        sa.Column("invite_digest", sa.String(64), nullable=False),
        sa.Column("user_id", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("reviewed_at", sa.DateTime),
        sa.Column("reviewer_id", sa.BigInteger),
        sa.UniqueConstraint("invite_digest", "user_id", name="uq_org_join_invite_user"),
    )
    op.create_index("ix_org_join_pending", "base_organization_join_request",
                    ["tenant_id", "app_id", "status", "created_at"])


def downgrade():
    op.drop_index("ix_org_join_pending", table_name="base_organization_join_request")
    op.drop_table("base_organization_join_request")
    op.execute("DELETE FROM base_organization_invite WHERE join_mode <> 'targeted'")
    op.drop_column("base_organization_invite", "join_mode")
