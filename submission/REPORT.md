# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Tuấn Anh · MSSV: 2A202603909 · Máy đo (CPU, số lõi, OS, Python): Intel Core i7-10750H (6 lõi / 12 luồng), Windows 10 Pro 19045, Python 3.13.1 trên host. **Mọi số đo chính chạy trong container Docker `python:3.11-slim` (Python 3.11.18, Linux kernel WSL2 6.18, 12 vCPU)**, lệnh: `docker run --rm -v <repo>:/lab -w /lab python:3.11-slim python lab.py <lệnh>`.

Lý do đo trong Linux: chạy trực tiếp trên Windows host, ~4% lời gọi gateway → provider bị treo tới hết `request_timeout_s` dù provider đã gửi xong response (loopback của máy bị phần mềm diệt virus chen vào). Bằng chứng: `results/windows-host/baseline.json` (starter, chạy trên Windows): `success_rate` 0,9562, 6/137 request `504 provider_504` với `total_ms` ≈ 10 360–10 438 ms; cùng starter trong Linux (`results/before/baseline.json`): `success_rate` 1,0, 0 lỗi. Đây là "gray failure" của môi trường chứ không phải của lab, nên tôi đo trong Linux để số liệu phản ánh đúng policy.

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn:

- **Availability SLI** = số request trả `200` / tổng request hợp lệ (tính cả request bị gateway từ chối 429/503, vì với khách hàng đó vẫn là thất bại). SLO 99% / 30 ngày.
- **Latency SLI** = tỉ lệ request thành công có **TTFT ≤ 800 ms**, đo từ lúc gateway nhận request đến token đầu tiên (gồm cả xếp hàng, retry, backoff). SLO: p95 ≤ 800 ms. `good_rate` trong `results/*.json` là SLI gộp "thành công **và** TTFT trong SLO".
- **TPOT** theo dõi riêng (không đưa vào SLO), dùng để cảnh báo chất lượng decode.

Vì sao tách TTFT với TPOT: với chat streaming, người dùng cảm nhận "hệ thống có phản hồi không" qua token đầu, còn TPOT quyết định tốc độ đọc. Hai số do hai cơ chế khác nhau chi phối: TTFT tăng theo **hàng đợi** (slot decode bận, retry, backoff), TPOT phụ thuộc **tốc độ decode** của model và gần như không đổi theo tải. Trong `results/baseline.json`: TTFT p50/p95/p99 = 124,0 / 171,1 / 261,0 ms, còn TPOT p50/p95 = 8,3 / 8,37 ms (gần như hằng số = 8 ms/token của `main-large`). Ở phần D, khi tải vượt đầu gối, TTFT p95 của starter tăng từ 182,7 ms lên 4 862,1 ms (`results/before/ramp.csv`, 8 → 28 req/s) trong khi tốc độ sinh token không đổi. Nếu gộp thành một "latency tổng" (TTFT + n·TPOT), con số sẽ phụ thuộc `max_tokens` của từng request (câu trả lời dài trông như chậm) và che mất nguyên nhân thật là hàng đợi. Tách ra thì mỗi SLI có một nút vặn riêng: TTFT → admission control/capacity, TPOT → chọn model/phần cứng.

**A2.** Tự tính lại từ `results/baseline.requests.jsonl` (137 request, 137 thành công):

```python
import json
rs = [json.loads(l) for l in open("results/baseline.requests.jsonl", encoding="utf-8")]
ok = sorted(r["ttft_ms"] for r in rs if r["status"] == 200)
print(len(ok), ok[int(0.95 * len(ok))])          # 137 171.1
```

Kết quả p95 = **171,1 ms**, khớp đúng `ttft_ms.p95` = 171,1 trong `results/baseline.json` (p50 = 124,0, p99 = 261,0 cũng khớp). Khớp tuyệt đối vì tôi dùng đúng cách lấy percentile của harness: phần tử thứ `int(q·n)` của mảng đã sắp xếp (nearest-rank, không nội suy). Nếu dùng `statistics.quantiles(..., method="inclusive")` (nội suy tuyến tính) thì ra 164,94 ms, lệch ~6 ms; lệch này do định nghĩa percentile chứ không phải dữ liệu, và với mẫu nhỏ (137) mỗi phần tử ở đuôi kéo p95 đi khá nhiều. Bài học: luôn ghi cách tính percentile và số mẫu cạnh con số.

**A3.** Error budget của SLO 99% trong 30 ngày:

