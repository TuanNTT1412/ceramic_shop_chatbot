# Domain Knowledge Graph đa nguồn

Domain KG `kg-v1-3316b40e76112304ccd0` được dựng từ `kb-v1-b60a14119e27e7f770ed` của chatbot mới. KB có 208 chunk của 12 nguồn. Graph phục vụ truy xuất kiến thức gốm sứ và bằng chứng cho tư vấn mua sắm. Phạm vi bao gồm K01–K05.

Thiết kế áp dụng mẫu Source–Chunk–Claim và quản lý phiên bản theo mô tả tham khảo SmartGym trong nhiệm vụ. Các loại thực thể và predicate được chọn từ dữ liệu gốm sứ thực tế của KB.

## Ontology và provenance

| Node | Định danh và dữ liệu |
| --- | --- |
| `CDKGRelease` | `kgVersion`, `kbVersion`, phiên bản schema và pipeline. |
| `CDKGSource` | `sourceId`, tiêu đề, nhóm kiến thức, đường dẫn RAW, SHA-256 và URL khi có. |
| `CDKGChunk` | `chunkId`, văn bản, ngữ cảnh đi kèm, heading, record ID và hash từ KB đã ghim. Chỉ xuất chunk có claim công bố tham chiếu. |
| `CDKGClaim` | `claimId`, predicate, phát biểu, polarity, loại claim, scope, điều kiện, giới hạn trả lời và trạng thái rà soát. Giá trị literal lưu trong `valueJson`. |
| `CDKGEntity` | `entityId` dạng `DomainType:stable-slug`, tên, alias và label loại. Product KG sau này có thể tham chiếu `entityId` ổn định này. |

`HAS_SOURCE` và `HAS_CHUNK` nối bản phát hành với nguồn và chunk. `SUBJECT` và `OBJECT` nối claim với thực thể. `SUPPORTED_BY` lưu nguyên locator, offset, ô bảng, scope của nguồn, điều kiện, hash RAW và các ID ngữ cảnh. Một claim có thể có nhiều cạnh bằng chứng độc lập. Predicate như `HAS_MATERIAL`, `HAS_FINISH`, `SUITABLE_FOR` và `GENERATES` nằm trên claim, nơi giữ được cả polarity lẫn điều kiện.

`CDKGNode.key` có constraint duy nhất và nhận giá trị `kgVersion/kind/id`. Tất cả node và edge đều nằm trong namespace `ceramic_shop_chatbot_domain`. Mỗi phiên bản có khóa riêng. Danh mục predicate và kiểu đầu cuối quan hệ được xuất trong `schema.json`.

## Trích xuất và hợp nhất

`extract.py` xác minh manifest KB và kiểm tra lại RAW, extracted, cleaned và filtered theo hash đã ghim. `Extraction` dùng các mục đã rà soát trong `review.json` để trích xuất phát biểu văn bản. Mỗi mục khớp chính xác một đoạn SELECTED theo nguồn, thứ tự và mốc trong văn bản khi cần. Đoạn bằng chứng giữ nguyên chữ và điều kiện gốc. Toàn bộ 208 chunk có trạng thái trong `chunk_review.jsonl`. Text-only tiếp tục có mặt trong KB văn bản.

Quy tắc bảng đọc đúng hàng và cột được tuyển chọn. PT01 lấy cặp Colour/Movement, PT02 lấy hai cột hành và màu, còn PT03 lấy bảng Can Chi và bảng 30 Nạp Âm đã chọn. Hai bảng PT03 được đối chiếu theo tên và tập các năm in trong bảng. Năm tham chiếu giữ quy ước năm âm lịch và mốc mùng 1 Tết theo PT03. Công thức của nguồn lưu dưới dạng phát biểu có bằng chứng. Hai chu trình tương sinh và tương khắc lấy đúng chiều từ PT02. Bảng thương mại PT03 vẫn ở HOLD của KB.

