import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from openai import APITimeoutError, AsyncOpenAI
from pydantic_ai import Agent, RunContext, ToolOutput, UsageLimits
from pydantic_ai.exceptions import ModelAPIError, UsageLimitExceeded
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ToolCallEvent,
    ToolResultEvent,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.openai import OpenAIProvider

from .actions import api
from .core import ROOT, Identity, Settings, digest
from .domain import Account, Draft, Service, Status, Ticket, TicketID
from .index import Index
from .telemetry import safe, stage


def scripted():
    async def stream(messages, info):
        yield "Модель недоступна. Настройте OPENAI_API_KEY и перезапустите агент."

    return FunctionModel(stream_function=stream)


def provider(cfg):
    if not os.getenv("OPENAI_API_KEY"):
        return scripted()
    client = AsyncOpenAI(max_retries=0, timeout=cfg.timeout)
    return OpenAIChatModel(cfg.model, provider=OpenAIProvider(openai_client=client))


@dataclass
class Session:
    cfg: Settings
    user: Identity
    token: str
    client: httpx.AsyncClient
    index: Index
    log: dict
    draft: Draft | None = None


def pricing():
    return {
        k: os.getenv(k) or None
        for k in (
            "INPUT_USD_PER_MILLION",
            "OUTPUT_USD_PER_MILLION",
            "PRICE_DATE",
            "PRICE_SOURCE",
        )
    }


def trace_messages(messages):
    serialized = ModelMessagesTypeAdapter.dump_python(messages, mode="json")
    for message in serialized:
        message["parts"] = [
            part
            for part in message["parts"]
            if part["part_kind"] not in ("thinking", "compaction")
        ]
    return serialized


class Meter(WrapperModel):
    def __init__(self, model, session):
        super().__init__(model)
        self.session = session

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters, run_context=None
    ):
        cfg = self.session.cfg
        log = self.session.log
        tools = (
            model_request_parameters.function_tools
            + model_request_parameters.output_tools
        )
        estimate = len((str(messages) + str(tools)).encode())
        trace_input = {
            "messages": trace_messages(messages),
            "tools": [tool.name for tool in tools],
        }
        for attempt in range(3):
            remaining = cfg.output_tokens - log["output"]
            if (
                len(log["calls"]) >= cfg.calls
                or remaining <= 0
                or estimate + remaining > cfg.context
                or estimate + log["input"] > cfg.input_tokens
            ):
                raise UsageLimitExceeded("model budget")
            entered = False
            with stage(
                log,
                "model",
                input_data=trace_input,
                attempt=attempt,
                preflight_bytes=estimate,
                first_fragment=None,
                model=self.model_name,
                temperature=cfg.temperature,
                prompt=cfg.prompt,
            ) as call:
                call["started_at"] = time.perf_counter()
                log["calls"].append(call)
                try:
                    async with super().request_stream(
                        messages,
                        {**(model_settings or {}), "max_tokens": remaining},
                        model_request_parameters,
                        run_context,
                    ) as response:
                        entered = True
                        try:
                            yield response
                        finally:
                            call["result"] = trace_messages([response.get()])[0]
                            usage = response.usage
                            call.update(
                                input=usage.input_tokens, output=usage.output_tokens
                            )
                            log["input"] += usage.input_tokens
                            log["output"] += usage.output_tokens
                    return
                except (
                    ModelAPIError,
                    httpx.TransportError,
                    TimeoutError,
                    APITimeoutError,
                ) as exc:
                    code = getattr(exc, "status_code", None)
                    call["failure"] = code or type(exc).__name__
                    if not entered:
                        call["result"] = {
                            "error": type(exc).__name__,
                            "status_code": code,
                        }
                    if entered or attempt == 2 or (code and code != 429 and code < 500):
                        raise
            await asyncio.sleep(0.1 * 2**attempt)


def prompt(cfg):
    return (ROOT / "prompts" / (cfg.prompt + ".txt")).read_text()


