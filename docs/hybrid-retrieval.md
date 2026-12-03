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

`INTENT_MODE=hybrid` dùng quy tắc cho lời chào và câu rõ ý. Câu đa ý, gián tiếp, dài hoặc mơ hồ gọi một lần OpenRouter bằng `INTENT_MODEL`. `rule` chỉ dùng quy tắc. `llm` ưu tiên phân tích qua provider và vẫn kiểm tra ràng buộc bằng quy tắc. LLM trả JSON đã giới hạn trường và loại giá trị. Cụm dẫn chiếu phải có trong câu hỏi. Khái niệm suy ra chỉ xếp hạng như sở thích sau khi ánh xạ được vào một giá trị catalog có thật. Giá, toán tử, tồn kho và thuộc tính nêu rõ do code giữ. Khi provider lỗi, câu rõ điều kiện vẫn được xử lý bằng quy tắc. Câu thiếu căn cứ nhận `needs_clarification`. [OpenRouter Chat API](https://openrouter.ai/docs/api-reference/chat-completion)

Từ vựng lấy từ Domain KG release và snapshot catalog PostgreSQL. Lexical dùng biến thể BM25 trên văn bản Unicode đã chuẩn hóa, kèm alias và cụm từ. Domain kết hợp lexical, GTE và claim có nguồn qua RRF theo từng intent. Graph dùng mẫu Cypher có tham số và giữ polarity, scope, conditions, answerConstraints cùng locator. Tra cứu Can Chi và Nạp Âm dùng các claim PT03. Ngày sinh dương lịch dùng mốc Tết theo UTC+7, trong khoảng năm tham chiếu PT03. Khi chỉ có năm, kết quả ghi rõ giả định sau Tết. Màu phong thủy được trình bày theo quy chiếu truyền thống. [Lịch Việt của Hồ Ngọc Đức](https://www.xemamlich.uhm.vn/histcal.html)

Kết quả Product KG được đối chiếu với snapshot PostgreSQL chỉ đọc. SQL lấy cả ứng viên mới chưa có trong KG. Điều kiện loại men, màu và các thuộc tính cấp VARIANT cùng khớp trên một Variant. Thuộc tính cấp PRODUCT khớp trên Product tương ứng. Kết quả hiển thị giá VND, tồn kho, ảnh và URL `/products/:id`. Nếu thiếu thuộc tính, thông tin này vẫn để trống. Với điều kiện loại trừ hoặc lựa chọn chưa rõ, context yêu cầu làm rõ.

Policy lexical đọc nội dung công bố từ PostgreSQL. Dense dùng index chính sách và cơ chế fallback PostgreSQL của nhiệm vụ 16. Code giới hạn theo mã chính sách được hỏi và kiểm tra lại snapshot trước khi trả dẫn chứng. Khi thiếu bản công bố, context nêu trạng thái và hướng dẫn liên hệ cửa hàng.

~~~powershell
@'
import json
from app.question import build_context
result = build_context("Shop co thanh toan COD khong?")
print(json.dumps(result, ensure_ascii=False, indent=2))
'@ | .\.venv-embedding\Scripts\python.exe -
~~~

Các khóa provider nằm trong `.env`. OpenRouter chỉ nhận câu hỏi phân tích, cùng tham chiếu đối tượng được caller cung cấp nếu có. SQL/Cypher do code định sẵn. Profile embedding và hai index dùng cấu hình nhiệm vụ 16B.
