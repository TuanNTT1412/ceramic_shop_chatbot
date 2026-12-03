# Lõi chatbot Gốm sứ Hữu Nhật

`app.chat.chat(question, model=None, conversation=None)` chạy Hybrid Retrieval hiện có, gọi model trả lời khi có bằng chứng và trả dữ liệu cấu trúc cho lớp API. `generation_models()` trả sáu model cho dropdown. Danh sách được kiểm tra qua Models API ngày 03/12/2026. [OpenRouter Models API](https://openrouter.ai/api/v1/models)

| Module | Trách nhiệm |
| --- | --- |
| `app/chat.py` | Entry point, chọn model, gọi retrieval và trả response |
| `app/openrouter.py` | Transport OpenRouter dùng chung cho intent và generation, timeout, retry và phân loại lỗi |
| `app/conversation.py` | Kế thừa và đổi điều kiện, tra lại biến thể theo ID, giữ state riêng cho mỗi cuộc hội thoại |
| `app/answer.py` | Tạo prompt giới hạn, xác thực ID dẫn chứng và kết xuất câu trả lời có căn cứ |

## Cách gọi và response

~~~python
from app.chat import chat, generation_models

first = chat("Tìm bình men rạn dưới 700 nghìn còn hàng")
second = chat("Tăng ngân sách lên 800 nghìn",
              model="google/gemma-4-26b-a4b-it:free",
              conversation=first["conversationState"])
models = generation_models()
~~~

Response gồm `answer`, `citations`, `products`, `requestedModel`, `usedModel`, `conversationState`, `status`, `clarification` và `warnings`. Product card có ID, giá VND, tồn kho, thuộc tính, ảnh và URL lấy từ bản ghi đã đối chiếu. Ứng dụng gọi giữ một state riêng cho từng cuộc hội thoại. Lượt mới truyền `None`. Đổi generation model trong cùng lượt nối tiếp giữ nguyên điều kiện và lịch sử. Ở bước tích hợp API, state cần được giữ ở phía máy chủ và gắn với cuộc hội thoại đã xác thực.

LLM sinh từng ý tiếng Việt trong `points`, kèm ID và trích đoạn nguyên văn làm căn cứ. `grounded_output()` bỏ cả ý khi ID hoặc trích đoạn sai, khi diễn đạt thêm số liệu hoặc khi kiểm tra từ khóa, phủ định và phạm vi phát hiện mâu thuẫn. Đây là kiểm tra bảo thủ, chưa xác minh được mọi diễn giải ngữ nghĩa. Giá, tồn kho, định danh biến thể và URL lấy từ catalog hiện hành. Phần chính sách và kết quả Can Chi, Nạp Âm, Ngũ hành dùng trực tiếp đoạn công bố hoặc claim KG đã đối chiếu.

Danh sách vừa hiển thị lưu theo thứ tự ID để hiểu tham chiếu như “cái thứ hai”. Lượt hỏi nối tiếp gửi một số câu hỏi gần đây đã lọc thông tin riêng tư để nhận diện tham chiếu. Câu trả lời cũ không được dùng làm bằng chứng. Sản phẩm đang trao đổi được đối chiếu lại trong PostgreSQL. Các đoạn lớn vượt ngân sách bị bỏ nguyên khối để giữ điều kiện áp dụng.

## Cấu hình

`OPENROUTER_API_BASE_URL` và `OPENROUTER_API_KEY` dùng chung. `INTENT_MODEL` và `INTENT_MODE` cấu hình độc lập với `GENERATION_MODEL`. Generation mặc định dùng `nvidia/nemotron-3-ultra-550b-a55b:free`. Intent mặc định dùng `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`. Cấu hình generation gồm `GENERATION_TIMEOUT_SECONDS`, `GENERATION_MAX_OUTPUT_TOKENS`, `GENERATION_RETRIES`, `CHAT_HISTORY_TURNS` và `CHAT_CONTEXT_CHARS`.

Để bật fallback, đặt `GENERATION_FALLBACK_MODEL` thành đúng một ID miễn phí trong danh sách. Mặc định để trống. Model hỗ trợ JSON Schema nhận schema qua `response_format`. Các model còn lại nhận hướng dẫn JSON trong prompt và được kiểm tra bằng cùng validator. Generation trên NVIDIA yêu cầu mức reasoning thấp và loại reasoning khỏi phản hồi. Retry chỉ xảy ra với lỗi tạm thời và chỉ chờ tối đa 3 giây cho mỗi lần. Giới hạn chung của tài khoản hoặc thời gian chờ dài được trả về dưới dạng trạng thái lỗi. `usedModel` ghi model đã trả nội dung. Xem các khóa an toàn trong [cấu hình mẫu](../.env.example).
