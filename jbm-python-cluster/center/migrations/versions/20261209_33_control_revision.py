"""Version device control policy in the same transaction as its source rows."""
import uuid

from alembic import op
import sqlalchemy as sa

revision = "20261209_33"
down_revision = "20261207_32"
branch_labels = depends_on = None

# Account and client state is also checked live on cache hits.
TABLES = (
    "base_app", "base_api_key", "base_user", "base_account", "base_auth_credential",
    "base_tenant_app", "base_user_org", "base_org", "base_role", "base_role_user",
    "base_authority", "base_authority_role", "base_authority_user", "base_api",
    "base_authority_action",
)


def trigger_name(table, event):
    return "control_rev_" + table.removeprefix("base_") + "_" + event.lower()


def upgrade():
    conn = op.get_bind()
    sqlite = conn.dialect.name == "sqlite"
    revision_table = "base_control_policy_revision"
    inspector = sa.inspect(conn)
    missing = set(TABLES) - set(inspector.get_table_names())
    if missing:
        raise RuntimeError(f"Missing policy sources: {sorted(missing)}")
    # MySQL DDL commits individually. Resume interrupted installations without
    # resetting the generation or accepting an unrelated trigger of the same name.
    if not inspector.has_table(revision_table):
        op.create_table(
            revision_table,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("generation", sa.String(32), nullable=False),
            sa.Column("revision", sa.BigInteger, nullable=False),
        )
    if conn.execute(sa.text("SELECT generation, revision FROM base_control_policy_revision WHERE id=1")).one_or_none() is None:
        conn.execute(sa.text("INSERT INTO base_control_policy_revision VALUES (1,:generation,0)"),
                     {"generation": uuid.uuid4().hex})
    query = ("SELECT name, sql FROM sqlite_master WHERE type='trigger'" if sqlite else
             "SELECT trigger_name, CONCAT('AFTER ',event_manipulation,' ON ',event_object_table,"
             "' FOR EACH ROW ',action_statement) FROM information_schema.triggers WHERE trigger_schema=DATABASE() AND action_timing='AFTER'")
    existing = dict(conn.execute(sa.text(query)).fetchall())
    for table in TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = trigger_name(table, event)
            update = "UPDATE base_control_policy_revision SET revision=revision+1 WHERE id=1"
            body = f"BEGIN {update}; END" if sqlite else update
            definition = f"AFTER {event} ON {table} FOR EACH ROW {body}"
            if name in existing:
                normalize = lambda value: "".join(value.lower().replace("`", "").split())
                if not normalize(existing[name]).endswith(normalize(definition)):
                    raise RuntimeError(f"Unexpected control policy trigger: {name}")
            else:
                op.execute(f"CREATE TRIGGER {name} {definition}")


def downgrade():
    for table in reversed(TABLES):
        for event in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"DROP TRIGGER IF EXISTS {trigger_name(table,event)}")
    op.drop_table("base_control_policy_revision")
