import httpx
from model_fixtures import account_model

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
        return client(agent.create(db, transport, account_model()))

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


async def test_profile_permissions(stack):
    db, transport = stack
    async with client(agent.create(db, transport)) as api:
        assert (await api.get("/v1/me")).status_code == 401
        alice = await api.get("/v1/me", headers={**auth("alice"), "X-Role": "operator"})
        assert alice.json() == {
            "user_id": "alice",
            "tenant_id": "aurora",
            "role": "user",
            "permissions": [],
        }
        olga = await api.get("/v1/me", headers=auth("olga"))
        assert olga.json() == {
            "user_id": "olga",
            "tenant_id": "aurora",
            "role": "operator",
            "permissions": ["knowledge:read:operator", "tickets:read:tenant"],
        }


async def test_fact_list_is_owner_scoped_and_excludes_deleted(stack):
    db, transport = stack
    async with client(agent.create(db, transport)) as api:
        assert (await api.get("/v1/memory")).status_code == 401
        for user, value in (("alice", "Linux"), ("olga", "macOS")):
            response = await api.put(
                "/v1/memory/platform", headers=auth(user), json={"value": value}
            )
            response.raise_for_status()
        assert (await api.get("/v1/memory", headers=auth("alice"))).json() == [
            {"name": "platform", "value": "Linux", "version": 1}
        ]
        (
            await api.delete("/v1/memory/platform", headers=auth("alice"))
        ).raise_for_status()
        assert (await api.get("/v1/memory", headers=auth("alice"))).json() == []
        assert (await api.get("/v1/memory", headers=auth("olga"))).json()[0][
            "value"
        ] == "macOS"


async def test_conversations_restore_separate_histories(stack):
    db, transport = stack
    async with client(agent.create(db, transport, account_model())) as api:
        for conversation, key, question in (
            ("first/chat", "one", "Тариф Alice?"),
            ("second", "one", "Какой у меня тариф?"),
            ("first/chat", "two", "Проверь тариф снова"),
        ):
            result = await api.post(
                "/v1/chat",
                headers=auth("alice"),
                json={
                    "conversation": conversation,
                    "idempotency_key": key,
                    "text": question,
                },
            )
            assert "completed" in result.raise_for_status().text
        listing = (
            (await api.get("/v1/conversations", headers=auth("alice")))
            .raise_for_status()
            .json()
        )
        assert [(chat["conversation"], chat["title"]) for chat in listing] == [
            ("first/chat", "Тариф Alice?"),
            ("second", "Какой у меня тариф?"),
        ]
    async with client(agent.create(db, transport, account_model())) as api:
        params = {"conversation": "first/chat"}
        reply = await api.get(
            "/v1/conversations/history", headers=auth("alice"), params=params
        )
        turns = reply.raise_for_status().json()["turns"]
        assert [turn["question"] for turn in turns] == [
            "Тариф Alice?",
            "Проверь тариф снова",
        ]
        assert all("Team" in turn["answer"] for turn in turns)
        assert (
            await api.get(
                "/v1/conversations/history", headers=auth("olga"), params=params
            )
        ).status_code == 404
        assert (await api.get("/v1/conversations", headers=auth("olga"))).json() == []


async def test_chat_without_provider_does_not_run_tools(stack):
    db, transport = stack
    async with client(agent.create(db, transport)) as api:
        response = await api.post(
            "/v1/chat",
            headers=auth("alice"),
            json={
                "conversation": "offline",
                "idempotency_key": "offline",
                "text": "Тариф?",
            },
        )
        assert "Модель недоступна" in response.raise_for_status().text
        assert "event: tool" not in response.text
