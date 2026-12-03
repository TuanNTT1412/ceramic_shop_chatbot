# Knowledge Base dạng văn bản và Chunking

KB phục vụ kiến thức phổ thông cho người mua đồ gốm. Đầu vào là Filtering v3 của 12 nguồn thuộc K01–K05. Pipeline chạy bằng Python tại máy và dùng văn bản đã tuyển chọn trong nguồn. Trạng thái kiểm tra kỹ thuật, tuyển chọn và xác minh chuyên môn được ghi riêng.

## Phương pháp

Hai record chỉ được ghép khi liền nhau trong trình tự Filtering, cùng nguồn, heading, chủ đề, loại nội dung, scope và điều kiện áp dụng. Một quyết định HOLD hoặc EXCLUDED ngắt nhóm đang ghép. Ranh giới đoạn và danh sách giữ nguyên câu, chủ thể, phủ định và điều kiện. Bảng được chia theo hàng. Pipeline giữ chunk ngắn khi đã đủ ý và tránh tạo overlap mặc định. Nếu đoạn, danh sách hoặc một hàng kèm ngữ cảnh bắt buộc vượt giới hạn cứng, bản chạy dừng và ghi ID cần xem lại trong báo cáo lỗi.

Tokenizer của BGE-M3 chạy với `tokenizers==0.23.3` và snapshot `57aacf8560157b7c1d4f771ce1a199877aeeec74`. Tokenizer đa ngôn ngữ đã dùng ở project tham khảo, phù hợp để đo kích thước corpus Việt–Anh. Phiên bản, SHA-256 của tokenizer và cách tính token đều có trong cấu hình. Pipeline đọc tệp tokenizer cục bộ và tắt truncation, padding. Mục tiêu là 200–400 token, giới hạn cứng là 576 để giữ nguyên các đơn vị dài và ngữ cảnh PT03 quanh mốc 512. Số token tính trên heading, nội dung và ngữ cảnh đi kèm, có special tokens. Khi thực nghiệm embedding, cần đo lại bằng tokenizer và giới hạn của từng model.

## Ngữ cảnh và bảng

`Context` kiểm tra ID, nguồn, phạm vi, vị trí trong tài liệu và chu trình tham chiếu. Heading `context_only` phải nằm trên đường dẫn heading của đoạn dùng nó. Nhãn đoạn nằm cùng mục hoặc mục cha phù hợp và ngay trước đoạn dùng nhãn. BQ02 #81/#83 và PT03 #14/#19/#20/#21/#23/#36 tham chiếu qua lại trong Filtering v3. Cấu hình khai báo hai nhóm cùng dùng. Pipeline xác nhận các thành viên tham chiếu lẫn nhau, gom mỗi nhóm thành một nút trước khi kiểm tra chu trình, rồi mở rộng các record đi kèm khi tạo chunk. Các vòng ngoài hai nhóm được khai báo làm lỗi bản chạy.

`segments` giữ đoạn SELECTED làm nội dung chính. `contextSegments` giữ ngữ cảnh cần đi kèm, gồm SELECTED có liên quan hoặc EXCLUDED với lý do `context_only`. Record `context_only` chỉ xuất hiện ở vai trò hỗ trợ và vẫn mang trạng thái gốc.

`tables.jsonl` giữ cấu trúc đầy đủ, trạng thái tuyển chọn, phạm vi và locator của sáu bảng. Chunk bảng chỉ chứa hàng, cột hợp lệ theo `scope`. Một chunk có thể có nhiều hàng và lặp tiêu đề cột khi chia bảng. Bản đọc dùng dấu gạch đứng làm phân cách và đánh dấu xuống dòng bên trong ô bằng `<br>`. Dữ liệu `cells` giữ nguyên giá trị, gồm dấu xuống dòng. Tọa độ hàng và cột tính từ 1. `tableId` liên kết đến bảng đầy đủ. PT01 giữ số trang PDF, trang in và bounding box. Bảng HTML truy vết bằng locator bảng và chỉ số hàng, cột.