`graph.py` kiểm tra kiểu thực thể theo predicate. Hai candidate chỉ hợp nhất khi cùng chủ thể, quan hệ, đối tượng hoặc giá trị, loại, polarity, phạm vi và điều kiện. Cả bằng chứng gốc và phép hợp các giới hạn trả lời được giữ lại. Các khai báo song ngữ và biến thể như porcelain/sứ, crackle glaze/men rạn và matte/matt/bề mặt mờ dùng ID ổn định. Sành, gốm đất nung, reactive glazes và men ngọc lục bảo được giữ riêng trong danh sách cần làm rõ vì KB chưa chứng minh tương đương với các thuật ngữ đích.

| Trường hợp thực tế | Cách xử lý |
| --- | --- |
| BQ01 #9 và TV05 #35 | Cùng hỗ trợ việc đặt gốm trang trí trên mặt vững khi trưng bày. Hợp nhất thành `claim-c9933388686a615e44f640b3`, giữ hai bằng chứng DOM 176 và 302. |
| KT06 #4 và BQ02 #52 | Cùng mô tả vai trò trang trí của men. Hợp nhất thành `claim-985ab262afb7119cd7f1e2d9`, giữ hai nguồn và giới hạn dùng chứng cứ. |
| KT06 và TV01 về men hỏa biến | Giữ riêng lời gợi ý chung cho đồ trang trí và ví dụ dành riêng cho bình hoa hiện đại. |
| PT01, PT02 và PT03 | Chuẩn hóa tên màu khi tương đương rõ. Giữ riêng bảng Colour/Movement, màu theo hành và màu bản mệnh. Chẳng hạn PT01 ghi lam lục cho Mộc, trong khi PT02 và PT03 ghi xanh lá cây. |
| KT05 #27 | Candidate về tính không thấm sau nung ở HOLD vì thiếu giới hạn đủ rõ. KT05 #41 giữ riêng điều kiện thân earthenware ở mức nung thấp. |

## Pipeline và lệnh chạy

| Vị trí | Thành phần |
| --- | --- |
| `pipelines/knowledge_graph/review.json` | KB đã ghim, danh mục thuật ngữ, quyết định trích xuất văn bản và alias chưa rõ. |
| `pipelines/knowledge_graph/extract.py` | `KnowledgeBase`, `Extraction`, kiểm tra văn bản và ô bảng với KB. |
| `pipelines/knowledge_graph/graph.py` | `reconcile()`, `project_graph()` và `validate_graph()`. |
| `pipelines/knowledge_graph/neo4j_io.py` | Constraint, Cypher export, import `MERGE`, kiểm chứng snapshot và truy vấn mẫu. |
| `pipelines/knowledge_graph/run.py` | CLI build, validate và import, quản lý phiên bản và phát hành. |
| `tests/knowledge_graph/test_knowledge_graph.py` | Hồi quy provenance, scope, polarity, ô bảng, quan hệ và loại HOLD khỏi graph. |

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipelines.knowledge_graph.run build --verify-repeatability --run-tests
.\.venv\Scripts\python.exe -m pipelines.knowledge_graph.run validate --kg-version kg-v1-3316b40e76112304ccd0
.\.venv\Scripts\python.exe -m pipelines.knowledge_graph.run import --kg-version kg-v1-3316b40e76112304ccd0 --verify-cypher
~~~

Lệnh import dùng `CDKG_NEO4J_URI`, `CDKG_NEO4J_DATABASE`, `CDKG_NEO4J_USERNAME` và `CDKG_NEO4J_PASSWORD` từ môi trường. Có thể dùng `--no-auth` cho instance kiểm chứng riêng trên loopback. `kgVersion` lấy từ SHA-256 của KB, cấu hình rà soát, ontology, claim, thực thể và phiên bản pipeline/schema. Release lưu JSONL và Cypher. Bản thay thế hoặc bản lỗi đi vào `archive/data/knowledge_graph/<runId>/`. Pipeline đọc các đầu vào đã công bố.

## Truy vấn lấy bằng chứng

`browser_queries.cypher` chứa truy vấn graph tổng thể, theo chủ đề, theo loại gốm, chăm sóc theo men, gợi ý theo phong cách, chọn theo nhu cầu, ngũ hành, Can Chi → Nạp Âm → Element và claim đa nguồn. Mở từng đoạn với tham số tương ứng trong Neo4j Browser. Kết quả trả về thực thể, predicate, claim, điều kiện, chunk, nguồn và locator. `SUPPORTED_BY.evidenceJson` giữ offset và tọa độ ô chi tiết. Neo4j Browser có thể hiển thị đường dẫn qua node claim để lấy bằng chứng cho RAG văn bản sau này.

