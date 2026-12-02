# Document Extraction

Giai đoạn này chuyển nội dung 10 bài viết HTML lưu cục bộ và hai tài liệu PDF thành các khối có thể đối chiếu với RAW. Mỗi bài HTML có cấu hình selector riêng.

## Môi trường và lệnh chạy

Chạy từ thư mục gốc `ceramic_shop_chatbot`. Bản thử nghiệm dùng Python 3.14.6, Beautiful Soup 4.14.3, Soup Sieve 4.0.1 và parser `html.parser` của Python. Beautiful Soup cung cấp DOM, Soup Sieve xử lý selector CSS, còn `unittest` có sẵn trong Python. Các phiên bản dependency được ghim trong `requirements.txt`.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipelines.extraction.run --source-id BQ01
.\.venv\Scripts\python.exe -m pipelines.extraction.batch
.\.venv\Scripts\python.exe -m unittest discover -s tests/extraction -v
```

## Luồng xử lý và mã nguồn

| Bước | Mã nguồn | Trách nhiệm |
| --- | --- | --- |
| Đọc nguồn | `pipelines/extraction/run.py` → `checked_source()` | Tra `sourceId` trong registry, giới hạn đường dẫn vào `data/raw/`, kiểm tra loại file, sự tồn tại và SHA-256 trước khi phân tích. |
| Chọn vùng bài viết | `pipelines/extraction/config.json` và `html_extractor.py` → `unique_match()`, `extract_html()` | Mỗi selector tiêu đề và thân bài phải khớp đúng một phần tử. Với BQ01, hai selector chọn `article#post-3855 h1.entry-title` và `article#post-3855 .entry-content.single-page`. Selector `.blog-share` bỏ cụm chia sẻ. |
| Trích khối theo DOM | `html_extractor.py` → `article_blocks()`, `plain_text()`, `list_structure()`, `table_structure()`, `visible_links()` | Duyệt theo thứ tự DOM, giữ cấu trúc và nội dung gốc, chuẩn hóa khoảng trắng HTML, lưu đích liên kết cùng vị trí. Loại các vùng giao diện đã nhận diện như thanh điều hướng, biểu mẫu và giỏ hàng. |
| Kiểm tra | `html_extractor.py` → `dom_selector()`, `validate_records()` và `run.py` → `stage_outputs()` | Đối chiếu tiêu đề với registry, kiểm tra vị trí và thứ tự DOM, ID duy nhất, Unicode, JSONL và hash. |
| Xuất kết quả | `run.py` → `run_extraction()`, `write_candidate()`, `publish()` và `html_extractor.py` → `readable_markdown()` | Tạo kết quả trong thư mục chạy riêng và chỉ công bố sau khi các kiểm tra thành công. |

## Hợp đồng dữ liệu

`extracted.jsonl` chứa một record UTF-8 trên mỗi dòng. `type` là `heading`, `paragraph`, `list`, `table`, `caption` hoặc `quote`. `headingPath` là chuỗi tiêu đề đang áp dụng, gồm chính tiêu đề hiện tại đối với record heading. `text` giữ nguyên ngôn ngữ. `order` bắt đầu từ 1 theo thứ tự tài liệu.

`recordId` dựa trên mã nguồn, SHA-256 của RAW, loại khối và vị trí. Với cùng RAW và cấu hình, ID ổn định khi chạy lại. `extractionMethod` là `html_css_dom`. `flags` chứa cờ theo khối và khởi tạo rỗng. `reviewStatus` mặc định là `unreviewed` để dành cho quy trình duyệt từng khối sau này.

Trong `location`, `selector` là đường dẫn CSS trên DOM RAW và `elementIndex` là vị trí phần tử từ 1 trong thứ tự tài liệu. `tag` lưu tên thẻ. `childNodeRange` xuất hiện khi một đoạn nằm giữa các khối con của cùng phần tử và chỉ ra khoảng nút con từ 1, kể cả nút văn bản. `links` lưu `text`, `href` gốc và selector của liên kết thuộc khối.

Record danh sách lưu loại có thứ tự, `start` và các mục, kể cả danh sách con. Record bảng lưu chú thích, hàng theo thứ tự DOM, nhóm hàng, các ô tiêu đề hoặc dữ liệu, và `rowSpan`/`colSpan`. Các giá trị span lưu dưới dạng chuỗi thuộc tính HTML, mặc định là `"1"`.

