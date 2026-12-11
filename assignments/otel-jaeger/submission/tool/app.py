"""weather-tool-service: tool thời tiết tách thành service HTTP riêng.

GET /weather?location=Hanoi[&fault=error|timeout]
  fault=error   -> HTTP 500 ở mọi lần gọi (giả lập tool hỏng)
  fault=timeout -> trả lời chậm hơn timeout phía client của agent
Span SERVER do FastAPIInstrumentor tạo; context W3C `traceparent` được extract tự động.
"""
from __future__ import annotations

import asyncio
import os
import random

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.trace import Status, StatusCode

from common.telemetry import setup_tracing

setup_tracing()
tracer = trace.get_tracer("weather.tool")

SLOW_RESPONSE_S = float(os.getenv("TOOL_SLOW_RESPONSE_S", "3.0"))

app = FastAPI(title="weather-tool-service")


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/weather")
async def weather(location: str = "Hanoi", fault: str | None = None):
    with tracer.start_as_current_span("weather.lookup") as span:
        span.set_attribute("weather.location", location)
        if fault == "timeout":
            await asyncio.sleep(SLOW_RESPONSE_S)
        else:
            await asyncio.sleep(random.uniform(0.03, 0.08))
        if fault == "error":
            span.set_attribute("error.type", "weather_backend_unavailable")
            span.set_status(Status(StatusCode.ERROR, "weather backend unavailable"))
            return JSONResponse(status_code=500, content={"error": "weather backend unavailable"})
        return {"location": location, "temperature_c": 28, "condition": "Sunny"}


FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])