- Theo thời gian: 30 × 24 × 60 = 43 200 phút × 1% = **432 phút** (7,2 giờ) được phép "hỏng hoàn toàn".
- Theo request ở 300 req/phút: 300 × 43 200 = 12 960 000 request / 30 ngày × 1% = **129 600 request lỗi** (≈ 4 320 lỗi/ngày, ≈ 3 lỗi/phút nếu tiêu đều).

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (shop 8 req/s, 10 s; `success / p95 TTFT ms / amplification`). Mỗi dòng là một lượt `lab.py chaos --out` riêng. Các bước trung gian là `submission/policy.py` cuối với vài giá trị bị ghi đè; phần C để mức "không giới hạn" (`tenant_rate_per_s` 1000, `tenant_burst` 1000, `max_inflight` 1000, `request_timeout_s` 10) để chỉ thấy tác dụng của hook B.

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 153,0 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 175,2 / 1,0 |
| + `is_retryable` + `backoff_delay` full jitter, `max_attempts` 3; breaker không bao giờ mở, không fallback (`results/b1/s1_retry/chaos.json`) | 1,0 / 206,9 / 1,29 | 0,0 / – / **3,0** | 0,9136 / 1 211,7 / 1,309 |
| + `CircuitBreaker` (5 lỗi liên tiếp, mở 2 s, half-open 1 probe) (`results/b1/s2_breaker/chaos.json`) | 1,0 / 205,5 / 1,29 | 0,0 / – / **0,261** | 0,9012 / 1 191,4 / 1,272 |
| + `fallback_model` = `fallback-small` (`results/b1/s3_fallback/chaos.json`) | 1,0 / 206,3 / 1,29 | **1,0** / 138,9 / 1,261 | 0,9383 / 2 220,7 / 1,469 |
| policy cuối, kèm cấu hình phần C (`results/chaos.json`) | **1,0** / 205,7 / **1,29** | **1,0** / 138,8 / **1,261** | 0,9383 / 2 234,4 / 1,407 |

Đọc bảng theo cơ chế:

- **Retry** cứu `errors`: lỗi 503 ngẫu nhiên 20% độc lập giữa các lần gọi, 3 lần thử thì xác suất hỏng cả 3 là 0,2³ = 0,8%. Giá phải trả là amplification 1,29 (≈ 1 + 0,2 + 0,04, khớp lý thuyết) và p95 TTFT +~50 ms (backoff ≤ 50–100 ms + một lần gọi lại).
- **Retry một mình làm hại khi sự cố là cứng**: ở `outage`, retry nhân tải lên 3,0 lần vào một model đã chết mà success vẫn 0. Đây đúng là "retry storm".
- **Circuit breaker** cắt khuếch đại: sau 5 lỗi liên tiếp breaker mở, request bị từ chối ngay không gọi provider, nên amplification `outage` rơi từ 3,0 xuống 0,261 (chỉ còn probe half-open mỗi 2 s). Success vẫn 0 vì chưa có đường thay thế: breaker chỉ "fail fast".
- **Fallback** biến fail fast thành thành công: breaker của `main-large` mở → đi thẳng `fallback-small`. `outage` success 1,0, `fallback_share` 1,0, amplification 1,261 (`results/chaos.json`: 63 request 1 lần gọi, 6 request đầu tốn 4 lần gọi trước khi breaker mở — xem `results/chaos-outage.requests.jsonl`). p95 TTFT còn thấp hơn bình thường (138,8 ms) vì model nhỏ có TTFT gốc 50 ms; cái giá là chất lượng câu trả lời, nên phải theo dõi `fallback_share`.

Cả `errors` (1,0 ≥ 0,97) và `outage` (1,0 ≥ 0,95) đạt, amplification 1,29 và 1,261 ≤ 1,6.

**B2.** Status được retry: **408, 429, 500, 502, 503, 504** (`RETRYABLE` trong `submission/policy.py`). Đây là lỗi **tạm thời**: provider quá tải/sập tạm (503), gateway/upstream lỗi (500, 502), timeout (504/408 — trong gateway, lời gọi treo quá `request_timeout_s` thành 504), bị giới hạn tốc độ có hẹn giờ (429 + `retry-after`). Lần thử sau có xác suất thành công thật sự.

