# Lõi chatbot Gốm sứ Hữu Nhật

`app.chat.chat(question, model=None, conversation=None)` chạy Hybrid Retrieval hiện có, gọi model trả lời khi có bằng chứng và trả dữ liệu cấu trúc cho lớp API. Dropdown nhận model generation của provider đang hoạt động từ `generation_models()`.

| Module | Trách nhiệm |
| --- | --- |
| `app/chat.py` | Entry point, chọn model, gọi retrieval và trả response |
| `app/openai_responses.py` | Gọi OpenAI Responses API với Structured Outputs, timeout và phân loại lỗi |
| `app/llm_provider.py` | Kiểm tra cấu hình OpenAI và quản lý danh sách model generation |
| `app/conversation.py` | Kế thừa và đổi điều kiện, tra lại biến thể theo ID, giữ state riêng cho mỗi cuộc hội thoại |
| `app/answer.py` | Tạo prompt giới hạn, xác thực ID dẫn chứng và kết xuất câu trả lời có căn cứ |

## Cách gọi và response

~~~python
from app.chat import chat, generation_models

first = chat("Tìm bình men rạn dưới 700 nghìn còn hàng")
second = chat("Tăng ngân sách lên 800 nghìn",
              model="gpt-5.6-luna",
              conversation=first["conversationState"])
models = generation_models()
~~~

Response gồm `answer`, `citations`, `products`, `requestedModel`, `usedModel`, `conversationState`, `status`, `clarification` và `warnings`. Product card có ID, giá VND, tồn kho, thuộc tính, ảnh và URL lấy từ bản ghi đã đối chiếu. Ứng dụng gọi giữ một state riêng cho từng cuộc hội thoại. Lượt mới truyền `None`. Đổi generation model trong cùng lượt nối tiếp giữ nguyên điều kiện và lịch sử. Ở bước tích hợp API, state cần được giữ ở phía máy chủ và gắn với cuộc hội thoại đã xác thực.

LLM sinh từng ý tiếng Việt trong `points`, kèm ID và trích đoạn nguyên văn làm căn cứ. `grounded_output()` bỏ cả ý khi ID hoặc trích đoạn sai, khi diễn đạt thêm số liệu hoặc khi kiểm tra từ khóa, phủ định và phạm vi phát hiện mâu thuẫn. Đây là kiểm tra bảo thủ, chưa xác minh được mọi diễn giải ngữ nghĩa. Giá, tồn kho, định danh biến thể và URL lấy từ catalog hiện hành. Phần chính sách và kết quả Can Chi, Nạp Âm, Ngũ hành dùng trực tiếp đoạn công bố hoặc claim KG đã đối chiếu.

Danh sách vừa hiển thị lưu theo thứ tự ID để hiểu tham chiếu như “cái thứ hai”. Lượt hỏi nối tiếp gửi một số câu hỏi gần đây đã lọc thông tin riêng tư để nhận diện tham chiếu. Câu trả lời cũ không được dùng làm bằng chứng. Sản phẩm đang trao đổi được đối chiếu lại qua Catalog và Order. Tồn bằng 0 là kết quả đã xác minh. Thiếu bản ghi tồn hoặc lỗi HTTP được xử lý như nguồn dữ liệu chưa xác minh. Các đoạn lớn vượt ngân sách bị bỏ nguyên khối để giữ điều kiện áp dụng.

## Cấu hình

`CHAT_LLM_PROVIDER=openai` là cấu hình được hỗ trợ. Đặt `OPENAI_API_KEY` trong `.env` gốc chatbot hoặc môi trường của tiến trình FastAPI. `OPENAI_INTENT_MODEL` và `OPENAI_GENERATION_MODEL` mặc định là `gpt-6-luna`. Biến tiến trình có ưu tiên khi trùng với biến trong tệp.

`GET /internal/models` công bố `gpt-6-luna`, `gpt-5.6-luna` và `gpt-4.1-mini` theo thứ tự hiển thị. Model generation lưu theo hội thoại. Khi model cũ nằm ngoài danh sách, chọn lại trong ô nhập để giữ lịch sử và state. Intent dùng cấu hình riêng. Cả hai bước dùng JSON Schema qua Responses API. [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)
