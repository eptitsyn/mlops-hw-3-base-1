import asyncio
import os
import uuid

import httpx
from fastapi import HTTPException
from opentelemetry import propagate
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert

from .core import Strict, digest, one
from .db import approvals, proposals
from .domain import Draft, Ticket
from .telemetry import stage


class Approval(Strict):
    version: int
    digest: str


async def propose(c, scope, draft):
    prior = (
        (await c.execute(proposals.select().filter_by(**scope).with_for_update()))
        .mappings()
        .one_or_none()
    )
    payload = draft.model_dump()
    data = {
        "id": uuid.uuid4().hex,
        "version": 1,
        "payload": payload,
        "digest": digest(payload),
        "approved": 0,
    }
    if prior:
        if not prior.approved:
            data.update(id=prior.id, version=prior.version + 1)
        await c.execute(update(proposals).filter_by(**scope).values(**data))
    else:
        await c.execute(proposals.insert().values(**scope, **data))
    return {k: v for k, v in data.items() if k != "approved"}


async def api(client, token, path, schema, log, body=None, key=None, *, tool=None):
    headers = {"Authorization": "Bearer " + token}
    if body is not None:
        headers.update(
            {"X-Write-Secret": os.environ["WRITE_SECRET"], "Idempotency-Key": key}
        )
    for attempt in range(3):
        try:
            with stage(
                log,
                "http",
                path=path,
                attempt=attempt,
                tool=tool,
                input_data={"path": path, "payload": body},
            ) as record:
                propagate.inject(headers)
                if body is None:
                    response = await client.get(path, headers=headers)
                else:
                    response = await client.post(path, headers=headers, json=body)
                record["status"] = response.status_code
                if response.status_code == 404:
                    record["result"] = {"error": "Недоступно или не найдено"}
                    return record["result"]
                if response.status_code == 409:
                    raise HTTPException(409)
                response.raise_for_status()
                record["result"] = schema.model_validate(response.json()).model_dump()
                return record["result"]
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code < 500
                and exc.response.status_code != 429
            ):
                raise HTTPException(502) from None
            if attempt == 2:
                raise HTTPException(503) from None
            await asyncio.sleep(0.1 * 2**attempt)


async def confirm(db, client, user, token, pid, approval, log):
    async with db.begin() as c:
        row = (
            (
                await c.execute(
                    proposals.select()
                    .filter_by(id=pid, tenant=user.tenant_id, uid=user.user_id)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            row = await one(
                c, approvals, id=pid, tenant=user.tenant_id, uid=user.user_id
            )
        if not row:
            raise HTTPException(404)
        if (
            row.version != approval.version
            or row.digest != approval.digest
            or digest(row.payload) != row.digest
        ):
            raise HTTPException(409)
        await c.execute(
            insert(approvals)
            .values(
                id=pid,
                tenant=row.tenant,
                uid=row.uid,
                version=row.version,
                payload=row.payload,
                digest=row.digest,
            )
            .on_conflict_do_nothing()
        )
        await c.execute(update(proposals).filter_by(id=pid).values(approved=1))
    return await api(
        client,
        token,
        "/tickets",
        Ticket,
        log,
        Draft(**row.payload).model_dump(),
        f"{pid}-{row.version}",
        tool="create_ticket",
    )