Không retry 400, 401, 403, 404, 422: các lỗi này **xác định** — cùng request, cùng key thì lần sau vẫn hỏng y như vậy (body sai, model không tồn tại, key sai/không có quyền). Retry chúng gây hại: (1) nhân tải vô ích (mỗi request ×`max_attempts` lần gọi, amplification tăng mà success không tăng); (2) kéo dài thời gian trả lỗi cho client thêm backoff thay vì báo lỗi ngay để họ sửa; (3) với 401/403 còn có thể kích hoạt cơ chế chống brute-force của provider và khoá key, biến lỗi của một request thành sự cố của cả tenant; (4) làm bẩn tín hiệu breaker: lỗi do client bị tính là lỗi model và có thể mở breaker oan. Retry chỉ an toàn vì request chat ở đây là idempotent (không có side effect ngoài tiền token); với tool có side effect phải có idempotency key.

**B3.** Kịch bản `ratelimit`: ITPM 15k/key, mỗi request 72 input token (`gen_ai.usage.input_tokens` trong `results/baseline.spans.jsonl`), nên key `key-shop` chỉ chịu bền được ~15 000 / 72 / 60 ≈ 3,5 req/s trong khi shop gửi 8 req/s. Trong lab này `retry-after` luôn là 1 s (`max(1, round(wait))`). So sánh ba cách xử lý 429 (cùng policy cuối, chỉ khác hook retry):

| Cách xử lý 429 | success | good_rate | p95 TTFT (ms) | amp | Nguồn |
|---|---|---|---|---|---|
| Không retry 429 (trả lỗi ngay) | 0,8519 | 0,8519 | 156,2 | 1,111 | `results/b3/no_retry_429/chaos.json` |
| Retry ngay, bỏ qua `retry-after` | 0,8519 | 0,8519 | 231,9 | **1,556** | `results/b3/immediate_retry/chaos.json` |
| Chờ đúng `retry-after` (+jitter ≤ 0,1 s, trần 2 s) — **chọn** | **0,9383** | 0,8025 | 2 234,4 | 1,407 | `results/chaos.json` |

- Retry ngay là tệ nhất: success không tăng chút nào (bucket ITPM chưa kịp nạp) nhưng amplification 1,556 — đúng là tự DDoS provider.
- Chờ `retry-after` cứu success từ 0,8519 lên 0,9383 (+7 request trên 81), nhưng mỗi request được cứu chắc chắn có TTFT ≥ 1 s: 11 request thành công có TTFT > 800 ms (1 156–4 229 ms, `results/chaos-ratelimit.requests.jsonl`), nên p95 TTFT nhảy lên 2 234,4 ms và `good_rate` giảm nhẹ 0,8519 → 0,8025 (vài request bị kéo chậm theo, và latency shedding bị kích hoạt: 2 request `shed`).
- Fallback không giúp được ở đây: bucket ITPM tính **theo key**, không theo model, nên `fallback-small` cũng trả 429.

Lựa chọn của tôi: **tôn trọng `retry-after`, có trần 2 s**. Với agent CSKH, một câu trả lời chậm 1–2 s vẫn tốt hơn một lỗi (khách phải hỏi lại, tốn thêm token). Availability là SLO tiêu budget nhanh nhất (mỗi lỗi là 1/129 600 budget); một request chậm chỉ làm xấu đuôi latency. Trần 2 s đảm bảo không request nào bị treo vô hạn vì provider đòi chờ lâu; nếu `retry-after` > 2 s thì retry sớm cũng chỉ nhận 429 nữa, nên trong production sẽ đổi thành "nếu `retry-after` > trần thì trả lỗi ngay" (chưa cần trong lab vì `retry-after` luôn 1 s: lượt `results/b3/full_retry_after/chaos.json` với trần 30 s cho kết quả y hệt). Giải pháp gốc không nằm ở retry: 429 kéo dài nghĩa là **thiếu quota** — cần giới hạn theo token ở gateway (C3) và xin tăng ITPM/thêm key (D3), và nên cảnh báo riêng khi `reason = provider_429` tăng.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Capacity của `main-large`: 6 slot, thời gian phục vụ một request ở tải thấp W = 384,3 ms trung bình (`total_ms` trong `results/baseline.requests.jsonl`, gồm TTFT ~120 ms + 31 token × 8 ms). Theo Little, thông lượng tối đa ≈ 6 / 0,384 ≈ **15,6 req/s**.