- `data/processed/extracted/BQ01/extracted.jsonl` dùng để xử lý máy.
- `data/processed/extracted/BQ01/readable.md` dùng để đọc và đối chiếu với RAW. JSONL giữ URL liên kết và cấu trúc chi tiết.
- `data/processed/extracted/BQ01/manifest.json` ghi SHA-256 RAW, phiên bản công cụ, cấu hình, encoding, số khối, cảnh báo, trạng thái kiểm tra và SHA-256 của JSONL/Markdown.
- `artifacts/extraction/BQ01_quality_report.json` ghi thống kê và kết quả kiểm tra tự động.

## Đối chiếu BQ01

Kiểm tra tự động ghi nhận 34 khối, gồm 14 tiêu đề (1 H1, 4 H2, 9 H3), 16 đoạn và 4 chú thích ảnh. Vùng bài viết có 0 danh sách, 0 bảng và 0 liên kết nội dung. Phép đối chiếu độc lập truy vấn các H1/H2/H3, đoạn và chú thích trong RAW, rồi so văn bản, thứ tự và phần tử được selector trỏ đến. Cả 34 khối đều khớp theo các tiêu chí này. Hai lần chạy liên tiếp cho cùng byte ở cả bốn tệp kết quả. SHA-256 RAW vẫn khớp registry.

Đối chiếu thủ công Markdown với RAW tập trung vào tiêu đề bài, bốn đề mục chính, dấu tiếng Việt, đoạn mở đầu (khối 2), đoạn giữa về khăn mềm (khối 17), đoạn giới thiệu In Ly Sứ & Vinaly (khối 31) và đoạn kết (khối 34). Bốn chú thích được giữ ở vị trí tương ứng. Chú thích trùng chữ với đề mục là các nút riêng có trong RAW. Đoạn giới thiệu cửa hàng thuộc nội dung bài và được giữ lại. Cụm chia sẻ, giỏ hàng, vùng điều hướng và chân trang nằm ngoài kết quả.

`tests/extraction/fixtures/article.html` là HTML tổng hợp để kiểm thử phần BQ01 không có, gồm danh sách lồng, bảng có ô gộp và liên kết. Bộ test cũng kiểm tra selector, văn bản xen kẽ phần tử con, lỗi checksum, cách ly kết quả không hợp lệ, hoàn tác khi lỗi công bố báo cáo và chạy lại ổn định.

## Phạm vi DOM và lý do chọn selector

| Nguồn | Vùng nội dung | Dấu hiệu đối chiếu và phần giao diện |
| --- | --- | --- |
| BQ01 | `article#post-3855 .entry-content.single-page`, H1 riêng trong header | Giữ các chú thích `figcaption` và phần giới thiệu cửa hàng. `.blog-share` là cụm nút chia sẻ. |
| BQ02 | `#MainContent .rte`, H1 trong `.section-header` | Thân bài gồm các đoạn và danh sách về sử dụng, sửa chữa và chính sách thay thế. Bảng upsell nằm ngoài vùng bài. |
| KT06 | `#ega-uti-editable-content`, H1 trong `article.article-main` | Vùng biên tập chứa định nghĩa, sáu dòng men và hướng dẫn lựa chọn. Giữ hai liên kết trong nội dung bài. |
| TV01 | `#ega-uti-editable-content`, H1 trong `article.article-main` | Các `p` hoặc `div` căn giữa ngay sau đoạn ảnh là chú thích. Giữ các gợi ý sản phẩm trong bài và bảng so sánh ba phong cách. |
| TV02 | `#ega-uti-editable-content`, H1 trong `article.article-main` | Năm H2 và các đoạn tiếng Anh nằm trong vùng biên tập, giao diện xung quanh nằm ngoài vùng này. |
| TV03 | `main#app article` | Thân bài và dòng tác giả đi liền H1. Danh sách cuối chỉ chứa liên kết `/tag/`, được loại như điều hướng. Các đoạn lặp có vị trí RAW riêng được giữ. |
| TV04 | `article.h-entry .blog-item-content.e-content`, H1 riêng | Nội dung được chia thành các khối Squarespace, với H4 và danh sách. CSS nhúng nằm trong vùng chọn và được loại bằng selector chung. |
| TV05 | `article#article-content` và đoạn dẫn `#article-hero p.order-4` | Giữ phần dẫn ngoài thân bài, các danh sách, hỏi đáp và ba chú thích ảnh. Loại `div` mục lục di động qua nút `aria-expanded`. |
| PT02 | `#sevenBoxNewContentInfo.postNews` cùng đoạn dẫn và dòng ghi nguồn/tác giả trong `.sevenPostWrap` | Chọn đúng phần văn bản và bảng ngũ hành. Loại các liên kết bài liên quan, widget bất động sản, chia sẻ, khối sao chép URL và bảng điều hướng `#seoFooterShow`. |
| PT03 | `article.sg-article .sg-article__body`, H1 riêng trong header | Giữ ba bảng, hướng dẫn năm âm lịch, công thức, dòng nhắc trong widget và đoạn giới thiệu thương hiệu trong bài. Loại nhãn và form tra mệnh, mục lục, bình luận và các widget ngoài thân bài. |

