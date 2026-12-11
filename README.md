# Chatbot bán gốm sứ

Dự án khởi tạo cho chatbot tư vấn bán gốm sứ. Bản tham khảo nằm trong thư mục cùng cấp `ceramic_shop_chatbot_old/`.

## Cài đặt trên Windows

Cần Git, Python **3.14 x64** và PowerShell. Clone repository chatbot vào thư mục tự chọn. Dùng `.env.example` để đối chiếu các biến cần có trong `.env` ở gốc repository. Các gói KB và Domain KG được đọc từ `data/releases/`, còn Neo4j Aura cung cấp graph và hai index vector đã xây sẵn.

```powershell
# Thay URL_REPOSITORY_CHATBOT bằng URL repository bạn được cấp.
git clone "URL_REPOSITORY_CHATBOT" ceramic_shop_chatbot
cd ceramic_shop_chatbot
# Đặt tệp .env được cấp riêng ở thư mục này.
.\scripts\setup.ps1
```

`setup.ps1` tạo hoặc dùng lại `.venv-embedding`, cài dependencies từ `requirements-embedding.txt` và PyTorch 2.15.0 CPU. Script đọc cấu hình triển khai tại chỗ, đối chiếu hash của cả 45 tệp trong hai release, kiểm hợp đồng của manifest vector và chuẩn bị cache GTE multilingual-base tại revision `6dde5e2ebcac02a5459a3cf310346901fa1dc8ff`. Script kiểm mở tokenizer và model bằng bộ nạp local của runtime. Những tệp model có sẵn tại đúng revision được dùng lại. Lần cài đầu cần truy cập PyPI, kho wheel CPU của PyTorch và Hugging Face.

Nếu Python Launcher chưa nhận bản Python đã cài, dùng `.\scripts\setup.ps1 -Python <đường-dẫn-python.exe>`. Sau khi cài, `.\scripts\setup.ps1 -VerifyOnly` kiểm môi trường, release và cache tại chỗ. Giữ cấu hình Aura, embedding và provider LLM đang triển khai. Điền `CATALOG_SERVICE_URL`, `ORDER_SERVICE_URL` và `POLICY_SERVICE_URL` bằng URL trực tiếp của từng service, cùng `INTERNAL_SERVICE_KEY` mà các service đó sử dụng. `CHATBOT_INTERNAL_SECRET` phải khớp Ceramic Assistant JavaScript. Biến môi trường của tiến trình có độ ưu tiên khi ứng dụng nạp cấu hình.

Nếu PowerShell đang dùng chính sách `Restricted`, có thể mở một phiên `PowerShell.exe -NoProfile -ExecutionPolicy RemoteSigned` (hoặc `pwsh` với cùng tham số) để chạy script local theo chính sách của máy.

Khởi động Catalog, Order và Policy từ repository Microservices. Chạy FastAPI trong một cửa sổ PowerShell riêng:

```powershell
.\scripts\start-chatbot.ps1
```

FastAPI dùng cổng 8019 mặc định hoặc `CHATBOT_PORT` đã cấu hình. Kết nối Aura dùng TLS và CA bundle của certifi qua cấu hình sẵn có. Nhấn **Ctrl+C** để dừng FastAPI. Worker polling PostgreSQL cũ đã bị vô hiệu hóa trong script và CLI. Logic projection và checkpoint được giữ cho giai đoạn RabbitMQ. Từ khi tắt worker, Product KG và Policy Vector Index không tự cập nhật theo sự kiện mới. Runtime vẫn kiểm tra dữ liệu sản phẩm và chính sách công bố qua HTTP.

Nếu dùng giao diện web của hệ thống, cấu hình backend Node kết nối đúng FastAPI bằng `CHATBOT_SERVICE_URL` và cùng `CHATBOT_INTERNAL_SECRET`. Bộ cài chatbot sử dụng release và index vector hiện có, nên quy trình vận hành trên máy mới chỉ cần các bước ở mục này. Các quy trình dựng lại dữ liệu bên dưới dành cho phát triển và tái tạo.

## Cấu trúc

- `app/` chứa mã ứng dụng. `pipelines/` chứa mã xử lý dữ liệu.
- `data/raw/` chứa bản gốc theo bốn nhóm `knowledge/`, `care/`, `consultation/` và `feng_shui/`.
- `data/processed/` và `data/releases/` dành cho dữ liệu đã xử lý và các bản phát hành dữ liệu.
- `evaluation/`, `artifacts/`, `tests/`, `docs/` và `scripts/` dành cho đánh giá, kết quả chạy, kiểm thử, tài liệu và tập lệnh.

## Danh mục nguồn RAW