- `tenant_rate_per_s = 10`: phải lớn hơn tải bình thường của một tenant (shop baseline 8 req/s, `results/baseline.json` success 1,0 với cấu hình này), nhưng nhỏ hơn hẳn capacity (~64% của 15,6) để một tenant không thể chiếm hết slot. Tổng 3 tenant × 10 = 30 req/s > capacity là **overbooking có chủ đích**: các tenant hiếm khi cùng đạt đỉnh, phần vượt thì `should_shed` lo.
- `tenant_burst = 20` = 2 s × rate: hấp thụ dao động Poisson của tải bình thường (8 req/s Poisson có những giây 12–14 request) mà không 429 oan; nhỏ hơn số request làm đầy hàng đợi trong ~1 s.
- `max_inflight = 12` = 6 slot đang decode + 6 chờ. Request thứ 12 chờ ~1 lượt phục vụ (~0,4 s) + TTFT ~0,12 s ≈ 0,5 s < 800 ms; vượt nữa thì request chắc chắn trễ SLO. Thêm một ngưỡng mềm: khi p95 TTFT gần đây > 720 ms (90% SLO), chỉ nhận tới 8 in-flight để hàng đợi rút.

Kết quả `results/fairness.json` (noisy 30 req/s + shop 5 req/s): noisy bị 186 request `429 tenant_rate_limit` và 11 request `shed`; shop không có 429 nào, chỉ 2 `shed`. `shop.good_rate` = **0,9444** (≥ 0,90), p95 TTFT 350,1 ms.

**C2.** So sánh trước/sau (`results/before/fairness.json` → `results/fairness.json`):

| | shop good_rate | shop p50 / p95 TTFT (ms) | noisy good_rate | noisy p95 TTFT (ms) | all good_rate |
|---|---|---|---|---|---|
| starter | 0,1111 | 6 720,0 / 9 735,0 | 0,0557 | 9 704,2 | 0,0616 |
| policy cuối | **0,9444** | 142,0 / 350,1 | **0,3541** | 447,6 | **0,4164** |

Starter "thành công" 100% request của shop (success 1,0) nhưng chỉ 11% đạt SLO: tải đến 35 req/s gấp đôi capacity 15,6 req/s, hàng đợi chung trong provider dài ra ~20 request mỗi giây, nên mọi request (kể cả của shop) chờ 6–10 s. Mỗi request trong hàng đợi đó vẫn chiếm một slot khi tới lượt, tức là **slot bị tiêu cho những câu trả lời đã trễ SLO** — goodput sụp. Little xác nhận: 313 request thành công có W trung bình 5 881,6 ms, tức trong hệ thống luôn có hàng trăm request.

Trả 503/429 ngay thì: (1) request bị từ chối tốn ~0 ms và không chiếm slot; (2) hàng đợi bị chặn ở 12 → mọi request được nhận đều xong trong SLO (W trung bình 438,2 ms cho 142 request được nhận); (3) client nhận tín hiệu rõ ràng để tự backoff hoặc chuyển sang batch, thay vì chờ 10 s rồi timeout. Kết quả nghịch lý nhưng đúng: **từ chối nhiều hơn lại phục vụ tốt nhiều hơn** — ngay cả noisy cũng có good_rate tăng từ 0,0557 lên 0,3541, và toàn hệ thống từ 0,0616 lên 0,4164. Token bucket còn đảm bảo người bị từ chối là tenant gây quá tải (noisy) chứ không phải shop.

**C3.** Gateway chạy 3 replica với token bucket trong bộ nhớ:

- Mỗi replica có bucket riêng → giới hạn thực của một tenant thành **3 × 10 = 30 req/s** (load balancer chia đều), tức gần gấp đôi capacity của provider: noisy lại đè được shop. Nếu LB chia lệch (sticky session, hash theo IP) thì giới hạn còn không đoán được; scale replica lên/xuống làm giới hạn đổi theo. `max_inflight` cũng thành 3 × 12 = 36 so với 6 slot thật.
- Bản production cần: (1) **bucket dùng chung trong Redis**, mỗi lần kiểm là một **script Lua nguyên tử** (đọc `tokens`, `ts`, nạp theo thời gian trôi, trừ, ghi lại, đặt TTL) để hai replica không cùng đọc "còn 1 token" rồi cùng trừ (race); hoặc thuật toán GCRA (`redis-cell`). (2) **Giới hạn theo token chứ không theo request**: một request 8k token đầu vào tốn quota provider gấp 100 lần request 72 token; ITPM của provider tính theo token, nên gateway phải trừ `input_tokens` ước lượng + `max_tokens` dự trữ trước khi gọi, rồi hoàn lại phần output chưa dùng sau khi stream xong (TPM in/out riêng). (3) Ngưỡng tổng theo **key provider** khớp ITPM, không chỉ theo tenant. (4) Quyết định khi Redis lỗi: fail-open với bucket cục bộ rate/N cho mỗi replica (giữ availability) thay vì chặn hết. (5) Admission control dựa trên tín hiệu chung (độ dài hàng đợi provider/`inflight` tổng) chứ không chỉ đếm cục bộ.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Goodput theo offered load (3 tenant chia đều, mỗi bậc 6 s):

