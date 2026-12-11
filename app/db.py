from sqlalchemy import JSON, Float, Integer, MetaData, String, Table, UniqueConstraint
from sqlalchemy import Column as C

metadata = MetaData()


def key(name):
    return C(name, String, primary_key=True)


def owner():
    return [key("tenant"), key("uid")]


accounts = Table("accounts", metadata, key("tenant"), C("data", JSON))
statuses = Table("statuses", metadata, key("region"), key("service"), C("data", JSON))
tickets = Table(
    "tickets",
    metadata,
    key("id"),
    C("tenant", String),
    C("uid", String),
    C("idem", String),
    C("digest", String),
    C("data", JSON),
    UniqueConstraint("tenant", "uid", "idem"),
)
requests = Table(
    "requests",
    metadata,
    *owner(),
    key("conversation"),
    key("idem"),
    C("id", String, unique=True),
    C("question", String),
    C("answer", String),
    C("status", String),
    C("started", Float),
    C("config", JSON),
    C("trace", JSON),
    C("proposal", JSON),
)
proposals = Table(
    "proposals",
    metadata,
    *owner(),
    key("conversation"),
    C("id", String, unique=True),
    C("version", Integer),
    C("payload", JSON),
    C("digest", String),
    C("approved", Integer),
)
documents = Table(
    "documents",
    metadata,
    key("doc"),
    C("version", Integer, primary_key=True),
    C("data", JSON),
    C("active", Integer),
)
chunks = Table(
    "chunks",
    metadata,
    key("point"),
    C("doc", String),
    C("version", Integer),
    C("start", Integer),
    C("end", Integer),
    C("idx", Integer),
)
facts = Table(
    "facts",
    metadata,
    *owner(),
    key("name"),
    C("version", Integer),
    C("value", String),
    C("deleted", Float),
    C("changed", Float),
    C("point", String),
)
events = Table(
    "outbox",
    metadata,
    key("point"),
    C("collection", String),
    C("attempts", Integer),
    C("due", Float),
)

approvals = Table(
    "approvals",
    metadata,
    key("id"),
    C("tenant", String),
    C("uid", String),
    C("version", Integer),
    C("payload", JSON),
    C("digest", String),
)
