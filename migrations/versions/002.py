"""Create the NimbusDesk schema and grant application roles access."""

import os
import re

from alembic import op

from app.db import metadata

revision = "002"
down_revision = None


def upgrade():
    metadata.create_all(op.get_bind())
    if op.get_bind().dialect.name == "postgresql":
        for role in ("domain", "agent"):
            password = os.environ[role.upper() + "_PASSWORD"]
            if not re.fullmatch("[a-zA-Z0-9_-]{16,}", password):
                raise ValueError("Use URL-safe random DB passwords")
            op.execute(f"CREATE ROLE {role}_user LOGIN PASSWORD '{password}'")
        op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        op.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON accounts, statuses, tickets TO domain_user"
        )
        op.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON requests, proposals, documents, chunks, facts, outbox TO agent_user"
        )
        op.execute("GRANT SELECT, INSERT ON approvals TO agent_user")