PT01 đưa hàng màu và hành vào corpus. PT02 đưa hai cột hành và màu. PT03 giữ đủ 60 Can Chi và 30 Nạp Âm. Bảng 30 Nạp Âm gốc tổ chức 30 mục thành năm hàng dữ liệu theo hành. Chunk PT03 giữ mốc Tết âm lịch, công thức của nguồn và phạm vi quan niệm truyền thống như Filtering v3 đã xác định. Bảng PT03 có liên kết mua hàng nằm ở HOLD trong bản bảng cấu trúc.

## Schema và phiên bản

| Trường | Ý nghĩa |
| --- | --- |
| `chunkId`, `sourceId`, `topics`, `headingPath`, `contentType` | ID ổn định, nguồn, nhóm kiến thức, đường dẫn đề mục và loại nội dung. |
| `text`, `contextText`, `tokenizer`, `tokenCount`, `contentSha256` | Văn bản SELECTED, ngữ cảnh hỗ trợ, thông tin đếm và SHA-256 của `text`. |
| `recordIds`, `contextRecordIds`, `segments`, `contextSegments` | Record chính và hỗ trợ. Mỗi segment giữ record cha, thứ tự, vị trí và occurrences. |
| `originalTextSpan`, `cleanedTextSpan` | Khoảng nửa mở tính theo ký tự Python trong `originalText` của record cha và `cleanedText` của record Filtering. Với bảng, dùng tọa độ hàng và ô kèm locator bảng. |
| `scope`, `answerConstraints`, `evidenceStatus` | Phạm vi, điều kiện trả lời, kiểm tra kỹ thuật, trạng thái tuyển chọn và trạng thái xác minh chuyên môn. |

`chunkId` lấy từ SHA-256 của nội dung, provenance, metadata và cấu hình. `kbVersion` lấy từ SHA-256 của manifest chuẩn hóa trước khi thêm trường phiên bản. Manifest ghi pipeline/schema, danh mục nguồn và bảng, hash RAW và đầu vào, cấu hình, danh mục chunk, hash tệp, độ phủ, thống kê và khoảng trống. Giờ chạy nằm ngoài nội dung định danh. Các nguồn có văn bản trùng nhau vẫn giữ ID và provenance độc lập.

`data/processed/chunks/` chứa `chunks.jsonl`, `readable.md` và `manifest.json` theo nguồn. Cấp tổng hợp chứa `chunks.jsonl`, `tables.jsonl` và `manifest.json`. `data/releases/<kbVersion>/` là bản sao được kiểm chứng của cả gói. Nếu phiên bản đã tồn tại, pipeline xác minh từng byte. Corpus, release, cache và archive thuộc các đường dẫn Git bỏ qua.

## Mã nguồn và chạy lại

| Vị trí | Thành phần |
| --- | --- |
| `pipelines/chunking/config.json` | Phiên bản Filtering, cấu hình tokenizer, giới hạn và nhóm ngữ cảnh. |
| `pipelines/chunking/corpus.py` | `Context`, `build_corpus()`, `segment()` và `audit()` tạo chunk, giữ nguồn gốc và kiểm tra độ phủ. |
| `pipelines/chunking/run.py` | `load_counter()`, `read_input()`, `build()` và `publish()` kiểm tra đầu vào, đóng gói và phát hành. Mã dùng lại các kiểm tra của extraction, cleaning và filtering cùng tiện ích SHA-256 và JSON. |
| `tests/chunking/test_chunking.py` | Hồi quy ghép đoạn, ngữ cảnh, vòng tham chiếu, phạm vi bảng, giới hạn token, provenance và phiên bản bất biến. |

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipelines.chunking.run --verify-repeatability --run-tests
.\.venv\Scripts\python.exe -m unittest discover -s tests/chunking
~~~