async def generate(session, model, context):
    cfg = session.cfg
    log = session.log
    log.update(
        calls=[], tools=[], input=0, output=0, context=safe(context), pricing=pricing()
    )
    counts = {}

    def admit(ctx, arguments):
        # Stream events are delivered asynchronously, so enforce limits at dispatch.
        key = digest([ctx.tool_name, arguments])
        if counts.get(key, 0) >= cfg.repeat or sum(counts.values()) >= cfg.tools:
            raise UsageLimitExceeded("repeated tool")
        counts[key] = counts.get(key, 0) + 1
        return ctx.deps

    async def create_ticket(ctx: RunContext[Session], draft: Draft):
        """Prepare or edit a concise draft for separate approval. Does not submit."""
        payload = draft.model_dump()
        with stage(log, "draft", tool=ctx.tool_name, input_data=payload) as record:
            admit(ctx, payload).draft = draft
            record["result"] = {"draft": payload, "requires_confirmation": True}
            return record["result"]

    bot = Agent(
        Meter(model, session),
        deps_type=Session,
        output_type=[str, ToolOutput(create_ticket, name="create_ticket")],
        end_strategy="graceful",
        instructions=prompt(cfg),
        retries=1,
        model_settings={"temperature": cfg.temperature, "parallel_tool_calls": False},
    )

    @bot.tool
    async def get_account(ctx: RunContext[Session]):
        """Read the caller's current account, quota and region."""
        d = admit(ctx, {})
        return await api(
            d.client, d.token, "/account", Account, d.log, tool=ctx.tool_name
        )

    @bot.tool
    async def get_service_status(ctx: RunContext[Session], service_id: Service):
        """Check live status for this account's region."""
        d = admit(ctx, service_id)
        return await api(
            d.client,
            d.token,
            "/status/" + service_id,
            Status,
            d.log,
            tool=ctx.tool_name,
        )

    @bot.tool
    async def get_ticket(ctx: RunContext[Session], ticket_id: TicketID):
        """Read an accessible ticket."""
        d = admit(ctx, ticket_id)
        return await api(
            d.client,
            d.token,
            "/tickets/" + ticket_id,
            Ticket,
            d.log,
            tool=ctx.tool_name,
        )

    @bot.tool
    async def search_knowledge(ctx: RunContext[Session], query: str):
        """Search authorized policy sources. Include relevant terms and codes."""
        d = admit(ctx, query)
        with stage(
            log, "retrieval", tool=ctx.tool_name, input_data={"query": query}
        ) as retrieval:
            docs = await d.index.search(d.user, query, d.log)
            while (
                docs
                and len(json.dumps(docs, ensure_ascii=False).encode())
                > cfg.context // 3
            ):
                docs.pop()
            retrieval["documents"] = [
                {"document_id": doc["document_id"], "version": doc["version"]}
                for doc in docs
            ]
            retrieval["result"] = docs
            return docs

    limits = UsageLimits(
        request_limit=cfg.calls,
        tool_calls_limit=cfg.tools,
        input_tokens_limit=cfg.input_tokens,
        output_tokens_limit=cfg.output_tokens,
    )
    tool_calls = {}
    async with bot.run_stream_events(
        json.dumps(context, ensure_ascii=False), deps=session, usage_limits=limits
    ) as stream:
        async for ev in stream:
            if isinstance(ev, (PartStartEvent, PartDeltaEvent)):
                call = log["calls"][-1]
                if call["first_fragment"] is None:
                    call["first_fragment"] = time.perf_counter() - call["started_at"]
            if isinstance(ev, ToolCallEvent):
                if ev.part.tool_call_id in tool_calls:
                    continue
                part = ev.part
                tool = {
                    "name": part.tool_name,
                    "args": safe(part.args),
                    "id": part.tool_call_id,
                    "start": time.perf_counter(),
                }
                tool_calls[part.tool_call_id] = tool
                log["tools"].append(tool)
                yield "tool", part.tool_name
            elif isinstance(ev, PartStartEvent) and isinstance(ev.part, TextPart):
                yield "text", ev.part.content
            elif isinstance(ev, PartDeltaEvent) and isinstance(ev.delta, TextPartDelta):
                yield "text", ev.delta.content_delta
            elif isinstance(ev, ToolResultEvent):
                tool = tool_calls.get(ev.part.tool_call_id)
                if tool is None or "valid" in tool:
                    continue
                tool["seconds"] = time.perf_counter() - tool["start"]
                tool["valid"] = isinstance(ev.part, ToolReturnPart)
                result = ev.part.content
                if tool["name"] == "create_ticket" and tool["valid"] and session.draft:
                    result = {
                        "draft": session.draft.model_dump(),
                        "requires_confirmation": True,
                    }
                log.setdefault("results", []).append(safe(result))
    if session.draft:
        yield "text", "Черновик подготовлен. Проверьте текст и подтвердите отправку."
