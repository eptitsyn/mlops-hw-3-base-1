import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry.trace import StatusCode
from pydantic import Field
from pydantic_ai.exceptions import UsageLimitExceeded
from sqlalchemy import func, select, text

from .actions import Approval, confirm, propose
from .core import ROOT, Identity, Strict, User, digest, engine, one, settings, tokens
from .db import documents, facts, proposals, requests
from .index import Index, save_fact
from .model import Session, generate, pricing, prompt, provider
from .rbac import Permission, permissions
from .telemetry import safe, stage, tracer

FactName = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


class Profile(Identity):
    permissions: list[Permission]


class Fact(Strict):
    value: str = Field(min_length=1, max_length=512)


class Chat(Strict):
    conversation: str = Field(min_length=1, max_length=100)
    idempotency_key: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=6000)


def event(name, data):
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def owner(user):
    return {"tenant": user.tenant_id, "uid": user.user_id}


def create(db=None, transport=None, model=None, cfg=None, index=None):
    cfg = cfg or settings()
    db = db or engine()
    client = httpx.AsyncClient(
        base_url="http://nimbusdesk:8000", transport=transport, timeout=cfg.timeout
    )
    price = pricing()
    for k in ("INPUT_USD_PER_MILLION", "OUTPUT_USD_PER_MILLION"):
        if price[k] and not 0 <= float(price[k]) < float("inf"):
            raise ValueError("Invalid price")
    index = index or Index(db, cfg)
    model = model or provider(cfg)
    config = dict(
        **cfg.model_dump(),
        prompt_hash=digest(prompt(cfg)),
        actual_model=model.model_name,
    )
    slots = asyncio.Semaphore(cfg.concurrency)
    lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        async with db.begin() as c:
            await c.execute(
                requests.update()
                .where(requests.c.status == "running")
                .values(status="failed")
            )
        worker = asyncio.create_task(index.worker())
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await index.vectors.close()
        await client.aclose()
        await db.dispose()

    app = FastAPI(lifespan=lifespan)
    app.state.tokens = tokens()

    web = ROOT / "app" / "web"
    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/", include_in_schema=False)
    async def frontend():
        return FileResponse(web / "index.html")

    @app.get("/v1/me")
    async def me(user: User) -> Profile:
        return Profile(**user.model_dump(), permissions=sorted(permissions(user)))

    @app.get("/health")
    async def health():
        async with db.connect() as c:
            await c.execute(requests.select().limit(1))
        (await client.get("/health")).raise_for_status()
        if os.getenv("OTEL_ENDPOINT"):
            (await client.get("http://phoenix:6006/healthz")).raise_for_status()
        collections = {
            item.name for item in (await index.vectors.get_collections()).collections
        }
        pending = await index.pending()
        async with db.connect() as c:
            count = await c.scalar(
                select(func.count())
                .select_from(documents)
                .where(documents.c.active == 1)
            )
        ready = bool(count and not pending and {"memory", "knowledge"} <= collections)
        if ready:
            ready = bool((await index.vectors.count("knowledge", exact=True)).count)
        return {
            "config": config,
            "provider_configured": bool(os.getenv("OPENAI_API_KEY")),
            "ready": ready,
            "pending": pending,
            "documents": count,
        }

    @app.get("/v1/memory")
    async def list_memory(user: User):
        async with db.connect() as c:
            rows = await c.execute(
                select(facts.c.name, facts.c.value, facts.c.version)
                .filter_by(**owner(user), deleted=None)
                .order_by(facts.c.name)
            )
            return [dict(row) for row in rows.mappings()]

    @app.get("/v1/conversations")
    async def list_conversations(user: User):
        ordering = (requests.c.started, requests.c.id)
        async with db.connect() as c:
            rows = await c.execute(
                select(
                    requests.c.conversation,
                    func.first_value(func.substr(requests.c.question, 1, 100))
                    .over(partition_by=requests.c.conversation, order_by=ordering)
                    .label("title"),
                    func.max(requests.c.started)
                    .over(partition_by=requests.c.conversation)
                    .label("updated"),
                )
                .filter_by(**owner(user))
                .distinct()
                .order_by(text("updated DESC"), requests.c.conversation)
            )
            return [dict(row) for row in rows.mappings()]

    @app.get("/v1/conversations/history")
    async def conversation_history(
        user: User, conversation: Annotated[str, Query(min_length=1, max_length=100)]
    ):
        scope = dict(**owner(user), conversation=conversation)
        async with db.connect() as c:
            rows = (
                (
                    await c.execute(
                        select(
                            requests.c.question, requests.c.answer, requests.c.status
                        )
                        .filter_by(**scope)
                        .order_by(requests.c.started, requests.c.id)
                    )
                )
                .mappings()
                .all()
            )
            if not rows:
                raise HTTPException(404)
            draft = await one(c, proposals, **scope)
            proposal = (
                {key: draft[key] for key in ("id", "version", "digest", "payload")}
                if draft
                else None
            )
            return {"turns": [dict(row) for row in rows], "proposal": proposal}

    @app.put("/v1/memory/{name}")
    async def remember(name: FactName, body: Fact, user: User):
        return await save_fact(db, user, name, body.value)

    @app.delete("/v1/memory/{name}")
    async def forget(name: FactName, user: User):
        return await save_fact(db, user, name, None)

    @app.post("/v1/proposals/{pid}/confirm")
    async def approve(pid: str, body: Approval, user: User, request: Request):
        with tracer.start_as_current_span(
            "confirm",
            attributes={"openinference.span.kind": "CHAIN"},
            record_exception=False,
            set_status_on_exception=False,
        ):
            async with asyncio.timeout(cfg.deadline):
                return await confirm(
                    db, client, user, request.state.token, pid, body, {}
                )

    @app.get("/v1/requests/{rid}")
    async def inspect_request(rid: str, user: User):
        async with db.connect() as c:
            row = await one(c, requests, id=rid, **owner(user))
            if not row:
                raise HTTPException(404)
            return dict(row)

    @app.post("/v1/chat")
    async def chat(body: Chat, user: User, request: Request):
        start = time.perf_counter()
        scope = dict(**owner(user), conversation=body.conversation)
        key = dict(**scope, idem=body.idempotency_key)
        rid = uuid.uuid4().hex
        async with lock, db.begin() as c:
            if c.dialect.name == "postgresql":
                await c.execute(
                    text("select pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                    {"scope": json.dumps(scope)},
                )
            old = await one(c, requests, **key)
            if old:
                if old.question != body.text:
                    raise HTTPException(409)
                if old.status == "running":
                    return JSONResponse({"id": old.id, "status": "running"}, 202)
                replay = [event("request", old.id)]
                if old.status == "completed":
                    replay.append(event("text", old.answer))
                    if old.proposal:
                        replay.append(event("proposal", old.proposal))
                replay.append(event("terminal", old.status))
                return StreamingResponse(iter(replay), media_type="text/event-stream")
            if await one(c, requests, **scope, status="running"):
                raise HTTPException(409)
            await c.execute(
                requests.insert().values(
                    **key,
                    id=rid,
                    question=body.text,
                    status="running",
                    started=time.time(),
                    config=config,
                )
            )

        async def stream():
            status = "cancelled"
            answer = ""
            proposal = None
            log = {"request_id": rid, "ttft": None, "config": config}
            log["request_digest"] = digest(body.model_dump())
            session = Session(cfg, user, request.state.token, client, index, log)
            with tracer.start_as_current_span(
                "chat",
                attributes={
                    "openinference.span.kind": "AGENT",
                    "nimbusdesk.request_id": rid,
                    "nimbusdesk.config": cfg.name,
                    "input.value": safe(body.text),
                },
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                log["trace_id"] = format(span.get_span_context().trace_id, "032x")
                try:
                    yield event("request", rid)
                    async with (
                        asyncio.timeout_at(
                            asyncio.get_running_loop().time()
                            + cfg.deadline
                            - (time.perf_counter() - start)
                        ),
                        slots,
                    ):
                        with stage(
                            log,
                            "history",
                            input_data={"conversation": body.conversation},
                        ) as history_span:
                            async with db.connect() as c:
                                changed = (
                                    await c.scalar(
                                        select(func.max(facts.c.changed)).filter_by(
                                            **owner(user)
                                        )
                                    )
                                    or 0
                                )
                                rows = (
                                    await c.execute(
                                        select(requests)
                                        .filter_by(**scope, status="completed")
                                        .where(requests.c.started > changed)
                                        .order_by(requests.c.started.desc())
                                        .limit(6)
                                    )
                                ).mappings()
                                history = []
                                for row in rows:
                                    pair = [row.question, row.answer]
                                    if (
                                        len(
                                            json.dumps(
                                                [pair, *history], ensure_ascii=False
                                            ).encode()
                                        )
                                        > cfg.context // 6
                                    ):
                                        break
                                    history.insert(0, pair)
                                prior = await one(c, proposals, **scope, approved=0)
                            history_span["result"] = [
                                {"question": question, "answer": reply}
                                for question, reply in history
                            ]
                        with stage(
                            log, "memory", input_data={"query": body.text}
                        ) as memory_span:
                            memory = await index.search(user, body.text, log, True)
                            memory_span["result"] = memory
                        context = {
                            "question": body.text,
                            "history": history,
                            "memory": memory,
                            "draft": prior.payload if prior else None,
                        }
                        with stage(
                            log, "stream", input_data={"request_id": rid}
                        ) as stream_span:
                            try:
                                async for name, value in generate(
                                    session, model, context
                                ):
                                    if name == "text":
                                        if value.strip() and log["ttft"] is None:
                                            log["ttft"] = time.perf_counter() - start
                                        answer += value
                                    yield event(name, value)
                            finally:
                                stream_span["result"] = {
                                    "text": answer,
                                    "ttft_seconds": log["ttft"],
                                    "tool_calls": log.get("tools", []),
                                }
                        status = "completed" if answer.strip() else "failed"
                except UsageLimitExceeded:
                    status = "limit_exceeded"
                except Exception as exc:  # noqa: BLE001 - finalize SSE without exposing provider payloads
                    log["error"] = type(exc).__name__
                    status = "failed"
                finally:
                    with anyio.CancelScope(shield=True):
                        log["cost_usd"] = None
                        log["usage_source"] = (
                            "scripted estimate"
                            if model.model_name.startswith("function:")
                            else "provider"
                        )
                        log["cost_status"] = "missing usage or pricing"
                        log["retries"] = sum(
                            s.get("attempt", 0) > 0 for s in log.get("stages", [])
                        )
                        price = log.get("pricing", {})
                        if (
                            price
                            and all(price.values())
                            and os.getenv("OPENAI_API_KEY")
                            and log["input"]
                            and all(c.get("input") for c in log["calls"])
                        ):
                            log["cost_status"] = "estimated USD"
                            log["cost_usd"] = (
                                log["input"] * float(price["INPUT_USD_PER_MILLION"])
                                + log["output"] * float(price["OUTPUT_USD_PER_MILLION"])
                            ) / 1e6
                        log["status"] = status
                        with stage(
                            log,
                            "persist",
                            input_data={"request_id": rid, "status": status},
                        ) as persist_span:
                            async with db.begin() as c:
                                if status == "completed" and session.draft:
                                    proposal = await propose(c, scope, session.draft)
                                log["total"] = time.perf_counter() - start
                                await c.execute(
                                    requests.update()
                                    .where(requests.c.id == rid)
                                    .values(
                                        status=status,
                                        answer=answer
                                        if status == "completed"
                                        else None,
                                        proposal=proposal,
                                        trace=safe(log),
                                    )
                                )
                            persist_span["result"] = {
                                "request_id": rid,
                                "status": status,
                                "answer_saved": status == "completed",
                                "proposal_id": proposal["id"] if proposal else None,
                            }
                        log["total"] = time.perf_counter() - start
                        async with db.begin() as c:
                            await c.execute(
                                requests.update()
                                .where(requests.c.id == rid)
                                .values(trace=safe(log))
                            )
                        span.set_attribute("nimbusdesk.status", status)
                        if log["ttft"] is not None:
                            span.set_attribute("nimbusdesk.ttft_seconds", log["ttft"])
                        if status == "completed":
                            span.set_attribute("output.value", safe(answer))
                        elif status in ("failed", "limit_exceeded"):
                            span.set_status(StatusCode.ERROR)
                        span.set_attribute(
                            "request", json.dumps(safe(log), ensure_ascii=False)
                        )
                if proposal:
                    yield event("proposal", proposal)
                yield event("terminal", status)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
