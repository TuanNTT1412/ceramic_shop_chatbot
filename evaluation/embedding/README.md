# Benchmark embedding cho KB và chính sách cửa hàng

## Dữ liệu và phương pháp

Benchmark dùng 208 chunk từ KB `kb-v1-b60a14119e27e7f770ed` và 9 đoạn theo tiêu đề từ 3 chính sách đang công bố. PostgreSQL được đọc trong transaction chỉ đọc. Snapshot chính sách lưu ID, code, thời điểm công bố và nội dung công khai. `policy_sections()` tạo ID đoạn từ code, SHA-256 phiên bản và thứ tự, đồng thời giữ locator theo dòng. CS03 chưa công bố nằm ngoài corpus.

Điều kiện lấy chính sách khớp hợp đồng API công khai tại `ceramic_shop_server/STORE_POLICY_API.md`. Các mã trong snapshot là `SHIPPING`, `PAYMENT` và `ORDER_CANCELLATION`. Mỗi chính sách tạo 3 đoạn. Tập nhãn tham chiếu 76 chunk khác nhau trong corpus.

Có 60 câu tiếng Việt, 12 câu mỗi nhóm D01–D05. Nhãn thủ công dùng cùng một mức liên quan cho mỗi đoạn có bằng chứng. Hai lát cắt phân tích gồm 22 câu có toàn bộ bằng chứng tiếng Anh và 7 câu có ít nhất một bằng chứng dạng bảng. Nhãn, snapshot và kế hoạch đầu vào được cố định trước khi chạy model.

D01 kiểm tra kiến thức gốm, D02 sử dụng và bảo quản, D03 thẩm mỹ và lựa chọn, D04 ngũ hành và phong thủy, D05 chính sách cửa hàng. Recall@5 là tỷ lệ bằng chứng đã gán nhãn xuất hiện trong top 5. MRR@5 lấy nghịch đảo hạng của bằng chứng đầu tiên. nDCG@5 đo thứ hạng các bằng chứng đã gán nhãn, chuẩn hóa theo thứ hạng lý tưởng.

`embedding_text()` ghép đường dẫn tiêu đề, văn bản và ngữ cảnh của KB theo thứ tự đã dùng khi đếm token. Hai model E5 cùng có một chunk vượt giới hạn với 515 token, `PT03-chunk-d8ab34d5faa3fca4d921f9a5`. `freeze_plan()` chia đoạn này thành hai phần tại ranh giới văn bản. Cả năm ứng viên dùng cùng 218 đoạn đầu vào. `benchmark()` dùng điểm cosine của đoạn con cao nhất làm điểm của chunk cha, rồi chấm trên 217 ID gốc. Kết quả top 10, thứ hạng tất cả bằng chứng và số đo từng câu nằm trong JSON của mỗi model.

Lượt tiền kiểm ban đầu của E5-small thay đổi cách tự chọn tokenizer khi cache bổ sung file SentencePiece. Bản cuối truyền đường dẫn `tokenizer.json` từ revision đã ghim và đo lại. Kế hoạch đoạn con và nhãn đánh giá giữ nguyên. Dữ liệu lượt cũ lưu ở thư mục phụ `artifacts/embedding/pre-tokenizer-review/`.

## Các ứng viên