| offered (req/s) | starter goodput | starter p95 TTFT | starter good_rate | policy goodput | policy p95 TTFT | policy good_rate |
|---|---|---|---|---|---|---|
| 4 | 3,5 | 152,9 | 1,0 | 3,5 | 151,8 | 1,0 |
| 8 | 6,33 | 182,7 | 1,0 | 6,33 | 183,1 | 1,0 |
| 12 | 11,83 | 377,6 | 1,0 | 11,83 | 382,1 | 1,0 |
| 16 | **17,33** | 680,6 | 0,9905 | **17,0** | 455,4 | 0,9714 |
| 20 | 8,17 | 1 389,0 | 0,4224 | 16,5 | 493,0 | 0,8534 |
| 24 | 9,17 | 2 879,0 | 0,3793 | 17,0 | 493,6 | 0,7034 |
| 28 | **3,0** | 4 862,1 | 0,1017 | **17,0** | 502,2 | 0,5763 |

Nguồn: `results/before/ramp.csv`, `results/ramp.csv`; `results/before/ramp_meta.json`: `first_step_below_slo_rps` 20, `max_goodput_rps` 17,33; `results/ramp_meta.json`: 16 và 17,0.

- **Starter**: đầu gối giữa 16 và 20 req/s. Đến 16 req/s vẫn đạt SLO (p95 680,6 ms) nhưng đã sát; qua 20 req/s goodput **sụp** từ 17,33 xuống 8,17 rồi 3,0 ở 28 req/s, p95 TTFT tăng 7 lần. Không có gì bị từ chối (success 1,0 mọi bậc) nên toàn bộ tải dư nằm trong hàng đợi provider.
- **Policy cuối**: `first_step_below_slo_rps` = 16 (sớm hơn) vì `good_rate` đếm request bị shed/429 là "không tốt" — từ 16 req/s policy bắt đầu từ chối phần vượt. Nhưng hình dạng đường cong thay đổi hẳn: goodput **đi ngang ở ~17 req/s** thay vì sụp, p95 TTFT không vượt 502,2 ms ở mọi bậc. Ở 28 req/s goodput 17,0 = 100% `max_goodput_rps` (≥ 80%). Đầu gối "goodput" (nơi thêm tải không thêm request tốt) vẫn ở ~16 req/s — đó là capacity vật lý của 6 slot, policy không tăng được capacity mà giữ hệ thống không rơi khỏi vách sau đầu gối.

**D2.** Kiểm Little `L = λ·W`:

- Thời gian phục vụ đo ở tải thấp: W ≈ 384,3 ms (`results/baseline.requests.jsonl`). Với S = 6 slot, thông lượng tối đa lý thuyết λ_max = S / W = 6 / 0,384 ≈ **15,6 req/s**.
- Đo được `max_goodput_rps` = 17,33 (starter) và 17,0 (policy) — cao hơn lý thuyết ~9–11%. Lý do: harness tính goodput = số request **đến** trong 6 s đạt SLO / 6, nhưng các request đến cuối bậc được xử lý xong sau mốc 6 s (thời gian xả hàng đợi ~0,4–0,7 s không tính vào mẫu số). 102 request thành công ở bậc 28 req/s (`ok` trong `results/ramp.csv`) chia cho 6 s + ~0,5 s xả ≈ 15,7 req/s, khớp S/W.
- Kiểm ngược bằng số in-flight: ở `results/fairness.json` policy nhận 142 request trong 10 s (λ = 14,2 req/s), W trung bình 438,2 ms → L = 14,2 × 0,438 ≈ 6,2 request trong hệ thống ≈ 6 slot: provider chạy sát đầy mà hàng đợi gần như trống. Với starter, λ ≈ 31,3 req/s (313 request) và W = 5,88 s → L ≈ 184: hệ thống không ở trạng thái dừng, hàng đợi phình liên tục, đúng là trên đầu gối.
- Hệ quả cho cấu hình: `max_inflight` = 12 = L tối đa cho phép; với λ ≈ 15,6 thì W ≤ 12 / 15,6 ≈ 0,77 s — vẫn dưới 800 ms. Đây là lý do chọn 12: lớn hơn thì cho phép W vượt 800 ms ngay ở capacity tối đa.

