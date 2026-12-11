# Observability cho AI Agent: OpenTelemetry + Jaeger v2

Trần Tuấn Anh · 2A202603909

Hệ thống gồm hai service Python (FastAPI) và ba thành phần telemetry. `ai-agent-service` gọi `weather-tool-service` qua HTTP, sau đó gọi một mock LLM. Trace đi qua OTel Collector rồi tới Jaeger v2. Collector dùng span metrics connector để sinh RED metrics cho Prometheus, và tab **Monitor** của Jaeger đọc lại số liệu từ Prometheus.

## Cách chạy

```bash
cd assignments/otel-jaeger/submission
docker compose up -d --build          # dựng toàn bộ hệ thống, không cần bước tay nào khác
cd ..
python3 check_assignment.py           # script chấm (Python 3.10+, chỉ dùng stdlib)
```

Gọi thử:

```bash
curl -s -XPOST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"Thời tiết Hà Nội?","fault":null}'          # 200
curl -s -XPOST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"Thời tiết Hà Nội?","fault":"tool_error"}'    # 503
curl -s -XPOST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"Thời tiết Hà Nội?","fault":"tool_timeout"}'  # 504
curl -s -XPOST localhost:8000/chat -H 'content-type: application/json' -d '{"query":"Thời tiết Hà Nội?","fault":"llm_error"}'     # 502
```

Giao diện: Jaeger http://localhost:16686 (Search, Monitor) · Prometheus http://localhost:9090. Tắt hệ thống: `docker compose down -v`.

## Kiến trúc

```
                         luồng request (HTTP)                      luồng telemetry (OTLP / Prometheus)
                         ────────────────────                      ───────────────────────────────────

 client ──POST /chat──▶ ┌──────────────────────┐  GET /weather   ┌───────────────────────┐
 (traceparent W3C)      │  ai-agent-service    │ ─traceparent──▶ │  weather-tool-service │
                        │  :8000  FastAPI      │ ◀── 200 / 500 ─ │  :8001  FastAPI       │
                        │  retry 3 lần, backoff│                 └───────────┬───────────┘
                        │  + jitter, có trần   │                             │
                        │  ── chat mock-llm-1 ─┤ (mock LLM in-process)       │
                        └──────────┬───────────┘                             │
                                   │ OTLP gRPC :4317                         │ OTLP gRPC :4317
                                   ▼                                         ▼
                        ┌──────────────────────────────────────────────────────────┐
                        │ otel-collector (contrib 0.167.0)                          │
                        │  otlp receiver ─▶ span_metrics connector ─▶ prometheus :8889
                        │               └─▶ otlp_grpc exporter ─────▶ jaeger:4317   │
                        └───────────────┬───────────────────────────────┬──────────┘
                                        │ traces                        │ scrape 5s
                                        ▼                               ▼
                        ┌──────────────────────────┐   PromQL   ┌───────────────────┐
                        │ jaeger 2.23.0  :16686     │ ─────────▶ │ prometheus v3.17.0│
                        │ memory store + Monitor/SPM│            │ :9090             │
                        └──────────────────────────┘            └───────────────────┘
```

Cây span của một request:

```
[agent]  POST /chat                        SERVER   (FastAPIInstrumentor, extract traceparent)
  ├─ [agent] execute_tool get_weather      INTERNAL (gen_ai.operation.name=execute_tool)
  │    └─ [agent] GET /weather             CLIENT   (mỗi lần thử 1 span; retry có http.request.resend_count=1,2)
  │         └─ [tool] GET /weather         SERVER   (FastAPIInstrumentor)
  │              └─ [tool] weather.lookup  INTERNAL
  └─ [agent] chat mock-llm-1               CLIENT   (GenAI semconv)
```

| Thư mục/tệp | Nội dung |
|---|---|
| `docker-compose.yml` | 5 service, image pin version, cấu hình OTel bằng biến `OTEL_*` |
| `agent/app.py` | API `/chat`, gọi tool có retry, span tool/LLM, bản đồ fault → mã lỗi |
| `tool/app.py` | API `/weather`, giả lập `error` (500) và `timeout` (chậm 3 s) |
| `common/telemetry.py` | Khởi tạo SDK từ biến môi trường, hàm che PII |
| `common/requirements.txt` | Package Python pin version |
| `otel-collector/config.yaml` | OTLP receiver, `span_metrics` connector, exporter Jaeger + Prometheus |
| `prometheus/prometheus.yml` | Scrape `otel-collector:8889` |
| `jaeger/config.yaml`, `jaeger/ui-config.json` | Jaeger v2: memory store, metrics store Prometheus, bật menu Monitor |

## Thiết kế theo từng yêu cầu

**Phần 1: distributed tracing.** Tool được tách thành service HTTP riêng. Phía server, `FastAPIInstrumentor` (instrumentation chính thức) tạo span SERVER và extract header `traceparent`. Phía agent, mỗi lần gọi tool là một span CLIENT tạo thủ công để gắn được `http.request.resend_count`. Context được chèn vào header bằng `opentelemetry.propagate.inject` với propagator chuẩn `tracecontext,baggage` (đặt trong `OTEL_PROPAGATORS`), không có header tự chế. Span CLIENT có `http.request.method`, `url.full`, `server.address`, `server.port`, `http.response.status_code`. Span SERVER dùng tên thuộc tính HTTP ổn định (`OTEL_SEMCONV_STABILITY_OPT_IN=http`).

