"""ai-agent-service: agent gọi weather-tool-service qua HTTP rồi gọi mock LLM.

POST /chat  {"query": "...", "fault": null | "tool_error" | "tool_timeout" | "llm_error"}
  null          -> 200
  tool_error    -> tool trả 500 ở mọi lần gọi; agent gọi đúng 3 lần (1 + 2 retry, backoff + jitter) -> 503
  tool_timeout  -> tool chậm hơn timeout phía client                                     -> 504
  llm_error     -> mock LLM raise exception                                              -> 502

Trace: SERVER `POST /chat` (FastAPIInstrumentor, nhận `traceparent` từ client)
  ├─ execute_tool get_weather (INTERNAL)
  │    └─ GET /weather (CLIENT, mỗi lần thử một span; retry có http.request.resend_count)
  │         └─ [weather-tool-service] GET /weather (SERVER)
  └─ chat <model> (CLIENT, GenAI semantic conventions)
"""
from __future__ import annotations

import asyncio
import os
import random

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.trace import SpanKind, Status, StatusCode

from common.telemetry import scrub_pii, setup_tracing

setup_tracing()
tracer = trace.get_tracer("ai.agent")

WEATHER_TOOL_URL = os.environ["WEATHER_TOOL_URL"]  # vd http://weather-tool:8001
TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "1.0"))
TOOL_MAX_ATTEMPTS = int(os.getenv("TOOL_MAX_ATTEMPTS", "3"))  # 1 lần đầu + 2 retry
BACKOFF_BASE_S = float(os.getenv("TOOL_BACKOFF_BASE_S", "0.2"))
BACKOFF_CAP_S = float(os.getenv("TOOL_BACKOFF_CAP_S", "2.0"))
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mock")
LLM_MODEL = os.getenv("LLM_MODEL", "mock-llm-1")

FAULTS = {None, "tool_error", "tool_timeout", "llm_error"}
TOOL_FAULT_PARAM = {"tool_error": "error", "tool_timeout": "timeout"}


class ToolUnavailable(Exception):
    """Tool trả 5xx ở mọi lần thử."""


class ToolTimeout(Exception):
    """Tool không trả lời trong TOOL_TIMEOUT_S."""


class LLMProviderError(Exception):
    """Mock LLM lỗi."""


def backoff_delay(retry: int) -> float:
    """Exponential backoff + full jitter, có trần: U(0, min(cap, base * 2^(retry-1)))."""
    return random.uniform(0.0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (retry - 1)))


def is_transient(status: int) -> bool:
    return 500 <= status <= 599


async def _tool_attempt(client: httpx.AsyncClient, params: dict, resend_count: int) -> httpx.Response:
    """Một lần gọi tool = một span CLIENT. Context truyền bằng propagator W3C chuẩn."""
    url = httpx.URL(f"{WEATHER_TOOL_URL}/weather", params=params)
    with tracer.start_as_current_span("GET /weather", kind=SpanKind.CLIENT) as span:
        span.set_attribute("http.request.method", "GET")
        span.set_attribute("url.full", str(url))
        span.set_attribute("server.address", url.host)
        span.set_attribute("server.port", url.port or 80)
        if resend_count:
            span.set_attribute("http.request.resend_count", resend_count)
        headers: dict[str, str] = {}
        propagate.inject(headers)  # traceparent / tracestate
        try:
            resp = await client.get(url, headers=headers, timeout=TOOL_TIMEOUT_S)
        except httpx.TimeoutException as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, f"tool timeout after {TOOL_TIMEOUT_S}s"))
            raise ToolTimeout(str(exc)) from exc
        span.set_attribute("http.response.status_code", resp.status_code)
        if resp.status_code >= 400:
            span.set_attribute("error.type", str(resp.status_code))
            span.set_status(Status(StatusCode.ERROR, f"HTTP {resp.status_code}"))
        return resp


async def call_weather_tool(location: str, fault: str | None) -> dict:
    params = {"location": location}
    if fault in TOOL_FAULT_PARAM:
        params["fault"] = TOOL_FAULT_PARAM[fault]
    with tracer.start_as_current_span("execute_tool get_weather") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", "get_weather")
        async with httpx.AsyncClient() as client:
            for attempt in range(TOOL_MAX_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(backoff_delay(attempt))
                # Timeout không retry: mỗi lần chờ tốn trọn TOOL_TIMEOUT_S, retry chỉ kéo dài thời gian trả lỗi.
                resp = await _tool_attempt(client, params, resend_count=attempt)
                if resp.status_code == 200:
                    span.set_attribute("app.tool.attempts", attempt + 1)
                    return resp.json()
                if not is_transient(resp.status_code):
                    break
        span.set_attribute("app.tool.attempts", attempt + 1)
        span.set_status(Status(StatusCode.ERROR, f"tool failed after {attempt + 1} attempts"))
        raise ToolUnavailable(f"weather tool returned {resp.status_code}")


async def call_llm(query: str, tool_data: dict, fault: str | None) -> str:
    """Mock LLM. Span theo GenAI semconv; không ghi prompt/completion vào span."""
    with tracer.start_as_current_span(f"chat {LLM_MODEL}", kind=SpanKind.CLIENT) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.provider.name", LLM_PROVIDER)
        span.set_attribute("gen_ai.request.model", LLM_MODEL)
        span.set_attribute("gen_ai.request.max_tokens", 256)
        span.set_attribute("gen_ai.request.temperature", 0.2)
        prompt = f"User: {query}\nWeather: {tool_data}"
        input_tokens = max(1, len(prompt) // 4)
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        await asyncio.sleep(random.uniform(0.15, 0.3))
        if fault == "llm_error":
            # start_as_current_span ghi exception event + status ERROR khi exception thoát khỏi span.
            raise LLMProviderError("mock LLM provider returned an internal error")
        answer = (f"Thời tiết tại {tool_data['location']} hiện {tool_data['temperature_c']}°C, "
                  f"trời {tool_data['condition']}.")
        span.set_attribute("gen_ai.response.model", LLM_MODEL)
        span.set_attribute("gen_ai.response.finish_reasons", ["stop"])
        span.set_attribute("gen_ai.usage.output_tokens", max(1, len(answer) // 4))
        return answer


app = FastAPI(title="ai-agent-service")


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/chat")
async def chat(request: Request):
    data = await request.json()
    query = str(data.get("query") or "Thời tiết Hà Nội thế nào?")
    fault = data.get("fault")
    if fault not in FAULTS:
        return JSONResponse(status_code=400, content={"error": f"unknown fault {fault!r}"})

    span = trace.get_current_span()
    span.set_attribute("app.query.length", len(query))
    span.set_attribute("app.query.redacted", scrub_pii(query))  # không bao giờ ghi nguyên văn
    if fault:
        span.set_attribute("app.fault", fault)

    try:
        tool_data = await call_weather_tool("Hanoi", fault)
    except ToolUnavailable as exc:
        return JSONResponse(status_code=503, content={"error": "weather tool unavailable", "detail": str(exc)})
    except ToolTimeout:
        return JSONResponse(status_code=504, content={"error": "weather tool timed out"})
    try:
        answer = await call_llm(query, tool_data, fault)
    except LLMProviderError as exc:
        return JSONResponse(status_code=502, content={"error": "LLM provider error", "detail": str(exc)})
    return {"status": "success", "response": answer}


FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])