**D3.** Phục vụ 60 req/s trong SLO:

- **Provider `main-large`**: một replica 6 slot phục vụ tối đa ~15,6 req/s (D2); đo được giữ SLO tới 16 req/s nhưng p95 đã 680,6 ms (`results/before/ramp.csv`), còn ở 12 req/s p95 382,1 ms, good_rate 1,0 (`results/ramp.csv`). Chọn hệ số sử dụng mục tiêu ~75% → ~12 req/s/replica. 60 / 12 = **5 replica**, cộng 1 cho N+1 (mất một replica vẫn giữ SLO: 60 / 5 = 12 req/s/replica) → **6 replica** (36 slot).
- **Quota ITPM**: 60 req/s × 72 input token × 60 = 259 200 token/phút, mà mỗi key chỉ có 60 000 ITPM (`vlab/provider.py`) ≈ 13,9 req/s/key → cần ≥ 5 key (hoặc xin tăng quota), chọn 6 để có dư khi bùng nổ; nếu không, 429 sẽ là nút cổ chai trước cả slot.
- **Gateway**: một tiến trình gateway trong lab nhận 28 req/s ở bậc cao nhất (`results/ramp.csv`) và goodput khớp S/W của provider (D2), tức nút cổ chai là slot provider chứ không phải gateway; gateway chủ yếu chờ I/O. Giả định một replica chịu ổn ~20–25 req/s → 60 / 20 = 3, cộng N+1 → **4 replica gateway**, token bucket/inflight dùng chung qua Redis (C3), mỗi replica `max_inflight` = tổng/4.
- **Fallback** `fallback-small` (12 slot, nhanh gấp ~2 lần) cần ít nhất capacity bằng một replica `main-large` bị mất, để breaker mở không đẩy hết tải sang một model nhỏ quá tải.
- Giả định: tải 60 req/s là trung bình Poisson, prompt ~72 token, output 32 token như lab; nếu output dài hơn, W tăng tỉ lệ (32 token × 8 ms ≈ 2/3 thời gian phục vụ) và số replica tăng theo. Phải kiểm lại bằng ramp trên cụm thật.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ba luật trong `submission/alerts.json` (cửa sổ ngắn = 1/12 cửa sổ dài, theo SRE Workbook). % budget tiêu trong cửa sổ dài = burn × cửa sổ dài / 43 200 phút:

| Luật | severity | cửa sổ dài / ngắn | burn | % budget tiêu khi luật vừa bắn | Phát hiện sự cố (`results/alerts.json`) |
|---|---|---|---|---|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | 14,4 × 60 / 43 200 = **2%** trong 1 giờ (hết budget sau ~2 ngày) | `fast_burn` sau **34 phút** |
| `page-slow` | page | 360 / 30 phút | 6 | 6 × 360 / 43 200 = **5%** trong 6 giờ (hết budget sau 5 ngày) | `slow_burn` sau **273 phút** |
| `ticket-chronic` | ticket | 4 320 / 360 phút | 1 | 1 × 4 320 / 43 200 = **10%** trong 3 ngày (đúng tốc độ hết budget sau 30 ngày) | `chronic` sau **2 200 phút** |

`summary`: `fast_burn_paged` true, `slow_burn_paged` true, `chronic_ticketed` true, `chronic_paged` false, `blip_paged` false, `noise_pages` **0**.

Giải thích độ trễ phát hiện bằng cơ chế: cửa sổ dài chỉ vượt ngưỡng khi trung bình trong cả cửa sổ vượt, nên với sự cố có burn b, thời gian phát hiện ≈ ngưỡng / b × cửa sổ dài. `fast_burn` 25% lỗi = burn 25 → 14,4 / 25 × 60 ≈ 34,6 phút (đo 34). `slow_burn` 8% = burn 8 → 6 / 8 × 360 = 270 phút (đo 273). `chronic` 2% = burn 2 → 1 / 2 × 4 320 = 2 160 phút (đo 2 200). `blip` 30% trong 3 phút có burn 30 ở cửa sổ ngắn 5 phút (30 × 3 / 5 = 18 > 14,4) nhưng cửa sổ dài 1 giờ chỉ 30 × 3 / 60 = 1,5 → không page, đúng vì nó chỉ tiêu 0,29% budget (`budget_consumed` 0,0029). Cửa sổ ngắn có vai trò ngược lại: khi sự cố hết, burn 5 phút rơi xuống ngay nên cảnh báo tự tắt thay vì kêu thêm 1 giờ. Luật ticket ở 1× không page vì 2% lỗi không cần đánh thức ai lúc 2 giờ sáng, nhưng nếu để 3 ngày sẽ mất 19,13% budget (`chronic.budget_consumed` 0,1913) — đủ lớn để phải có người xử lý trong giờ hành chính.

