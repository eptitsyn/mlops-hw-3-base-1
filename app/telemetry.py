import json
import os
import re
import time
from contextlib import contextmanager

from opentelemetry import propagate
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

provider = TracerProvider()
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
def stage(log, name, **attrs):
    start = time.perf_counter()
    item = dict(stage=name, **attrs)
    log.setdefault("stages", []).append(item)
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield item
        except BaseException as exc:
            item["error"] = type(exc).__name__
            raise
        finally:
            item["seconds"] = time.perf_counter() - start
            span.set_attribute("details", json.dumps(safe(item), ensure_ascii=False))


def instrument(app):
    @app.middleware("http")
    async def observe(request, call_next):
        with tracer.start_as_current_span(
            "domain " + request.method,
            context=propagate.extract(request.headers),
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            result = await call_next(request)
            span.set_attribute("http.status_code", result.status_code)
            return result
