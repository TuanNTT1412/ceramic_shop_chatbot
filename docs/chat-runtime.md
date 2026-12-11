# Lõi chatbot Gốm sứ Hữu Nhật

`app.chat.chat(question, model=None, conversation=None)` chạy Hybrid Retrieval hiện có, gọi model trả lời khi có bằng chứng và trả dữ liệu cấu trúc cho lớp API. Dropdown nhận model generation của provider đang hoạt động từ `generation_models()`.

| Module | Trách nhiệm |
| --- | --- |
| `app/chat.py` | Entry point, chọn model, gọi retrieval và trả response |
| `app/openrouter.py` | Transport OpenRouter dùng chung cho intent và generation, timeout, retry và phân loại lỗi |
| `app/llm_provider.py`, `app/google_gemini.py` | Chọn provider, xác định danh sách model và gọi Gemini Developer API với JSON Schema |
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

Danh sách vừa hiển thị lưu theo thứ tự ID để hiểu tham chiếu như “cái thứ hai”. Lượt hỏi nối tiếp gửi một số câu hỏi gần đây đã lọc thông tin riêng tư để nhận diện tham chiếu. Câu trả lời cũ không được dùng làm bằng chứng. Sản phẩm đang trao đổi được đối chiếu lại qua Catalog và Order. Tồn bằng 0 là kết quả đã xác minh. Thiếu bản ghi tồn hoặc lỗi HTTP được xử lý như nguồn dữ liệu chưa xác minh. Các đoạn lớn vượt ngân sách bị bỏ nguyên khối để giữ điều kiện áp dụng.

## Cấu hình

`CHAT_LLM_PROVIDER=groq` là mặc định. Điền `GROQ_API_KEY` vào `ceramic_shop_chatbot/.env` rồi khởi động lại FastAPI và Backend Node.js. `GROQ_BASE_URL=https://api.groq.com/openai/v1`; `GROQ_INTENT_MODEL` và `GROQ_GENERATION_MODEL` cùng mặc định là `openai/gpt-oss-120b`. Cả hai gửi strict JSON Schema qua Chat Completions. Dropdown hiển thị model generation của provider đã chọn. Groq trả lỗi phân loại khi quá quota, quá tải, timeout hoặc vượt giới hạn token. [Groq Structured Outputs](https://console.groq.com/docs/structured-outputs)

Để chọn Gemini, đặt `CHAT_LLM_PROVIDER=google` và cấu hình `GOOGLE_API_KEY`, `GOOGLE_INTENT_MODEL`, `GOOGLE_GENERATION_MODEL`. Mặc định hai vai trò dùng `gemini-3.5-flash-lite`. [Gemini 3.5 Flash-Lite](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite)

Để chọn OpenRouter, đặt `CHAT_LLM_PROVIDER=openrouter`. Provider này dùng `OPENROUTER_API_KEY`, `OPENROUTER_API_BASE_URL`, `INTENT_MODEL` và `GENERATION_MODEL` như trước. `GENERATION_FALLBACK_MODEL` chỉ áp dụng cho OpenRouter khi được cấu hình tường minh. Gemini trả lỗi phân loại khi thiếu cấu hình, sai model, bị giới hạn quota hoặc timeout. Mỗi lần gọi Gemini dùng provider đã cấu hình. `usedModel` ghi model thực tế đã trả nội dung. Xem [hướng dẫn cài đặt và cấp cấu hình triển khai](../README.md#cài-đặt-trên-windows).
