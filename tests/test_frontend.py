from test_boundary import auth, client

from app import agent


async def test_frontend_and_profile(stack):
    db, transport = stack
    async with client(agent.create(db, transport)) as api:
        page = await api.get("/")
        assert page.status_code == 200 and "/assets/chat.js" in page.text
        for path in ("/assets/style.css", "/assets/chat.js"):
            assert (await api.get(path)).status_code == 200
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
    async with client(agent.create(db, transport)) as api:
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
    async with client(agent.create(db, transport)) as api:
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
