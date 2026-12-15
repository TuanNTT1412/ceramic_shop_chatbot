# Lõi phân tích câu hỏi và Hybrid Retrieval

`app.question.build_context(question, mode=None, conversation=None)` trả về context tuần tự hóa được thành JSON. `conversation={"subject": "..."}` hỗ trợ tham chiếu như “loại này” từ caller. Context gồm phân tích, trạng thái từng nguồn, điều kiện bắt buộc, sở thích, kết quả catalog và bằng chứng có dẫn chứng. Caller có thể dùng context này làm đầu vào cho bước sinh câu trả lời.

| Thành phần | Mã nguồn |
| --- | --- |
| Nhận diện intent, ngân sách và thực thể | `app/query_analysis.py`, `app/intent_llm.py` |
| Lexical, tra cứu claim, phong thủy và RRF | `app/knowledge_retrieval.py`, `app/lunar_year.py` |
| Vector Search chính thức | `app/retrieval.py`, `app/embedding.py` |
| Product KG và xác minh catalog | `app/catalog_retrieval.py`, `pipelines/product_graph/queries.py` |
| Điều phối và context | `app/question.py` |

## Phân tích và điều phối

`INTENT_MODE=hybrid` (mặc định) và `llm` gọi một lần provider đã cấu hình cho mỗi lượt cần phân tích, kèm tối đa ba lượt gần nhất đã ẩn dữ liệu định danh và tóm tắt hội thoại. Lời chào đơn giản và `rule` dùng quy tắc. Code xác minh bộ lọc giá, tồn kho và thuộc tính trên dữ liệu hiện hành. Sở thích suy ra chỉ dùng để xếp hạng sau khi ánh xạ vào giá trị catalog có thật. OpenAI Responses API tr? l?i ?? ph?n lo?i. Ch? ?? hybrid gi? d? ph?ng b?ng quy t?c cho c?c tr??ng h?p ?? d? ki?n. Xem [cấu hình provider](chat-runtime.md).

Từ vựng lấy từ Domain KG release và snapshot qua Internal HTTP API của Catalog. Lexical dùng biến thể BM25 trên văn bản Unicode đã chuẩn hóa, kèm alias và cụm từ. Domain kết hợp lexical, GTE và claim có nguồn qua RRF theo từng intent. Graph dùng mẫu Cypher có tham số và giữ polarity, scope, conditions, answerConstraints cùng locator. Tra cứu Can Chi và Nạp Âm dùng các claim PT03. Ngày sinh dương lịch dùng mốc Tết theo UTC+7, trong khoảng năm tham chiếu PT03. Khi chỉ có năm, kết quả ghi rõ giả định sau Tết. Màu phong thủy được trình bày theo quy chiếu truyền thống. [Lịch Việt của Hồ Ngọc Đức](https://www.xemamlich.uhm.vn/histcal.html)

Kết quả Product KG được đối chiếu với snapshot Catalog, bao gồm cả ứng viên mới chưa có trong KG. Giá biến thể tham chiếu trong lượt hỏi tiếp được kiểm tra qua API tra cứu biến thể của Catalog. Tồn kho được xác minh theo ID biến thể qua Inventory API của Order. Tồn bằng 0 là kết quả đã xác minh. Nếu thiếu bản ghi tồn hoặc kết nối thất bại, tồn kho được coi là chưa xác minh. Điều kiện loại men, màu và các thuộc tính cấp VARIANT cùng khớp trên một Variant. Thuộc tính cấp PRODUCT khớp trên Product tương ứng. Kết quả hiển thị giá VND, tồn kho, ảnh và URL `/products/:id`. Nếu thiếu thuộc tính, thông tin này vẫn để trống. Với điều kiện loại trừ hoặc lựa chọn chưa rõ, context yêu cầu làm rõ.

Policy lexical đọc nội dung đang công bố qua Internal HTTP API của Policy. Dense dùng index chính sách và tìm trên nội dung công bố hiện tại bằng cùng encoder khi index thiếu hoặc chưa khớp. Code giới hạn theo mã chính sách được hỏi và kiểm tra lại snapshot trước khi trả dẫn chứng. Khi thiếu bản công bố, context nêu trạng thái và hướng dẫn liên hệ cửa hàng.

Các pipeline dựng và kiểm chứng Product KG và Policy Vector Index đọc dữ liệu nghiệp vụ qua Internal HTTP API của Catalog, Order và Policy. Khi consumer projection chạy, nó nhận sự kiện Catalog hoặc Policy qua RabbitMQ, lấy snapshot có version qua Internal HTTP API, rồi cập nhật Neo4j cùng checkpoint trước khi ACK. Luồng truy xuất trực tuyến tiếp tục dùng các API nghiệp vụ hiện tại.

~~~powershell
@'
import json
from app.question import build_context
result = build_context("Shop co thanh toan COD khong?")
print(json.dumps(result, ensure_ascii=False, indent=2))
'@ | .\.venv-embedding\Scripts\python.exe -
~~~

Các khóa provider và cấu hình Internal HTTP API nằm trong `.env` của Python. Mẫu Cypher do code định sẵn. Profile embedding và hai index dùng cấu hình nhiệm vụ 16B.