**E2.** Runbook — cảnh báo `page-fast` (burn > 14,4 ở cả 1 h và 5 m)

*Ý nghĩa*: đang tiêu ≥ 2% error budget mỗi giờ; giữ nguyên tốc độ thì hết budget 30 ngày trong ~2 ngày. Mục tiêu: giảm lỗi người dùng thấy trong 15 phút, chẩn đoán sau.

1. **Xác nhận (0–5 phút)**: ack page. Mở dashboard SLO: tỉ lệ lỗi 5 m/1 h, TTFT p95, request rate theo tenant. Kiểm tra cảnh báo có thật (không phải lỗi pipeline metric): số request có tăng/giảm bất thường không.
2. **Khoanh vùng bằng log JSON** (`*.requests.jsonl`, mỗi request một dòng): nhóm theo `status` + `reason`:
   - `provider_503` / `provider_504` trên `model = main-large` → provider chính lỗi/timeout;
   - `provider_429` → hết quota ITPM của key;
   - `breaker_open` → breaker đã mở, xem `fallback`/`model` có chuyển sang `fallback-small` không;
   - `shed` / `tenant_rate_limit` → gateway đang tự bảo vệ vì quá tải; nhóm theo `tenant` để tìm tenant ồn;
   - `attempts` cao (≥ 3) → retry đang khuếch đại tải.
   Dùng span (`gen_ai.request.model` vs `gen_ai.response.model`, `http.response.status_code`, `app.tenant`, `app.attempts`) và `correlation_id` để lần một request cụ thể.
3. **Giảm thiểu, theo thứ tự (mỗi bước xong đợi 5 phút xem cửa sổ ngắn có hạ không)**:
   1. Lỗi do `main-large` (503/504) mà `fallback_share` ≈ 0: **bật/kiểm `fallback_model`**, hạ `breaker_failure_threshold` để chuyển sang `fallback-small` sớm. Báo nhóm sản phẩm là đang chạy chế độ degrade.
   2. Một tenant chiếm phần lớn request: **siết bucket tenant đó** (`tenant_rate_per_s`/`tenant_burst`), báo chủ tenant.
   3. `attempts` trung bình tăng mạnh: **giảm `max_attempts`** xuống 2 để cắt khuếch đại; kiểm amplification = provider calls / request.
   4. Lỗi `provider_429`: chuyển batch sang khung giờ thấp điểm, tạm hạ `max_tokens`, liên hệ provider xin tăng ITPM.
   5. Vừa có deploy/đổi cấu hình gateway trong 2 giờ trước: **rollback** ngay, chẩn đoán sau.
4. **Escalate**: sau 15 phút không giảm được burn, hoặc cả hai model cùng lỗi (fallback cũng 5xx) → gọi incident commander + liên hệ provider (mở ticket kèm `correlation_id`, thời điểm, tỉ lệ 503). Budget đã tiêu > 10% trong sự cố → báo trưởng nhóm sản phẩm.
5. **Đóng**: khi cửa sổ 5 m về dưới ngưỡng và cảnh báo tự tắt, theo dõi thêm 30 phút thấy lỗi về mức nền (~0,1%), hoàn tác các biện pháp tạm (bucket, `max_attempts`) theo từng bước. Ghi lại budget đã tiêu và mở postmortem nếu tiêu > 2% budget.

**E3.** Postmortem sự cố `fast_burn` (mô phỏng, không đổ lỗi)

*Tóm tắt*: trong 60 phút từ phút 7 800 của chu kỳ 30 ngày (ngày 5, 10:00 giờ mô phỏng, giờ cao điểm 300 req/phút), 25% request của agent CSKH trả lỗi. Cảnh báo `page-fast` bắn sau 34 phút. Sự cố tiêu **4,66%** error budget 30 ngày (`results/alerts.json`, `fast_burn.budget_consumed` 0,0466).