| Model card | Kiến trúc | Chiều | Context | Pooling và định dạng | Giấy phép |
| --- | --- | ---: | ---: | --- | --- |
| [Multilingual E5-small](https://huggingface.co/intfloat/multilingual-e5-small) | BERT 12 lớp | 384 | 512 | Mean theo attention mask; `query:` và `passage:` | MIT |
| [Multilingual E5-base](https://huggingface.co/intfloat/multilingual-e5-base) | XLM-R 12 lớp | 768 | 512 | Mean theo attention mask; `query:` và `passage:` | MIT |
| [BGE-M3](https://huggingface.co/BAAI/bge-m3) | XLM-R | 1024 | 8.192 | CLS; đầu vào giữ nguyên, chỉ dùng dense | MIT |
| [GTE multilingual-base](https://huggingface.co/Alibaba-NLP/gte-multilingual-base) | GTE encoder 305M theo model card | 768 | 8.192 | CLS; đầu vào giữ nguyên, chỉ dùng dense | Apache-2.0 |
| [Qwen3 Embedding 0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) | Qwen3 decoder 28 lớp | 1024 | 32.768 | Token cuối khác padding; `Instruct` và `Query` cho câu hỏi | Apache-2.0 |

Tất cả vector ở trong bộ nhớ, dùng float32 và chuẩn hóa L2 trước khi so bằng tích vô hướng. `encode()` dùng AutoTokenizer và AutoModel từ Transformers 5.22.2, model commit ghim trong `models.json` và trọng số safetensors. GTE dùng lớp native của Transformers. Mã benchmark không cần Sentence Transformers ở runtime. Chatbot cũ từng dùng chính BGE-M3 ở revision ghim trong benchmark và có thêm routing, biến đổi truy vấn. Phép đo này chỉ dùng dense retrieval.

`pipelines/chunking/run.py` dùng `load_counter()` với `tokenizer.json` của BGE-M3 để lập release. Chatbot cũ nạp embedding qua `load_model()` và truy xuất qua `retrieve()` trong `ceramic_shop_chatbot_old/scripts/vector_search.py`.

## Tái lập

Dùng Python và bản PyTorch tương thích với thiết bị, cài các thư viện còn lại theo `requirements.txt` trong thư mục này. Tải tokenizer, config và `model.safetensors` theo revision trong `models.json` vào cache Hugging Face. Snapshot chính sách được đọc từ các trường `id, code, title, content, publishedAt` của chính sách đang hoạt động. Các lượt đánh giá dùng cùng snapshot lưu sẵn.

~~~powershell
python -m evaluation.embedding.run plan
foreach ($model in 'e5-small','e5-base','bge-m3','gte-base','qwen3-06b') {
  python -m evaluation.embedding.run $model --device cpu --batch 8 --repeats 2
}
python -m evaluation.embedding.summarize
~~~

Chạy mỗi tiến trình với một model, 5 lượt làm nóng bằng truy vấn, sau đó 2 lần đo cho mỗi câu. Latency truy vấn báo median và P95 bao gồm tokenizer, inference và lấy vector. Thời gian tìm kiếm đo riêng tích vô hướng, gộp điểm theo chunk cha và xếp hạng. Peak RAM là RSS của tiến trình lấy mẫu 50 ms. Nếu chạy CUDA, script ghi VRAM PyTorch đã cấp phát và dành trước. Các số liệu CPU không đại diện cho máy cloud hay GPU.

## Môi trường đo

Máy phát triển dùng Intel Core i7-13650HX, khoảng 23,7 GiB RAM và RTX 4060 Laptop (8.188 MiB VRAM, driver 621.40). `.venv` của chatbot dùng Python 3.14.6, chưa có PyTorch, Transformers hay Sentence Transformers và chứa Neo4j local tại `.venv/kg-runtime/`. Môi trường đó được giữ nguyên. Wheel PyTorch CUDA tải chậm và chưa cài được vào môi trường thử riêng `.venv-embedding`. Benchmark dùng Python 3.14.6 và PyTorch 2.15.0 bản CPU có sẵn trong `.venv-docling` của chatbot cũ. Môi trường đó cũng có Transformers 5.22.2 và Sentence Transformers 6.2.0. Phép đo chạy FP32, bốn luồng PyTorch, batch 8 cho corpus và batch 1 cho truy vấn. Các trường đỉnh VRAM của phép đo để trống vì chưa chạy CUDA.

## Kết quả truy xuất

Mỗi ô theo thứ tự Recall@5 / MRR@5 / nDCG@5. “Bảng” gồm các câu có ít nhất một đoạn bằng chứng dạng bảng.

| Model | Toàn bộ | D01 | D02 | D03 | D04 | D05 | Việt–Anh | Bảng |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Multilingual E5-small | 0.460/0.461/0.423 | 0.292/0.278/0.259 | 0.444/0.354/0.368 | 0.208/0.250/0.199 | 0.438/0.562/0.435 | 0.917/0.861/0.855 | 0.000/0.000/0.000 | 0.310/0.571/0.340 |
| Multilingual E5-base | 0.526/0.569/0.509 | 0.458/0.458/0.437 | 0.444/0.458/0.431 | 0.250/0.319/0.243 | 0.646/0.819/0.642 | 0.833/0.792/0.792 | 0.114/0.106/0.105 | 0.452/0.786/0.483 |
| BGE-M3 | 0.761/0.730/0.693 | 0.833/0.558/0.620 | 0.819/0.917/0.840 | 0.569/0.562/0.498 | 0.583/0.750/0.621 | 1.000/0.861/0.887 | 0.697/0.520/0.557 | 0.381/0.643/0.420 |
| GTE multilingual-base | 0.751/0.679/0.660 | 0.625/0.556/0.551 | 0.889/0.792/0.806 | 0.708/0.694/0.623 | 0.576/0.503/0.474 | 0.958/0.850/0.845 | 0.682/0.553/0.582 | 0.357/0.505/0.341 |
| Qwen3 Embedding 0.6B | 0.807/0.736/0.725 | 0.750/0.667/0.682 | 0.833/0.750/0.760 | 0.778/0.617/0.622 | 0.674/0.753/0.652 | 1.000/0.896/0.909 | 0.697/0.541/0.575 | 0.690/0.714/0.620 |

Qwen có kết quả toàn tập tốt nhất, truy xuất đủ bằng chứng đã gán nhãn trong top 5 ở D05 và có Recall@5 cao nhất trên nhóm dùng bảng. BGE-M3 có nDCG@5 cao nhất cho D02. GTE có nDCG@5 cao nhất cho D03 và lát cắt Việt–Anh. E5-small nhanh nhất. Trong 22 câu có toàn bộ bằng chứng tiếng Anh, E5-small không đưa bằng chứng đã gán nhãn vào top 5 và E5-base đạt Recall@5 0,114.

| Câu hỏi | Quan sát |
| --- | --- |
| D01-07, thành phần trong sứ xương | Qwen xếp bằng chứng về bone ash ở hạng 7, BGE-M3 hạng 14 và GTE hạng 18. Cả ba xếp đoạn giới thiệu men gốm lên đầu. |
| D02-08, dùng ly có viền ánh kim trong lò vi sóng | BGE-M3 xếp hai bằng chứng về đồ trang trí kim loại ở hạng 1–2. Qwen xếp chúng ở hạng 2–3 và ưu tiên một đoạn về an toàn chung. E5-base xếp chúng ở hạng 138–139. |
| D04-10, tra nạp âm Nhâm Ngọ 2002 | Qwen xếp hai đoạn chứa bằng chứng ở hạng 6–7 và ưu tiên một đoạn giới thiệu Nạp Âm. E5-base đưa bảng có dòng Nhâm Ngọ lên hạng 1. Kết quả cao của Qwen trên lát cắt dùng bảng vẫn để lọt câu tra theo năm cụ thể này. |

Lát cắt bảng chỉ có 7 câu. Corpus gốc có tối đa 515 token với E5, 513 với BGE và GTE, 673 với Qwen. Benchmark đo chất lượng trong dải độ dài này. Các giới hạn context lớn trong model card chưa được kiểm chứng bằng tài liệu dài tương ứng.

## Tốc độ và tài nguyên CPU

Các lượt đo cuối chạy tuần tự. Dung lượng trong bảng dùng GB thập phân. Kích thước checkpoint là số byte trên đĩa của file safetensors. Peak RSS đo toàn tiến trình.

| Model | Tham số (triệu) | Trọng số (GB) | Vector FP32 (byte) | Embed truy vấn median / P95 (ms) | Search median / P95 (ms) | Embed corpus (s) | Peak RSS (GB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Multilingual E5-small | 117,7 | 0,47 | 1536 | 15,40 / 20,83 | 0,108 / 0,143 | 21,59 | 1,51 |
| Multilingual E5-base | 278,0 | 1,11 | 3072 | 22,94 / 32,69 | 0,099 / 0,129 | 66,66 | 2,09 |
| BGE-M3 | 567,8 | 2,27 | 4096 | 146,56 / 166,64 | 0,176 / 0,213 | 266,46 | 3,30 |
| GTE multilingual-base | 305,4 | 0,61 | 3072 | 35,76 / 45,00 | 0,114 / 0,175 | 99,91 | 2,25 |
| Qwen3 Embedding 0.6B | 595,8 | 1,19 | 4096 | 361,93 / 446,06 | 0,178 / 0,228 | 426,04 | 4,93 |

GTE tạo embedding truy vấn nhanh hơn Qwen khoảng 10 lần theo median CPU trong phép đo này và dùng khoảng 46% peak RSS. Exact search trên 217 ID mất dưới 0,2 ms theo median với cả năm model.

## Lựa chọn model

**Model chính đề xuất là Qwen3 Embedding 0.6B.** Model dẫn đầu cả ba chỉ số toàn tập và cải thiện Recall@5 trên lát cắt bảng từ 0,381 của BGE-M3 lên 0,690. Chi phí inference CPU và peak RSS cao nhất trong năm ứng viên. Trong `evaluation/embedding/run.py`, `formatted()` thêm instruction vào truy vấn, giữ nguyên văn bản tài liệu và `encode()` lấy token cuối khác padding từ `AutoModel`, chuẩn hóa L2 thành vector 1.024 chiều. Mã benchmark ghim revision trong `models.json`.

**Phương án nhẹ hơn là GTE multilingual-base.** GTE có checkpoint và peak RSS thấp hơn Qwen, dùng vector 768 chiều và vẫn đạt Recall@5 0,751. Đây là phương án thay thế khi cần giảm tài nguyên CPU. `encode()` lấy vector CLS và chuẩn hóa L2. Hai model đều có giấy phép Apache-2.0. Lựa chọn đề xuất dùng một model cho retrieval, độc lập với LLM tạo câu trả lời.

Điểm số phản ánh 60 câu gán nhãn thủ công và một snapshot corpus. Hiệu năng GPU local, VRAM, cloud và sản sinh câu trả lời chưa được đo. Benchmark chỉ dùng vector tạm trong RAM.

[CSV theo model và nhóm](../../artifacts/embedding/summary.csv) · [JSON tổng hợp](../../artifacts/embedding/summary.json) · [Tập câu hỏi và nhãn](queries.json) · [Kế hoạch đoạn đầu vào](../../artifacts/embedding/input-plan.json)