## Kiểm tra độ đầy đủ và bảng

`quality.py` → `check_coverage()` đi từ các nút chữ và liên kết trong HTML RAW sang record. Một nút văn bản được tính khi có ký tự ngoài khoảng trắng, sau khi áp dụng phạm vi và các loại trừ giao diện. Kiểm tra phát hiện nút chưa được bao phủ, nút bị lấy nhiều lần, văn bản lệch, sai thứ tự, liên kết thiếu và phần tử cấu trúc chưa có record. Báo cáo lưu locator khi có sai lệch. Các văn bản giống nhau tại hai locator khác nhau được ghi riêng. Báo cáo ghi số nút giao diện bị loại trong phạm vi và số phần tử khớp từng selector cấu hình trên trang.

`list_matches()` so từng mục và danh sách con với cấu trúc đã lưu. `table_structure()` giữ thứ tự nhóm hàng, hàng, ô và span. TV01 và PT02 trình bày hàng tiêu đề bằng `td`, nên `tableHeaderSelectors` đánh dấu hàng đó mà vẫn giữ loại thẻ ô gốc trong JSONL. `check_tables()` so từng ô và thuộc tính với RAW. `check_article_tables()` kiểm tra thêm bố cục đã khảo sát của ba nguồn.

| Nguồn | Đối chiếu riêng |
| --- | --- |
| TV01 | Một bảng, 4 cột, 3 hàng dữ liệu theo thứ tự Hiện đại, Cổ điển, Indochine. |
| PT02 | Một bảng, 5 cột và 5 hành theo thứ tự RAW là Kim, Thủy, Mộc, Hỏa, Thổ. Các cột tra cứu gồm màu sắc, vật liệu, hình tượng và hình khối. |
| PT03 | Ba bảng có 60, 5 và 5 hàng dữ liệu. Bảng Can Chi gồm 60 tên riêng, 30 cặp Nạp Âm và các năm 1924–2043. Bảng phân nhóm có 6 Nạp Âm cho mỗi hành. Công thức và hướng dẫn dùng năm âm lịch khớp phần văn bản RAW. |

Năm bảng có 78 hàng dữ liệu và 460 ô tính cả tiêu đề. Các bảng này không có ô gộp. Fixture kiểm thử thêm `rowspan` và `colspan`.

## Kết quả và đối chiếu mẫu

`batch.py` → `run_batch()` chạy hai lần trên danh sách HTML trong registry và so SHA-256 của cả bốn tệp mỗi nguồn. `html_extraction_summary.json` ghi số nguồn đạt, số record, bảng, hàng dữ liệu, lỗi, cảnh báo và trạng thái độ đầy đủ, truy vết và tái lập. Lượt chốt có 10/10 nguồn đạt, 550 record và 1.292 nút văn bản khớp. BQ01 vẫn có 34 record và JSONL/Markdown giữ nguyên SHA-256 so với nhiệm vụ 02.

Đối chiếu mẫu theo tiêu đề và các phần đầu, giữa, cuối trong DOM và Markdown. Các số dưới đây là `order` của record đoạn được dùng để định vị mẫu.