## Kết quả

| Chỉ số | Kết quả |
| --- | ---: |
| Dạng tên trước chuẩn hóa, thực thể chuẩn trước tuyển chọn | 192, 156 |
| Thực thể chuyên ngành trong graph, alias đã duyệt | 155, 34 |
| Candidate, claim công bố, candidate HOLD | 304, 241, 1 |
| Claim có bằng chứng từ nhiều nguồn | 2 |
| Nhóm claim hợp nhất, nhóm khác biệt phạm vi | 32, 10 |
| Vị trí bằng chứng, chunk được tham chiếu | 308, 102 |
| Node tổng, edge tổng | 511, 811 |

511 node gồm 155 thực thể chuyên ngành, 241 claim, 102 chunk, 12 nguồn và một release. 811 edge gồm 303 `SUPPORTED_BY`, 241 `SUBJECT`, 153 `OBJECT`, 102 `HAS_CHUNK` và 12 `HAS_SOURCE`. Toàn bộ chunk đã được phân trạng thái, gồm 102 Extracted, 103 Text-only, 1 Hold và 2 No suitable relation. Chưa ghi nhận mâu thuẫn thật trong phạm vi claim đã rà soát. Kiểm tra 199 tệp đầu vào và 308 vị trí bằng chứng đạt. Hai bản dựng so khớp 13 tệp, 39 kiểm thử đạt, gồm 33 ca hồi quy và 6 ca KG.

Neo4j Community 5.26.0 được chạy cục bộ trong instance riêng, database `neo4j`. Lượt chạy Cypher xuất ra tạo 511 node và 811 edge. Lượt import lại bằng tham số JSON tạo 0 node và 0 edge. Cả hai snapshot khớp thuộc tính của JSONL. Tám truy vấn đạt. Ví dụ `Giáp Tý → Hải Trung Kim → Kim` truy về các bảng PT03 tại DOM 664 và 1165. Truy vấn đa nguồn trả về cả BQ01 và TV05 cho hướng dẫn đặt gốm trên mặt vững, và cả BQ02 và KT06 cho vai trò trang trí của men.

Neo4j Community 5.26.0 chạy trực tiếp trên Windows bằng Java. Database `neo4j` dùng Bolt `bolt://127.0.0.1:17687` và Neo4j Browser `http://127.0.0.1:17474/browser/`. Authentication đang tắt và hai cổng chỉ lắng nghe trên loopback. Pipeline tự nạp cấu hình kết nối từ `.env` của chatbot.

Từ thư mục chatbot, chạy `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\.venv\kg-runtime\start-cdkg-neo4j.ps1` khi instance đã dừng. Dùng Ctrl+C trong console đã chạy script để dừng sạch, rồi chạy lại script để khởi động lại. Tiến trình console hiện tại đang chạy ẩn. Kiểm tra bằng HTTP hoặc Bolt vì lệnh Neo4j `status` không nhận diện tiến trình console này.

Neo4j giữ database và transaction log ở `data/databases/neo4j` và `data/transactions/neo4j` bên dưới `.venv/kg-runtime/neo4j-community-5.26.0/`. Khởi động lại với cùng thư mục dữ liệu giữ graph trên đĩa. Xóa hoặc tạo lại `.venv` sẽ xóa cả dữ liệu Neo4j ở đó. Kết quả import và truy vấn được ghi trong `neo4j_roundtrip.json` và `graph_query_results.json`.

Nguồn còn hạn chế ở các khoảng trống đã ghi trong KB, các alias chưa đủ căn cứ và các đoạn chỉ phù hợp để đọc dưới dạng văn bản. Claim được rà soát ở mức phát triển. Đánh giá độc lập của chuyên gia chưa được thực hiện.

Báo cáo thống kê và kiểm chứng nằm trong `artifacts/knowledge_graph/`. Thiết lập Neo4j kiểm chứng tuân theo [tài liệu Neo4j trên Windows](https://neo4j.com/docs/operations-manual/current/installation/windows/).