`data/sources.json` ghi nhận 12 file được sao chép từ Downloads. Trường `file` là đường dẫn tương đối từ thư mục gốc của project và `fileSize` tính theo byte. `registeredAt` ghi thời điểm đăng ký theo UTC+07:00. `collectedAt` là `null` khi chưa có bằng chứng về thời điểm thu thập.

Trạng thái `verified` xác nhận file đúng định dạng, PDF có thể mở hoặc HTML chứa bài viết dự kiến, và SHA-256 trùng file gốc. URL của HTML lấy từ thẻ canonical. URL tải PDF lấy từ thông tin tải xuống đi kèm bản Downloads.

| Mã | Nhóm tri thức |
| --- | --- |
| K01 | Kiến thức cơ bản về gốm sứ |
| K02 | Sử dụng và bảo quản |
| K03 | Phong cách và thẩm mỹ |
| K04 | Nguyên tắc lựa chọn đồ gốm theo nhu cầu và mục đích sử dụng |
| K05 | Phong thủy và ngũ hành |

## Document Extraction

Đã trích xuất 12 nguồn chính thức gồm 10 HTML và hai PDF KT05, PT01. Nhóm K01 dùng KT05 và KT06. KT03 được lưu trong archive theo quyết định tuyển chọn nguồn vì chất lượng bản scan và chi phí OCR vượt phạm vi kiến thức cơ bản.

Chạy toàn bộ bằng `python -m pipelines.extraction.document_batch` từ môi trường `.venv` của project. Kết quả chốt gồm 1.185 record và 19/19 kiểm thử đạt. [Tài liệu Document Extraction](docs/document-extraction.md) · [Báo cáo tổng hợp](artifacts/extraction/document_extraction_summary.json)

## Data Cleaning và Knowledge Filtering

Chạy `python -m pipelines.filtering.run --clean --verify-repeatability` để xử lý 12 nguồn và kiểm tra tính tái lập. Filtering v3 có 1.214 quyết định trên 1.185 record đã cleaning. [Hiệu chỉnh v3](docs/data-cleaning-and-filtering.md#hiệu-chỉnh-có-chọn-lọc-phiên-bản-3) · [Báo cáo Cleaning](artifacts/cleaning/cleaning_summary.json) · [Báo cáo Filtering](artifacts/filtering/filtering_summary.json) · [So sánh và ma trận độ phủ v2](artifacts/filtering/filtering_review_report.json)

## Knowledge Base dạng văn bản

Filtering v3 tạo đầu vào cho KB `kb-v1-b60a14119e27e7f770ed`, gồm 208 chunk với độ phủ 228/228 record SELECTED. Từ môi trường `.venv`, chạy `python -m pipelines.chunking.run --verify-repeatability --run-tests`. Dùng tệp tokenizer cục bộ đã ghim theo [thiết kế và hướng dẫn chạy](docs/knowledge-base-and-chunking.md). [Thống kê Chunking](artifacts/chunking/chunk_statistics.csv) · [Kiểm tra chất lượng](artifacts/chunking/chunking_quality_report.json)

## Domain Knowledge Graph

`kg-v1-3316b40e76112304ccd0` chứa 155 thực thể chuyên ngành và 241 claim có bằng chứng từ KB đã ghim. Chạy `python -m pipelines.knowledge_graph.run build --verify-repeatability --run-tests` để dựng và xuất JSONL, Cypher. [Thiết kế và lệnh Neo4j](docs/domain-knowledge-graph.md) · [Thống kê KG](artifacts/knowledge_graph/extraction_summary.json) · [Đối chiếu đa nguồn](artifacts/knowledge_graph/fusion_report.json) · [Kiểm chứng Neo4j](artifacts/knowledge_graph/neo4j_roundtrip.json)

## Vector Index Neo4j

GTE multilingual-base tạo vector 768 chiều cho KB và nội dung chính sách đang công bố. [Thiết kế và hướng dẫn vận hành](docs/vector-index.md) · [Manifest](artifacts/vector_index/manifest.json)

## Hybrid Intent Recognition và Hybrid Retrieval

`app.question.build_context()` phân tích câu hỏi tiếng Việt và trả context có dẫn chứng từ KB, Neo4j và dữ liệu nghiệp vụ hiện hành. Runtime và các pipeline dựng, kiểm chứng Product KG và Policy Vector Index đọc dữ liệu qua Internal HTTP API của Catalog, Order và Policy. Các luồng này không cần kết nối trực tiếp PostgreSQL Monolith. Worker polling Outbox cũ đã bị vô hiệu hóa và chờ tích hợp RabbitMQ. [Thiết kế và cách gọi](docs/hybrid-retrieval.md)

## Lõi chatbot nhiều lượt

`app.chat.chat()` nhận câu hỏi, generation model và state của một cuộc hội thoại, rồi trả câu trả lời có dẫn chứng và product card. [Entry point và cấu hình](docs/chat-runtime.md)