| Nguồn | Đầu | Giữa | Cuối |
| --- | --- | --- | --- |
| BQ01 | 2, lý do bảo quản | 19, ngâm gốm | 34, kết luận |
| BQ02 | 2, các vấn đề chăm sóc | 86, đoạn về men | 167, lời kết |
| TV01 | 2, chọn bình theo nội thất | 25, phong cách Indochine | 39–40, giới thiệu và danh sách của cửa hàng |
| TV02 | 2, vai trò của gốm | 8, điểm nhấn điêu khắc | 13, tổng kết |
| TV03 | 2–4, tác giả và mở bài | 55, dáng hũ và nắp | 108, kết bài |
| TV04 | 2, mở bài về chọn quà | 23, cân nhắc khi chọn | 43, lời kết |
| TV05 | 2, đoạn dẫn ngoài thân bài | 22, gợi ý liên quan | 43, đoạn kết |
| PT02 | 2, dẫn nhập ngũ hành | 19, sinh nhập | 33–35, bảng và ghi công |
| PT03 | 2, định nghĩa | 19–23, công thức và ví dụ | 36, ghi chú về quan niệm dân gian |

Vấn đề phát hiện khi khảo sát gồm phần dẫn ngoài thân bài, chú thích không dùng `figcaption`, hàng tiêu đề viết bằng `td` và một `figcaption` của TV05 lồng trong `img` do HTML lỗi. Đã mở rộng selector và thêm kiểm thử cho các cấu trúc này. TV01 và TV03 có văn bản lặp ở nhiều vị trí trong RAW. TV04 có ký tự khoảng trắng độ rộng bằng 0 trong văn bản RAW. Ba cảnh báo ghi nhận các hiện tượng đó và giữ văn bản nguồn.

## Quản lý file và giới hạn

Git giữ registry, mã nguồn, cấu hình, test, tài liệu và báo cáo thống kê. RAW, dữ liệu toàn văn, môi trường ảo, secrets, CodeGraph và kết quả thử nghiệm lỗi được ignore. Kết quả lỗi và `failure.json` được lưu dưới `archive/data/extraction/<sourceId>/<runId>/`. `failure.json` ghi lý do và cấu hình nếu đã đọc được. Sau một lần công bố thành công có nội dung khác, bản hợp lệ trước đó được giữ trong `previous_valid` của thư mục chạy.

Các nguồn HTML mới cần khai báo selector riêng và đối chiếu lại. Bộ trích xuất đọc DOM tĩnh, giữ văn bản chú thích ảnh và không diễn giải CSS hoặc JavaScript. Tính đầy đủ được đo trong phạm vi DOM bài viết đã xác định. Độ đúng chuyên môn của nội dung và độ chính xác của chatbot cần đánh giá riêng.

## Document Extraction cho PDF

### Môi trường và lựa chọn công cụ

Giữ Python 3.14.6 trong `.venv` hiện tại và ghim `PyMuPDF==1.27.2.3`. Wheel Windows `cp310-abi3` đã cài và chạy trên Python 3.14.6. Bản này cung cấp lớp chữ, tọa độ, phát hiện lưới và render trang mà không kéo theo gói AI. PyMuPDF 2.2 được khảo sát qua metadata và đã dừng cài vì có thêm phụ thuộc layout và ONNX. Pdfplumber 0.11.10 được dùng để đối chiếu bằng môi trường tham khảo hiện có.

