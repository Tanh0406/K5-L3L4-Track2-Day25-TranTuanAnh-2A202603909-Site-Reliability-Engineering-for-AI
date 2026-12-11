"""Khởi tạo OpenTelemetry dùng chung cho agent và tool.

Không ghi cứng gì: SDK tự đọc biến môi trường chuẩn
  OTEL_SERVICE_NAME, OTEL_RESOURCE_ATTRIBUTES   -> Resource
  OTEL_TRACES_SAMPLER, OTEL_TRACES_SAMPLER_ARG  -> Sampler (parent-based)
  OTEL_EXPORTER_OTLP_ENDPOINT                   -> OTLP exporter (tới OTel Collector)
  OTEL_PROPAGATORS                              -> W3C tracecontext + baggage
"""
from __future__ import annotations

import re

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def setup_tracing() -> TracerProvider:
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return provider


# Che PII trước khi đưa bất kỳ đoạn văn bản người dùng nào vào span.
_PII_PATTERNS = (
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?84|0)(?:[\s.-]?\d){9,10}(?!\d)")),
    ("CARD", re.compile(r"(?<!\d)\d{4}(?:[\s-]?\d{4}){3}(?!\d)")),
    ("ID", re.compile(r"(?<!\d)\d{12}(?!\d)")),
)


def scrub_pii(text: str) -> str:
    for label, pattern in _PII_PATTERNS:
        text = pattern.sub(f"[REDACTED_{label}]", text)
    return text
