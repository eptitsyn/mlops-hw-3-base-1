import json
import os
import re
import time
from contextlib import contextmanager

from opentelemetry import propagate
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import StatusCode

project_name = os.getenv("PHOENIX_PROJECT_NAME") or "nimbusdesk"
provider = TracerProvider(
    resource=Resource.create({"openinference.project.name": project_name})
)
STAGE_KINDS = {
    "model": "LLM",
    "http": "TOOL",
    "draft": "TOOL",
    "retrieval": "RETRIEVER",
    "note_inspection": "RETRIEVER",
    "memory": "RETRIEVER",
}
if os.getenv("OTEL_ENDPOINT"):
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=os.environ["OTEL_ENDPOINT"]))
    )
tracer = provider.get_tracer("nimbusdesk")


def safe(value):
    secrets = [
        v
        for k, v in os.environ.items()
        if v
        and (
            k.startswith("TOKEN_")
            or k.endswith(("_KEY", "_SECRET", "PASSWORD", "DATABASE_URL"))
        )
    ]

    def scrub(item):
        if isinstance(item, dict):
            return {scrub(k): scrub(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [scrub(v) for v in item]
        if isinstance(item, str):
            for secret in secrets:
                item = item.replace(secret, "[redacted]")
            return re.sub(r"(?i)(?:Bearer\s+|sk-)[\w.-]+", "[redacted]", item)
        return item

    return scrub(json.loads(json.dumps(value, default=str, ensure_ascii=False)))


@contextmanager
def stage(log, name, *, input_data=None, **attrs):
    start = time.perf_counter()
    item = dict(stage=name, **attrs)
    log.setdefault("stages", []).append(item)
    with tracer.start_as_current_span(
        name,
        attributes={"openinference.span.kind": STAGE_KINDS.get(name, "CHAIN")},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        if input_data is not None and span.is_recording():
            span.set_attribute(
                "input.value", json.dumps(safe(input_data), ensure_ascii=False)
            )
            span.set_attribute("input.mime_type", "application/json")
        try:
            yield item
        except BaseException as exc:
            item["error"] = type(exc).__name__
            raise
        finally:
            item["seconds"] = time.perf_counter() - start
            if "result" in item:
                result = safe(item.pop("result"))
                span.set_attribute(
                    "output.value", json.dumps(result, ensure_ascii=False)
                )
                span.set_attribute("output.mime_type", "application/json")
                if name == "retrieval":
                    for index, doc in enumerate(result):
                        prefix = f"retrieval.documents.{index}.document"
                        span.set_attribute(
                            f"{prefix}.id", f"{doc['document_id']} v{doc['version']}"
                        )
                        span.set_attribute(f"{prefix}.content", doc["text"])
            span.set_attribute("details", json.dumps(safe(item), ensure_ascii=False))
            if "error" in item or "failure" in item:
                span.set_status(StatusCode.ERROR)
            if name == "model":
                span.set_attribute("llm.model_name", item["model"])
                if "input" in item and item["input"] + item["output"]:
                    span.set_attribute("llm.token_count.prompt", item["input"])
                    span.set_attribute("llm.token_count.completion", item["output"])
                    span.set_attribute(
                        "llm.token_count.total", item["input"] + item["output"]
                    )
            if item.get("tool"):
                span.set_attribute("tool.name", item["tool"])


def instrument(app):
    @app.middleware("http")
    async def observe(request, call_next):
        with tracer.start_as_current_span(
            "domain " + request.method,
            attributes={"openinference.span.kind": "CHAIN"},
            context=propagate.extract(request.headers),
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            result = await call_next(request)
            span.set_attribute("http.status_code", result.status_code)
            if result.status_code >= 500:
                span.set_status(StatusCode.ERROR)
            return result
