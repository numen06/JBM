"""Register the Feige Probe public client without replacing operator settings."""
import json

import sqlalchemy as sa
from alembic import op

revision = "20261218_36"
down_revision = "20261210_35"
branch_labels = None
depends_on = None

CLIENT_ID = "iot_platform-98dc2cbb2a528b0e"


def upgrade():
    conn = op.get_bind()
    app = sa.table("base_app", sa.column("app_id"), sa.column("api_key"), sa.column("extend_data"))
    row = conn.execute(
        sa.select(app.c.app_id, app.c.extend_data)
        .where(app.c.api_key == CLIENT_ID).with_for_update()
    ).mappings().one_or_none()
    if not row:
        return
    raw = row["extend_data"]
    data = json.loads(raw) if isinstance(raw, str) and raw else dict(raw or {})
    clients = data.setdefault("oauth", {}).setdefault("terminalClients", {})
    if "probe" in clients:
        return
    clients["probe"] = {"enabled": True, "redirectUris": ["/login/callback"]}
    conn.execute(
        app.update().where(app.c.app_id == row["app_id"], app.c.api_key == CLIENT_ID)
        .values(extend_data=json.dumps(data, ensure_ascii=False))
    )


def downgrade():
    # Leave administrator-managed data intact. Older Auth ignores this suffix.
    pass