*Tác động*: khoảng 1/4 khách hỏi agent trong 1 giờ cao điểm nhận lỗi và phải hỏi lại; budget còn lại của tháng giảm 4,66%.

*Timeline* (phút từ đầu sự cố; mốc 0 và 34 lấy từ `results/alerts.json`, các mốc sau là giả định để minh hoạ quy trình):

- +0: tỉ lệ lỗi tăng từ nền 0,1% lên 25%.
- +34: `page-fast` bắn (burn 1 h vượt 14,4). On-call nhận page.
- +40 (giả định): log cho thấy lỗi là `provider_503` trên `main-large`, `attempts` = 1, `fallback` = false.
- +48 (giả định): phát hiện cấu hình gateway mới deploy sáng đó có `max_attempts` = 1 và `fallback_model` = null; rollback cấu hình.
- +55 (giả định): lỗi về mức nền; +60: provider hết sự cố; cảnh báo tự tắt sau khi cửa sổ 5 m hạ.

*Nguyên nhân gốc (giả định)*: provider `main-large` lỗi 503 một phần (25% request). Lỗi tạm thời này lẽ ra được retry + fallback hấp thụ — đo trong lab, cùng loại lỗi 20% 503: không retry/fallback chỉ đạt success 0,7681 (`results/before/chaos.json`), có retry + fallback đạt 1,0 (`results/chaos.json`). Nhưng một thay đổi cấu hình đã vô tình đưa gateway về chế độ không retry, không fallback, và quy trình deploy cấu hình không có bước nào kiểm điều này. Đây là lỗ hổng quy trình, không phải lỗi của người deploy.

*Điều làm tốt*: cảnh báo multiwindow bắt đúng sự cố, không page nhầm trong 30 ngày (`noise_pages` 0); log có `reason`, `attempts`, `fallback` nên chẩn đoán nhanh; rollback cấu hình đơn giản.

*Cần cải thiện*: 34 phút để phát hiện là dài với sự cố 25% lỗi (đã tiêu phần lớn budget của sự cố trước khi có người biết); không có chaos test chặn cấu hình resilience sai trước khi deploy; không có cảnh báo trực tiếp trên tỉ lệ lỗi theo model.

*Action items*:

| # | Việc | Chủ sở hữu | Hạn |
|---|---|---|---|
| 1 | Thêm `lab.py chaos` (errors/outage) vào CI cho mọi thay đổi `policy.py`/cấu hình gateway; chặn merge nếu success < 0,97 | Platform/SRE (Tuấn Anh) | 1 tuần |
| 2 | Thêm luật page burn 14,4 nhưng cửa sổ dài 30 m / ngắn 3 m chỉ cho tỉ lệ lỗi > 10% để rút thời gian phát hiện | SRE on-call lead | 2 tuần |
| 3 | Dashboard `fallback_share`, `amplification`, lỗi theo `gen_ai.response.model` | Observability | 2 tuần |
| 4 | Canary cấu hình gateway (5% lưu lượng trong 15 phút) trước khi bật toàn bộ | Platform | 1 tháng |
| 5 | Thoả thuận với provider kênh báo sự cố + status page | Trưởng nhóm sản phẩm | 1 tháng |

## Ghi chú dùng AI

Có dùng AI: **Claude Code (Claude Opus 5.5)** trong VS Code. AI đã: đọc đề, harness (`lab.py`, `vlab/`) và đề xuất cách cài đặt các hook trong `submission/policy.py`; chạy sweep tham số (`tenant_rate_per_s`, `tenant_burst`, `max_inflight`, cách xử lý 429) bằng chính `lab.py --policy ... --out ...`; phát hiện lỗi treo loopback trên Windows host và đề xuất đo trong container Linux; viết `submission/alerts.json` theo ngưỡng chuẩn của SRE Workbook; soạn nháp toàn bộ REPORT này. Tôi không sửa tệp frozen nào và không sửa tay `results/`. Cách tôi kiểm tra lại: mọi số trong báo cáo được đối chiếu với tệp trong `results/` (các bảng được trích bằng script Python đọc trực tiếp JSON/CSV/JSONL); tự tính lại p95 TTFT (A2), các phép tính budget (A3, E1) và Little (D2) bằng tay; chạy `python -m labkit` để kiểm hình thức. Không đưa key hay token nào vào prompt.
