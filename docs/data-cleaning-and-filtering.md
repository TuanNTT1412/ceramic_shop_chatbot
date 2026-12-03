# Data Cleaning và Knowledge Filtering

Nhiệm vụ 06 xử lý 1.185 record Document Extraction của 12 nguồn chính thức. Phạm vi tuyển chọn là kiến thức phổ thông phục vụ mua sắm đồ gốm sứ. Python chạy trực tiếp trên dữ liệu cục bộ và quyết định rà soát được lưu theo từng nguồn.

## Chạy và kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pipelines.cleaning.run
.\.venv\Scripts\python.exe -m pipelines.filtering.run --clean --verify-repeatability
.\.venv\Scripts\python.exe -m unittest discover -s tests/extraction
.\.venv\Scripts\python.exe -m unittest discover -s tests/processing
```

Lệnh thứ hai chạy cả hai giai đoạn và đối chiếu hai lượt. Có thể bỏ `--clean` để dùng đầu ra cleaning hiện có. Pipeline đối chiếu RAW với registry và toàn bộ đầu ra extraction với báo cáo đã công bố trước khi xử lý, rồi kiểm tra lại các hash trước khi xuất kết quả.

| File | Hàm và trách nhiệm |
| --- | --- |
| `pipelines/cleaning/common.py` | `extraction_input()` kiểm tra nguồn, số dòng và hash. `stage_source()` dùng lại `publish()` để chỉ công bố đầu ra hợp lệ. |
| `pipelines/cleaning/run.py` | `normalize()` xử lý NFC, khoảng trắng, soft hyphen và ký tự định dạng. `clean_records()` giữ văn bản gốc, cấu trúc và locator. `verified_evidence()` đối chiếu ảnh minh chứng với SHA-256 đã công bố. |
| `pipelines/filtering/review.json` | Lưu phạm vi, điều kiện trả lời, quyết định theo record và mốc tách đã rà soát. Mỗi chính sách gắn với SHA-256 của JSONL extraction tương ứng. |
| `pipelines/filtering/run.py` | `filter_records()` áp dụng quyết định theo nguồn. `split_paragraph()` gắn khoảng ký tự, ID ổn định và liên kết gốc cho từng phần. `validate_decisions()` kiểm tra độ bao phủ record cha, giới hạn bảng và các record ngữ cảnh cần đi kèm. |

Cleaning dùng 1.185 record cho nhật ký đối chiếu một–một. Với 102 record đầu trang, chân trang, nhãn và mục lục, `cleanedText` rỗng còn `originalText` và locator vẫn truy vết được. Chữ giống nhau ở TV01 và TV03 được đánh dấu bằng `duplicateCandidate`. Các tiêu đề lặp của TV01 nằm dưới những phong cách khác nhau nên vẫn giữ từng vị trí. TV03 có ba đoạn đăng lặp được loại khỏi tập dùng, cùng vị trí đầu và vị trí lặp trong dữ liệu. TV04 được chuẩn hóa ký tự zero-width. Cả ba cảnh báo HTML giữ trong báo cáo.

Filtering giữ `scope`, `answerConstraints` và `requiredContextRecordIds` để giới hạn cách dùng. `reviewStatus` cho biết tình trạng rà soát phạm vi hoặc yêu cầu kiểm tra nguồn. `knowledgeVerification` ghi trạng thái xác minh chuyên môn riêng. Đoạn hữu ích được chọn khi có ngữ cảnh và điều kiện áp dụng. Phát biểu chưa rõ, glyph chưa kiểm tra hoặc nội dung phụ thuộc hình vào HOLD. Quảng cáo, chính sách cửa hàng và chi tiết ngoài phạm vi vào EXCLUDED. Các quyết định cùng lý do nằm trong `review.json` và JSONL đầu ra.

Lượt có lỗi nằm trong `archive/data/<stage>/<sourceId>/<runId>/`. Khi thay đầu ra, phiên bản trước được giữ ở `previous_valid` trong thư mục lượt chạy. Pipeline lấy dữ liệu từ các thư mục đã công bố.

## Minh chứng và quyết định

- **KT05 PDF 44, in 43**, record `KT05-bc9e7dab25e7cfcd354b8268`. Lớp chữ ghi `5H`. Cleaning dùng ảnh có hash đã đối chiếu để ghi `5½`, kèm giá trị ban đầu, bbox và nguồn ảnh. Biểu đồ vẫn ở HOLD vì cách đọc phụ thuộc hình.
- **BQ01 DOM 207**, record cha `BQ01-963f7d47cb69edc233cbe7a7`. Phần kết luận `[0,191)` được giữ trong phạm vi gốm trang trí. Phần mời mua `[191,326)` được loại. Offset tính theo ký tự Python trong `originalText` của record cha.
- **BQ02** giữ hướng dẫn riêng của Ice & Dust Pottery ở record về cốc stoneware tiêu chuẩn và mức sử dụng lò của chính hãng. Các phát biểu rộng hơn có thể bị hiểu thành bảo đảm chung vào HOLD. Các câu phủ định về công năng, chỉ dẫn theo sản phẩm và phần cảnh báo khi đồ bị hỏng vẫn được giữ.
- **PT01 và PT02** giữ nguyên mọi ô trong JSONL. Bản đọc SELECTED chỉ hiện hai hàng màu và hành của PT01, hoặc hai cột hành và màu của PT02. **PT03** giữ bảng 60 Hoa Giáp và bảng 30 Nạp Âm. Các record tra cứu tham chiếu quy ước lấy Tết làm mốc, các bước của nguồn và lưu ý về quan niệm truyền thống. Đoạn dùng cách gọi «năm dương lịch» dễ gây hiểu nhầm và bảng có cột dẫn thương mại nằm ở HOLD.

## Kết quả trước đợt hiệu chỉnh

| Nhóm | SELECTED | HOLD | EXCLUDED | Độ phủ tuyển chọn |
| --- | ---: | ---: | ---: | --- |
| K01 | 27 | 154 | 472 | Chất liệu, các dòng men và cách chế tác hoặc nung ở mức khái quát |
| K02 | 55 | 23 | 126 | Vệ sinh, bảo quản, va đập, sốc nhiệt, lỗi thường gặp và điều kiện theo thiết bị hoặc sản phẩm |
| K03 | 65 | 17 | 84 | Phong cách, màu, dáng, tỷ lệ và phối hợp trong phạm vi nguồn |
| K04 | 95 | 17 | 141 | Công dụng, chọn quà theo người nhận và tiêu chí hoàn thiện |
| K05 | 33 | 3 | 60 | Ngũ hành, tương sinh tương khắc, màu, Can Chi, Nạp Âm và mốc Tết âm lịch |

Nguồn đa chủ đề thuộc nhiều hàng của bảng. Thống kê riêng theo nguồn nằm trong hai báo cáo JSON. Filtering tạo 1.206 quyết định gồm 210 SELECTED, 197 HOLD và 799 EXCLUDED. Số đầu ra tăng 21 do tách đoạn ở ranh giới câu. Toàn bộ 6 bảng và 490 ô còn nguyên cấu trúc.

| Cờ PDF | Số lượt | Xử lý |
| --- | ---: | --- |
| Nội dung phụ thuộc hình | 134 | Giữ cờ cần đối chiếu ảnh |
| Ngắt từ hoặc soft hyphen | 213 | 202 lượt còn gạch nối hiện hữu, 11 lượt đã chuẩn hóa hoặc không còn ngắt hiện hữu |
| Glyph phân số nghi vấn | 11 | Hiệu chỉnh 1 lượt có ảnh chứng minh, 10 lượt giữ để xác minh |
| Ký tự điều khiển lớp chữ | 82 | Chuẩn hóa thành khoảng trắng và giữ văn bản ban đầu |

Hai lượt chạy khớp SHA-256 trên 122 tệp. 25 ca kiểm thử đạt, gồm 19 ca hồi quy extraction và 6 ca cleaning hoặc filtering. Các báo cáo ghi số liệu kỹ thuật và độ phủ theo quyết định tuyển chọn. Các đoạn đối chiếu chi tiết giữa earthenware và stoneware vẫn ở HOLD. Nội dung còn phụ thuộc hình, glyph chưa xác nhận và phát biểu thương mại cần thẩm định trước khi dùng.

## Đường dẫn đầu ra

- `data/processed/cleaned/<sourceId>/` chứa `cleaned.jsonl`, `readable.md` và `manifest.json`.
- `data/processed/filtered/<sourceId>/` chứa `selected.jsonl`, `hold.jsonl`, `excluded.jsonl`, `selected-readable.md` và `manifest.json`.
- `artifacts/cleaning/cleaning_summary.json` và `artifacts/filtering/filtering_summary.json` chứa thống kê tổng hợp. Cùng thư mục có báo cáo chất lượng của từng nguồn.

## Rà soát chính sách lọc phiên bản 2

Bộ lọc trước đây giữ các đoạn có dấu gạch ngắt dòng ở HOLD và loại phần lớn đoạn KT05 ngoài danh sách duyệt theo phạm vi chuyên sâu. Một số đoạn khái quát về chất liệu và phương pháp chế tác nằm trong các vùng đó. Rà soát đối chiếu ảnh KT05 tại các trang PDF 5, 6, 7, 34 và 43. Cấu hình `verifiedWrap` ghi nhận trường hợp dấu ngắt dòng còn đọc rõ. `filter_records()` lưu ghi chú, locator và cờ kỹ thuật trong đầu ra. Glyph chưa giải quyết và nội dung phụ thuộc hình vẫn theo quy tắc duyệt tương ứng.

KT05 bổ sung đặc điểm earthenware ở điều kiện nung thấp, độ trong có điều kiện của porcelain, vai trò của nhào đất và mô tả khái quát về tạo hình và nung. Các đoạn pha thông số hoặc phối liệu được tách ở ranh giới câu. KT06 giữ nguyên đoạn định nghĩa và ngữ cảnh nhóm khoáng chất để câu nói về nung có đối tượng rõ. Các tuyên bố rộng về độ bền và phần mô tả màu men ngọc đi kèm cơ chế hóa học được giữ để rà soát. BQ02 bổ sung liên kết giữa đoạn giải thích và điều kiện áp dụng, gồm lưu ý về tiếp xúc trực tiếp với thực phẩm. TV03 và TV04 được hiệu chỉnh để ưu tiên tiêu chí thực tế thay cho byline hoặc câu dẫn.

Đợt rà soát thay đổi trạng thái của 24 record cha. Bảy nguồn có đầu ra theo nguồn khớp từng byte. Kết quả chốt gồm 221 SELECTED, 193 HOLD và 798 EXCLUDED. Toàn bộ 490 ô bảng giữ giá trị sau chuẩn hóa và locator. Hai lượt chạy lọc khớp SHA-256 trên 73 tệp, 26 ca kiểm thử đạt. Phiên bản đầu ra bị thay thế được lưu trong `archive/data/filtering/<sourceId>/<runId>/previous_valid/`. Snapshot chính sách cũ và đối chiếu theo record cha được lưu tại `archive/data/filtering/review-v1/` và `artifacts/filtering/filtering_review_report.json`.

Ma trận trong báo cáo gắn mỗi nội dung K01–K05 tới record SELECTED, locator PDF hoặc DOM và khoảng ký tự khi có. Stoneware còn thiếu đoạn phân loại trực tiếp đủ rõ. Các bước chuẩn bị, phủ men và nung hiện có bằng chứng theo từng đoạn. Danh mục còn thiếu mô tả xuyên suốt quy trình từ chuẩn bị đất tới hoàn thiện trong cùng một nguồn.

## Hiệu chỉnh có chọn lọc phiên bản 3

| Record và vị trí RAW | Quyết định sau đối chiếu |
| --- | --- |
| KT05 #43, PDF 5, trang in 4 | Chọn riêng câu giải thích thành phần tro xương của sứ xương, khoảng `[155,275)`. Phần cong vênh và điều kiện nung vẫn ở EXCLUDED. |
| KT05 #44, PDF 5, trang in 4 | Chọn câu đầu về nguyên liệu nền và các thành phần có thể bổ sung cho thân stoneware, khoảng `[0,149)`. Phần đặc tính tạo hình và phối liệu vẫn ở HOLD. |
| KT06 #22, DOM 614 | Câu về sắc men ngọc đi cùng giải thích hóa học nên vẫn ở HOLD. Câu đã chọn về độ bóng và hiệu ứng thẩm mỹ tham chiếu tiêu đề #21, DOM 612. |
| TV03 #77–79, DOM 194–196 | Chọn các đoạn về tỷ lệ không gian, ánh sáng và khoảng cách nhìn. Giữ nguyên điều kiện theo từng câu và tham chiếu tiêu đề phòng khách Dubai ở #75. |
| TV05 #35, DOM 302 và BQ02 #142, DOM 469 | Chọn làm bằng chứng bổ sung về chăm sóc đồ gốm. Giữ chỉ dẫn theo từng món ở TV05 và giới hạn nội dung BQ02 ở hao mòn khi sử dụng. |

`requiredContextRecordIds` có thể trỏ đến SELECTED hoặc EXCLUDED với `reasonCode=context_only` trong cùng nguồn. Đầu ra giữ văn bản, `headingPath` và locator cho 201 record `context_only`. Khi tích hợp chunking, giải tham chiếu bằng `recordId` từ cả `selected.jsonl` và `excluded.jsonl` của nguồn, rồi dùng record `context_only` kèm đoạn SELECTED. Chỉ các đoạn SELECTED đủ điều kiện lập chỉ mục độc lập. TV04 #8, #27 và #31 tham chiếu câu dẫn hoặc nhãn #7, #26 và #30 tương ứng. Kiểm thử xác nhận đoạn loại vì thương mại không thể làm ngữ cảnh bắt buộc.

So với v2, SELECTED tăng từ 221 lên 228, HOLD giữ ở 193 và EXCLUDED giảm từ 798 xuống 793. Tổng số quyết định tăng từ 1.212 lên 1.214 do tách thêm hai phần tại ranh giới câu. Sáu nguồn còn lại khớp từng byte với v2. Toàn bộ 6 bảng và 490 ô giữ nguyên. SHA-256 của 73 tệp khớp qua hai lượt chạy Filtering và 27 kiểm thử đạt. Phiên bản v2 được lưu tại `archive/data/filtering/review-v2/`, gồm chính sách, mã Filtering, đầu ra và báo cáo.
