"""Export synthetic fault traces only when explicitly requested."""

import json
import os
from pathlib import Path

from model_fixtures import account_model, tool_model
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from test_boundary import client
from test_system import ask

from app import agent


async def test_trace_examples(stack):
    db, transport = stack
    attempts = []

    async def recover(messages, info):
        if not attempts:
            attempts.append(1)
            raise ModelHTTPError(429, "controlled")
        yield "Ответ после повтора"

    async def loop(messages, info):
        yield {0: DeltaToolCall("get_account", "{}")}

    for label, model, question in [
        ("account", account_model(), "Какой у нас тариф?"),
        (
            "multi",
            tool_model(
                ("get_account", {}),
                ("get_service_status", {"service_id": "upload"}),
                answer=lambda context, results: json.dumps(results, ensure_ascii=False),
            ),
            "Сейчас есть сбой загрузки?",
        ),
        ("recovery", FunctionModel(stream_function=recover), "Проверка повтора"),
        ("limit", FunctionModel(stream_function=loop), "Тариф?"),
    ]:
        async with client(agent.create(db, transport, model)) as api:
            row = await ask(api, question, conversation=label)
            trace = row["trace"]
            assert trace["status"] == (
                "limit_exceeded" if label == "limit" else "completed"
            )
            assert (trace["ttft"] is None) == (label == "limit")
            if label == "limit":
                assert sum(s["stage"] == "http" for s in trace["stages"]) == 2
            if label == "multi":
                assert len(trace["tools"]) == 2
            if label == "recovery":
                assert trace["calls"][0]["failure"] == 429
            if os.getenv("EXPORT_TRACES") == "1":
                folder = Path("reports/traces")
                folder.mkdir(exist_ok=True)
                (folder / (label + ".json")).write_text(
                    json.dumps(trace, ensure_ascii=False, indent=2) + "\n"
                )
