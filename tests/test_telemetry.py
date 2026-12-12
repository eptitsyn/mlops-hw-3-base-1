import json

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import telemetry
from app.actions import api
from app.domain import Account, Ticket


async def test_tool_outputs_are_exported_and_redacted(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer(__name__))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-secret")
    account = {
        "tenant_id": "aurora",
        "name": "Aurora sk-fake-secret",
        "plan": "Team",
        "region": "eu",
        "storage_used_gib": 1,
        "storage_limit_gib": 2,
    }

    def respond(request):
        if request.url.path == "/account":
            return httpx.Response(200, json=account)
        return httpx.Response(404, text="hidden content")

    log = {}
    async with httpx.AsyncClient(
        base_url="http://nimbusdesk:8000", transport=httpx.MockTransport(respond)
    ) as client:
        assert (
            await api(client, "test", "/account", Account, log, tool="get_account")
            == account
        )
        denied = await api(
            client, "test", "/tickets/T200", Ticket, log, tool="get_ticket"
        )

    with telemetry.stage(
        log,
        "retrieval",
        tool="search_knowledge",
        input_data={"query": "Лимит sk-fake-secret"},
    ) as retrieval:
        retrieval["result"] = [
            {
                "document_id": "limits",
                "version": 2,
                "text": "Лимит 1024 МиБ sk-fake-secret",
            }
        ]

    first, second, retrieved = [
        span.attributes for span in exporter.get_finished_spans()
    ]
    assert retrieved["retrieval.documents.0.document.id"] == "limits v2"
    assert (
        retrieved["retrieval.documents.0.document.content"]
        == "Лимит 1024 МиБ [redacted]"
    )
    assert json.loads(retrieved["input.value"]) == {"query": "Лимит [redacted]"}
    assert "sk-fake-secret" not in str(retrieved)
    assert first["tool.name"] == "get_account"
    assert first["output.mime_type"] == "application/json"
    assert json.loads(first["output.value"]) == {**account, "name": "Aurora [redacted]"}
    assert json.loads(second["output.value"]) == denied
    assert "hidden content" not in str(second)
    assert all("result" not in item for item in log["stages"])
    provider.shutdown()