Docling công bố hỗ trợ Python 3.14 từ 2.59.0. PyTorch công bố hỗ trợ Python 3.14 trên Windows. Yêu cầu tối thiểu hiện tại của Sentence Transformers phù hợp với Python đang dùng. Khả năng tương thích của OCR còn phụ thuộc engine và runtime đã chọn. Ví dụ, OCR tích hợp PyMuPDF cần Tesseract và `tessdata`. Các backend OCR, CUDA và model chưa được xác nhận trong `.venv` mới. [Docling FAQ](https://docling-project.github.io/docling/faq/) · [PyTorch Windows](https://pytorch.org/get-started/locally/) · [Sentence Transformers](https://www.sbert.net/docs/installation.html) · [PyMuPDF Installation](https://pymupdf.readthedocs.io/en/latest/installation.html)

### Luồng xử lý

| File hoặc hàm | Vai trò |
| --- | --- |
| `pdf_config.json` | Khai báo phạm vi trang, vùng cắt, kiểu trang một hoặc nhiều cột, panel hình, đồ thị và bảng theo mã nguồn. |
| `run.py` → `run_extraction()`, `checked_source()`, `stage_pdf_outputs()`, `publish()` | Đọc registry và xác minh SHA-256 trước khi đọc. Chỉ publish kết quả sau kiểm tra trang, JSONL và SHA-256 RAW lần cuối. Lượt lỗi vào archive cùng cấu hình và chẩn đoán từng trang. |
| `pdf_extractor.py` → `PdfLine`, `Entry`, `page_lines()`, `extract_page()`, `page_order()` | Ghi lại dòng chữ và tọa độ, nhận diện loại bằng font và bố cục, duyệt hết mỗi cột trước khi sang cột tiếp theo. Vùng hình xếp theo từng hàng với dung sai tọa độ, rồi từ trái sang phải. |
| `pdf_extractor.py` → `extract_table()`, `chart_entry()`, `validate_pdf_records()` | Giữ ô và vị trí, so lưới với tâm dòng chữ, lưu nhãn biểu đồ có tọa độ và kiểm tra ID, số trang, thứ tự, locator và tham khảo bảng. |
| `pdf_batch.py` → `run_pdf_batch()`, `evidence()` | Chạy hai lượt, so cả bốn tệp mỗi nguồn, render và so SHA-256 ảnh minh chứng. Ghi `pdf_extraction_summary.json`. |

Record PDF dùng các trường chung. `location.pdfPage` và `blockIndex` bắt đầu từ 1, trong đó `blockIndex` là thứ tự record đã xuất trên trang. `printedPage` lấy từ folio đã kiểm tra bằng lớp chữ. `boundingBox` là `[x0, y0, x1, y1]` theo point PDF, gốc trên trái. `textLocations` giữ chỉ số khối và dòng PyMuPDF bắt đầu từ 0 và bbox của mỗi dòng. Bảng lưu nhóm hàng, vị trí hàng/cột, nội dung, span và bbox từng ô. `flags` ghi ký tự nghi vấn, ngắt từ hoặc phụ thuộc hình. `reviewStatus` để `needs_review` khi có cờ. JSONL giữ nguyên ký tự điều khiển của lớp chữ dưới dạng escape. Markdown hiển thị các ký tự đó bằng mã Unicode để dễ đối chiếu.

### Phạm vi và đối chiếu KT05

Xử lý toàn bộ PDF 1–47. Bìa không có số trang in, các trang PDF 2–47 lần lượt mang số in 1–46. Trang mở đầu chương một cột, các trang thân bài chủ yếu ba cột, PDF 19 có hai cột. Kết quả giữ thứ tự bảy chương, mục lục, chú thích hình và danh sách kiểm tra an toàn. Có 610 record và 3.846/3.846 dòng chữ của vùng chọn khớp.

Đối chiếu trực quan bìa và mục lục, các trang mở chương PDF 4, 6, 20, 30, 34, 39 và 45, cùng các mẫu trong chương. PDF 5 xác nhận thứ tự cột trái, giữa, phải. PDF 8 và 11 xác nhận thứ tự chú thích theo hàng ảnh. PDF 45 xác nhận 11 mục checklist và PDF 47 xác nhận phần cuối. Kiểm tra mẫu PDF 13 cho thấy một số phân số hiện thành chữ cái trong lớp chữ, nên giữ ký tự lớp chữ và gắn cờ. Kiểm tra dòng ghi nhận vị trí xuất hiện của các trường hợp nghi vấn trên PDF 7, 10, 13, 16, 17, 22, 29, 35, 40, 42 và 44.

`Kiln Firing Chart` trên PDF 44, in 43, được lưu thành record `chart`. Lớp chữ giữ các nhãn cùng bbox và ảnh minh chứng giữ thang màu, bố cục và vị trí tương đối của nhãn. Ô Cone hiện `5½` trên ảnh nhưng lớp chữ là `5H`. Record lưu cả hai trong phần đối chiếu trực quan, giữ nguyên `5H` trong dữ liệu lớp chữ. Các giá trị phân số khác chưa được thay thế.

### Phạm vi và đối chiếu PT01

Khảo sát cụm Hong Kong trong PDF 640 trang. PDF 64 mang số in 35 và khớp mục `Colours and Fengshui` trong mục lục Hong Kong. Chọn PDF 64 toàn trang, phần ví dụ tiền giấy ở PDF 66 (in 37) và hai mục thư mục có liên quan ở PDF 67 (in 38). Phạm vi tập trung vào bảng và phần so sánh màu truyền thống với ví dụ ứng dụng trong cùng chuyên mục. PDF 38 chỉ đề cập màu vàng trong bối cảnh lịch sử, các đoạn cùng chủ đề ở những chuyên mục địa phương khác nằm ngoài phạm vi. Có 25 record và 86/86 dòng trong các vùng chọn khớp. 40 dòng còn lại ở trang 66–67 nằm ngoài các khung đã cấu hình.

Ảnh PDF 64 cho thấy bảng có 5 hàng, 6 cột, 30 ô và 0 ô gộp. Hàng `Colour` và `Movement` giữ cặp gốc Blue-green/Wood, Red/Fire, Yellow/Earth, White/Metal và Black/Water. Giữ dòng `(Every third month)` trong đúng ô `Season` của cột Yellow, và nguồn Rossbach–Lin khai báo trong đoạn dẫn, nối tới record thư mục PDF 67. `Colours and Feng shui` là tiêu đề mục chứa bảng, được lưu với vai trò `section_heading` và locator riêng.

Phép cắt hộp ký tự ban đầu nhận nhầm `Change of` vào ô `Center`, lấy lẫn chữ `Y` từ `Yellow Dragon` và kéo chú thích mùa xuống hàng dưới. Lưới kẻ kết hợp tâm dòng chữ đặt các dòng đúng ô. Pdfplumber `lines` cũng tìm được lưới 5 × 6, nhưng hai nhãn có chữ đầu viết thường trong kết quả của công cụ. Chế độ `lines_strict` của Pdfplumber chỉ nhận lưới con 3 × 4. Đã đối chiếu 30 ô với ảnh gốc, trong đó `Movement` và `Heavenly Creature` viết hoa chữ đầu. Pipeline sản xuất dùng PyMuPDF.

Archive chứa chẩn đoán phép cắt ô PT01 tại `archive/data/extraction/PT01/probe-cell-clip/failure.json`. Bản KT05 trước khi chỉnh thứ tự hai chú thích ở PDF 8 được giữ cùng `review_issue.json`. Lỗi thứ tự do hai ảnh cùng hàng có tọa độ lệch nhẹ, được sửa bằng cách gom hàng theo dung sai trước khi xếp theo trục ngang.

### Lệnh chạy và giới hạn

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipelines.extraction.run --source-id KT05
.\.venv\Scripts\python.exe -m pipelines.extraction.run --source-id PT01
.\.venv\Scripts\python.exe -m pipelines.extraction.pdf_batch
.\.venv\Scripts\python.exe -m unittest discover -s tests/extraction -v
```

`data/processed/extracted/KT05/` và `PT01/` chứa JSONL, Markdown và manifest. `artifacts/extraction/` chứa hai báo cáo chất lượng và báo cáo tổng hợp. `artifacts/extraction/pdf_evidence/` chứa ảnh minh chứng trang 44 và 64. Kiểm tra tự động đo các dòng sẵn có trong text layer và kiểm tra cấu trúc. Đối chiếu mắt được thực hiện theo mẫu KT05 và toàn bộ bảng PT01. Văn bản chỉ tồn tại trong hình, glyph phân số chưa đối chiếu, ngắt từ và các ý nghĩa phụ thuộc biểu đồ vẫn cần đọc cùng PDF.

Hai lượt PDF cho hash giống nhau ở JSONL, Markdown, manifest, báo cáo và ảnh minh chứng. Bộ kiểm thử có 19 ca đạt, gồm 13 ca HTML và 6 ca PDF. Khi tích hợp PDF, 9 nguồn HTML cũ đã được đối chiếu SHA-256 ở 36 tệp kết quả và báo cáo tổng hợp HTML.
## Danh mục chính thức và quyết định tuyển chọn

KT06 thay KT03 trong nhóm K01. KT06 là bài tiếng Việt về các dòng men phổ biến và cách chọn men theo nhu cầu mua sắm. Bài hiển thị tác giả Trân MKT, ngày 04/01/2025 và đơn vị Không Gian Gốm Bát Tràng. Tác giả, ngày, đơn vị và URL canonical được đối chiếu trong HTML RAW. `collectedAt` là `null` vì chưa có bằng chứng ngày tải.

KT03 được loại theo quyết định tuyển chọn vì bản scan không có lớp chữ sử dụng được, chất lượng scan thấp và chi phí OCR không phù hợp với phạm vi kiến thức cơ bản. Bản PDF của project mới, metadata đăng ký cũ và `rejection_report.json` được giữ tại `archive/data/raw/rejected/KT03/`. `data/source_selection.json` lưu quyết định ở dạng metadata để báo cáo tổng hợp có thể tái lập. Pipeline lấy đầu vào từ registry đang dùng và không đọc dữ liệu trong archive.

| Mã | Tài liệu hoặc đơn vị xuất bản | Định dạng | Nhóm |
| --- | --- | --- | --- |
| KT05 | Ceramic Arts Handbook | PDF | K01 |
| KT06 | Các Loại Men Gốm Phổ Biến Và Tính Ứng Dụng Trong Các Sản Phẩm Gốm Sứ | HTML | K01 |
| BQ01 | INLYSU | HTML | K02 |
| BQ02 | Ice & Dust Pottery | HTML | K02 |
| TV01 | Không Gian Gốm Bát Tràng, bài chọn bình hoa theo phong cách | HTML | K03, K04 |
| TV02 | Ceramix | HTML | K03, K04 |
| TV03 | Checkmark Trading | HTML | K03, K04 |
| TV04 | River Ceramics | HTML | K04 |
| TV05 | Vietclay | HTML | K04 |
| PT01 | The Colours of Asia, báo cáo nghiên cứu 2013 | PDF | K05 |
| PT02 | CafeLand | HTML | K05 |
| PT03 | Sky Gems | HTML | K05 |

Registry `data/sources.json` lưu tên chính xác, URL, SHA-256 và đường dẫn RAW của 12 nguồn đang dùng.

## Chạy toàn bộ và đối chiếu KT06

`document_batch.py` chạy kiểm thử, gọi `batch.run_batch()` và `pdf_batch.run_pdf_batch()`, sau đó gộp báo cáo bằng `combine_reports()`. SHA-256 của các đầu ra đã công bố được đối chiếu sau khi chạy. Tùy chọn `--baseline` dùng snapshot có sẵn ngoài archive. Lệnh mặc định lấy SHA-256 ngay trước khi chạy. Hai tiểu pipeline cùng dùng `run_extraction()`, kiểm tra SHA-256 RAW trước và sau, rồi publish qua bước kiểm tra chất lượng.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipelines.extraction.document_batch
.\.venv\Scripts\python.exe -m unittest discover -s tests/extraction -v
```

KT06 dùng H1 `article.article-main h1.article-title` và vùng `#ega-uti-editable-content`. Điều hướng, byline và mục lục nằm ngoài vùng xuất nội dung. Đối chiếu hai chiều bao phủ 35/35 nút chữ và cả hai liên kết thương mại trong bài. Có 10 tiêu đề và 21 đoạn. Trong vùng này, ảnh nằm trong thân bài nhưng không có chú thích hiển thị. Không có bảng hoặc danh sách.

Đã đối chiếu phần mở đầu (record 2), định nghĩa men (tiêu đề 3), sáu dòng men (tiêu đề 9, 12, 15, 18, 21 và 24), đoạn giữa về men rạn (record 16), phần lựa chọn theo nhu cầu (tiêu đề 28) và đoạn kết (record 31). Hai liên kết trong record 20 và 27 được giữ. Báo cáo KT06 ghi 0 nút bị bỏ sót hoặc lặp, 0 locator sai và 0 cảnh báo.

Lượt chốt ghi nhận 13 nguồn đã khảo sát, 12 nguồn đang dùng và 1 nguồn bị loại. Đã công bố 1.185 record, 6 bảng với 82 hàng dữ liệu và 1 biểu đồ. HTML có 1.292/1.292 nút chữ trong vùng DOM đã chọn. PDF có 3.932/3.932 dòng lớp chữ trong các trang và vùng đã chọn. Hai số đo sử dụng đơn vị và phạm vi khác nhau. Cả 12 nguồn đạt kiểm tra truy vết, toàn vẹn RAW và tái lập. Hồi quy khớp 44 tệp đầu ra của 11 nguồn cũ, hai ảnh và báo cáo tổng hợp PDF. Bộ kiểm thử đạt 19/19.

`artifacts/extraction/document_extraction_summary.json` chứa kết quả theo nguồn và theo định dạng. Dữ liệu thương mại vẫn cần thẩm định ở giai đoạn lọc tri thức. Các đoạn phụ thuộc hình và lỗi glyph PDF tiếp tục cần đối chiếu trực quan. Record là đơn vị đầu ra trích xuất. Việc phân đoạn và xác minh mệnh đề thuộc các giai đoạn sau.