Tokenizer mặc định đọc từ cache Hugging Face của snapshot trong cấu hình. Có thể truyền `--tokenizer-file` trỏ đến bản cùng SHA-256, hoặc `--config` trỏ đến cấu hình khác có mô tả tokenizer tương ứng. Dữ liệu cần đầy đủ manifest đã công bố của các giai đoạn trước. Pipeline dựng, kiểm tra và xác minh hash các tệp trước khi đổi thư mục đang dùng. Bản lỗi và kết quả bị thay thế đi vào `archive/data/chunking/<runId>/`.

## Mẫu đọc đối chiếu

| Nhóm | Đầu vào, vị trí và kết quả |
| --- | --- |
| K01 | KT05 #43, PDF 5, trang in 4. `KT05-chunk-cf4026664cf237de4bbbd877` giữ hai đoạn về porcelain và sứ xương từ khoảng `[0,155)` và `[155,275)`, kèm heading Claybodies. KT06 #22, DOM 614, giữ phần bề mặt và vẻ ngoài của men ngọc theo phạm vi thẩm mỹ. |
| K02 | BQ02 #81, DOM 389. `BQ02-chunk-024039e1733887d3c8100403` giữ điều kiện men có thể thôi nhiễm, kèm #83 và #85 về thực phẩm có tính axit và giới hạn của nhãn sản phẩm. |
| K03 | TV03 #77–79, DOM 194–196. `TV03-chunk-9744603994de28ebdb02b9e0` giữ tỷ lệ, ánh sáng và khoảng cách nhìn, kèm heading phòng khách Dubai. TV01 #33, DOM 696, giữ bảng phối theo phong cách trong phạm vi bình hoa. |
| K04 | TV04 #27, DOM 585. `TV04-chunk-93129e7b37f1cf46b3b462c4` giữ đoạn chọn dung tích cốc theo thói quen người nhận, kèm nhãn dung tích ở #26. |
| K05 | PT03 #12, DOM 664. `PT03-chunk-ca856bcf2d59c25a926bd8a8` giữ hàng tiêu đề và hàng Giáp Tý của bảng Can Chi, kèm mốc Tết và phạm vi quan niệm truyền thống qua #14, #19–21, #23 và #36. |

## Kết quả và giới hạn

Phiên bản `kb-v1-b60a14119e27e7f770ed` có 208 chunk. Độ phủ đạt 228/228 record, 45.795/45.795 ký tự nội dung ngoài bảng và 424 ô thuộc 79 hàng trong phạm vi SELECTED. Số liệu loại phần ngữ cảnh bổ sung và các lần lặp tiêu đề cột. Sáu bảng đầy đủ chứa 490 ô. Có 90 chunk dùng ngữ cảnh bổ sung, gồm 7 record `context_only` khác nhau trong số 201 record khả dụng. Có 68 chunk bảng.

Token min, max, mean và median lần lượt là 25, 513, 224,26 và 153. Có 122 chunk dưới 200, 75 chunk từ 200–400 và 11 chunk trên 400. Không có chunk vượt 576. Giữ nguyên điều kiện và hàng bảng khiến một số đoạn PT03 vượt mục tiêu mềm. Tổng 33 kiểm thử đạt, gồm 27 hồi quy và 6 kiểm thử mới. Hai bản dựng so khớp 39 tệp. RAW, extracted, cleaned và filtered giữ nguyên SHA-256.

Các khoảng trống kế thừa từ v3 gồm mô tả sắc men ngọc đi cùng giải thích hóa học, quy trình sản xuất xuyên suốt và điều kiện sử dụng tùy sản phẩm. Phần phong thủy mang phạm vi quan niệm truyền thống. Các phát biểu được tuyển chọn giữ trạng thái xác minh chuyên môn của Filtering.

Báo cáo nằm tại `artifacts/chunking/chunking_summary.json`, `artifacts/chunking/chunking_quality_report.json` và `artifacts/chunking/chunk_statistics.csv`.
