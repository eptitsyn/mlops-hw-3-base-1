import httpx

from app import agent
from app.core import one
from app.db import accounts


def auth(name):
    return {"Authorization": "Bearer test-" + name}


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    )


async def test_boundary(stack):
    db, transport = stack

    def new():
        return client(agent.create(db, transport))

    async with httpx.AsyncClient(transport=transport, base_url="http://domain") as d:
        assert (
            await d.get("/account?tenant_id=borealis", headers=auth("alice"))
        ).status_code == 422
        assert (await d.get("/account")).status_code == 401
    body = {"conversation": "a", "text": "Тариф?", "idempotency_key": "k"}
    async with new() as api:
        for name, plan in [("alice", "Team"), ("boris", "Business")]:
            result = await api.post("/v1/chat", headers=auth(name), json=body)
            assert plan in result.text and "completed" in result.text, result.text
        assert (
            await api.post(
                "/v1/chat",
                headers=auth("alice"),
                json={**body, "tenant_id": "borealis"},
            )
        ).status_code == 422
    await db.dispose()
    async with db.begin() as c:
        a = await one(c, accounts, tenant="aurora")
        await c.execute(
            accounts.update()
            .where(accounts.c.tenant == "aurora")
            .values(data={**a.data, "plan": "New"})
        )
    async with new() as api:
        assert (
            "Team"
            in (await api.post("/v1/chat", headers=auth("alice"), json=body)).text
        )
        body["idempotency_key"] = "next"
        assert (
            "New" in (await api.post("/v1/chat", headers=auth("alice"), json=body)).text
        )
