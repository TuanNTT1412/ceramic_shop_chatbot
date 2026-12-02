# Chatbot bán gốm sứ

Dự án khởi tạo cho chatbot tư vấn bán gốm sứ. Bản tham khảo nằm trong thư mục cùng cấp `ceramic_shop_chatbot_old/`.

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
