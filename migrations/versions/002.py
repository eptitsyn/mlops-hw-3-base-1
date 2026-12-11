from alembic import op

from app.db import approvals

revision = "002"
down_revision = "001"


def upgrade():
    approvals.create(op.get_bind())
    if op.get_bind().dialect.name == "postgresql":
        op.execute("GRANT SELECT, INSERT ON approvals TO agent_user")
