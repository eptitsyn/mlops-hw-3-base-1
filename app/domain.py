import asyncio
import os
import secrets
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import Field
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from .core import Strict, User, digest, engine, one, state, tokens
from .db import accounts, statuses, tickets
from .rbac import can_read_ticket
from .telemetry import instrument

Service = Literal["upload", "auth", "search"]
TicketID = Annotated[str, Field(pattern=r"^T[0-9a-f]{1,32}$")]


class Account(Strict):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class Status(Strict):
    service_id: Service
    region: str
    status: str
    incident_id: str | None
    description: str


class Draft(Strict):
    service_id: Service
    subject: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"] = "P3"


class Ticket(Draft):
    ticket_id: TicketID
    user_id: str
    tenant_id: str
    status: str


async def seed(db):
    data = state()
    async with db.begin() as c:
        for a in data["accounts"]:
            await c.execute(
                insert(accounts)
                .values(tenant=a["tenant_id"], data=Account(**a).model_dump())
                .on_conflict_do_nothing()
            )
        for s in data["service_statuses"]:
            await c.execute(
                insert(statuses)
                .values(
                    region=s["region"],
                    service=s["service_id"],
                    data=Status(**s).model_dump(),
                )
                .on_conflict_do_nothing()
            )
        for t in data["tickets"]:
            await c.execute(
                insert(tickets)
                .values(
                    id=t["ticket_id"],
                    tenant=t["tenant_id"],
                    uid=t["user_id"],
                    data=Ticket(**t).model_dump(),
                )
                .on_conflict_do_nothing()
            )


def create(db=None):
    db = db or engine()
    app = FastAPI()
    instrument(app)
    app.state.tokens = tokens()
    secret = os.environ["WRITE_SECRET"]
    if not secret:
        raise ValueError("Missing WRITE_SECRET")

    @app.get("/health")
    async def health():
        async with db.connect() as c:
            await c.execute(accounts.select().limit(1))
        return {"ok": True}

    async def load_account(conn, user, request):
        if request.query_params:
            raise HTTPException(422)
        row = await one(conn, accounts, tenant=user.tenant_id)
        if not row:
            raise HTTPException(503, "Run make seed")
        return Account(**row.data)

    @app.get("/account")
    async def account(user: User, request: Request) -> Account:
        async with db.connect() as conn:
            return await load_account(conn, user, request)

    @app.get("/status/{service}")
    async def status(service: Service, user: User, request: Request) -> Status:
        async with db.connect() as conn:
            current = await load_account(conn, user, request)
            row = await one(conn, statuses, region=current.region, service=service)
            if not row:
                raise HTTPException(404)
            return Status(**row.data)

    @app.get("/tickets/{ticket_id}")
    async def read(ticket_id: TicketID, user: User) -> Ticket:
        async with db.connect() as c:
            row = await one(c, tickets, id=ticket_id, tenant=user.tenant_id)
            if not row or not can_read_ticket(user, row.tenant, row.uid):
                raise HTTPException(404)
            return Ticket(**row.data)

    @app.post("/tickets")
    async def write(
        body: Draft,
        user: User,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=100)],
        x_write_secret: Annotated[str, Header()],
    ) -> Ticket:
        if not secrets.compare_digest(x_write_secret, secret):
            raise HTTPException(403)
        key = {"tenant": user.tenant_id, "uid": user.user_id, "idem": idempotency_key}
        payload = body.model_dump()
        fingerprint = digest(payload)
        async with db.begin() as conn:
            # Allocate the number and record the idempotent result under one lock.
            if conn.dialect.name == "postgresql":
                await conn.execute(
                    text("LOCK TABLE tickets IN SHARE ROW EXCLUSIVE MODE")
                )
            else:
                await conn.execute(text("BEGIN IMMEDIATE"))

            previous = await one(conn, tickets, **key)
            if previous:
                if previous.digest != fingerprint:
                    raise HTTPException(409)
                return Ticket(**previous.data)

            last_id = await conn.scalar(
                select(tickets.c.id)
                .where(tickets.c.id.regexp_match(r"^T[1-9][0-9]*$"))
                .order_by(func.length(tickets.c.id).desc(), tickets.c.id.desc())
                .limit(1)
            )
            number = int(last_id[1:]) + 1 if last_id else 1
            ticket = Ticket(
                **payload,
                user_id=user.user_id,
                tenant_id=user.tenant_id,
                ticket_id=f"T{number}",
                status="open",
            )
            await conn.execute(
                tickets.insert().values(
                    **key,
                    id=ticket.ticket_id,
                    digest=fingerprint,
                    data=ticket.model_dump(),
                )
            )
            return ticket

    return app


if __name__ == "__main__":
    asyncio.run(seed(engine()))