**Phần 2: lỗi, timeout, retry.**
- `tool_error`: tool trả 500. Agent thử 3 lần (1 lần đầu + 2 retry), trước mỗi retry chờ `U(0, min(2 s, 0,2 s · 2^(n-1)))`, tức exponential backoff có full jitter và có trần. Chỉ retry lỗi 5xx. Span CLIENT và SERVER của mỗi lần thử có status ERROR. Agent trả 503.
- `tool_timeout`: tool trả lời sau 3 s, timeout phía client của agent là 1 s. Span CLIENT ghi exception event `httpx.ReadTimeout` kèm status ERROR, và agent trả 504 sau khoảng 1 s. Timeout không được retry, vì mỗi lần thử lại tốn trọn 1 s mà tool chậm thì thường vẫn chậm.
- `llm_error`: mock LLM raise `LLMProviderError` bên trong span `chat mock-llm-1`. SDK tự ghi exception event và đặt status ERROR. Agent trả 502.
- Request bình thường không có span nào ở trạng thái ERROR.

**Phần 3: cấu hình, semantic conventions, PII.**
- Trong code không ghi cứng tên service hay endpoint. `TracerProvider()`, `Resource.create()` và `OTLPSpanExporter()` tự đọc `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4317`, `OTEL_TRACES_SAMPLER=parentbased_always_on` (kèm `OTEL_TRACES_SAMPLER_ARG`) và `OTEL_RESOURCE_ATTRIBUTES` từ `docker-compose.yml`.
- App chỉ gửi trace tới Collector. Collector chuyển tiếp sang Jaeger.
- Span LLM theo GenAI semconv: tên `chat {model}`, kind CLIENT, có `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` và `gen_ai.response.finish_reasons`. Không dùng `gen_ai.prompt` hay `gen_ai.completion`, và không ghi nội dung prompt hay câu trả lời.
- PII: câu hỏi của người dùng không bao giờ được ghi nguyên văn. Span chỉ chứa `app.query.length` và `app.query.redacted`, là bản đã qua `scrub_pii` (regex che email, số điện thoại VN, số thẻ, số CCCD 12 chữ số). Giới hạn: regex không nhận ra tên người. Nếu cần che cả tên thì thêm NER (Presidio) như `demos/pii-scrubbing.py`, hoặc bỏ hẳn thuộc tính này.

**Phần 4: Monitor.** `span_metrics` connector (tên mới, thay cho `spanmetrics` đã deprecated) sinh `traces_span_metrics_calls_total` và `traces_span_metrics_duration_milliseconds_bucket`, mỗi 15 s đẩy ra exporter Prometheus. Prometheus scrape mỗi 5 s. Jaeger v2 khai báo metrics store là Prometheus (`metric_namespace: traces_span_metrics`, `normalize_calls/duration: true`). Batching chuyển sang `sending_queue.batch` của exporter, vì batch processor đã deprecated ở Collector 0.167.

## Kết quả `check_assignment.py`

Chạy trên Docker Desktop (Windows 10, WSL2):

```
P1.1  5/5    P1.2 12/12   P1.3 4/4
P2.1  9/9    P2.2  6/6    P2.3 5/5    P2.4 GỢI Ý 5/5
P3.2  7/7    P3.3  7/7
P4.1  GỢI Ý 5/5   P4.2 6/6   P4.3 6/6
Tự động: 67/67   Gợi ý: 10/10   Chấm tay: còn 23 điểm
```

## Ảnh chụp

**1. Trace bình thường.** Một trace gồm 2 service và 6 span. Span SERVER `GET /weather` của tool nằm dưới span CLIENT của agent, và span `chat mock-llm-1` được Jaeger nhận là lời gọi GenAI.

![trace bình thường](screenshots/trace-normal.png)

**2. Trace lỗi (`tool_error`).** Có 3 lần gọi tool, mỗi lần gồm span CLIENT và span SERVER, đều trả 500 và ở trạng thái ERROR. Trace kết thúc với `POST /chat` 503. Khoảng cách giữa các lần thử là backoff ngẫu nhiên.

![trace lỗi](screenshots/trace-error.png)

**3. Tab Monitor của `ai-agent-service`.** Có đủ latency (p50/p75/p95), error rate và request rate. Error rate lớn hơn 0 vì traffic có trộn các fault.

![tab Monitor](screenshots/monitor.png)

Ghi chú: trace sinh từ `check_assignment.py` được Jaeger gắn nhãn "Incomplete". Đó là vì script gửi `traceparent` có span cha phía client không được export. Trace ID vẫn đúng như hợp đồng yêu cầu. Hai ảnh trên được chụp từ trace của traffic thường nên không có nhãn này.
