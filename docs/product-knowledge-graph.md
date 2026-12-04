# Product Knowledge Graph

PostgreSQL là nguồn chính thức của catalog. Product KG tạo ứng viên tìm kiếm theo thuộc tính và nối tới bằng chứng chuyên ngành. Graph nằm cùng database Neo4j với Domain KG `kg-v1-3316b40e76112304ccd0` và dùng namespace riêng `ceramic_shop_chatbot_product`.

| Label | Số node | Thuộc tính nghiệp vụ |
| --- | ---: | --- |
| `CPKGProduct` | 56 | productId, name, isActive |
| `CPKGProductVariant` | 76 | variantId, variantName |
| `CPKGCategory` | 6 | categoryId, name |
| `CPKGAttributeType` | 11 | typeId, code, displayName, scope, cardinality |
| `CPKGAttributeValue` | 42 | valueId, code, displayName, aliases, isActive |

Các node có thêm label `CPKGNode`, thuộc tính `namespace` và `key`. Constraint `cpkg_node_key` giữ duy nhất tổ hợp namespace, loại bảng và ID PostgreSQL. Giá, tồn kho, ảnh và mô tả không được sao chép lên graph.

| Relationship | Đầu → cuối | Số cạnh |
| --- | --- | ---: |
| `HAS_VARIANT` | Product → ProductVariant | 76 |
| `BELONGS_TO_CATEGORY` | Product → Category | 56 |
| `HAS_ATTRIBUTE` | Product / ProductVariant → AttributeValue | 133 / 284 |
| `BELONGS_TO_TYPE` | AttributeValue → AttributeType | 42 |
| `MAPS_TO` | AttributeValue → CDKGEntity | 28 |

14 giá trị chưa có mapping vẫn truy vấn được theo mã catalog. Pipeline giữ đủ 21 Product chưa được gán thuộc tính cùng Variant và Category. Mapping đối chiếu phiên bản, `entityId`, `domainType` và label thực thể thực tế. Ví dụ `MEN_NGOC` → `Glaze:men-ngoc`, `STONEWARE` → `CeramicType:stoneware`, `GREEN` → `Color:xanh-la-cay`. Bằng chứng từ mapping mô tả thuật ngữ chuyên ngành trong phạm vi nguồn, với điều kiện và giới hạn của từng claim.

## Mã nguồn và vận hành

| Module trong `pipelines/product_graph/` | Thành phần |
| --- | --- |
| `catalog.py` | `postgres()` và `read_catalog()` đọc snapshot PostgreSQL trong transaction chỉ đọc, mức REPEATABLE READ. `customer_offers()` xác minh cặp ID, thuộc tính đang dùng, giá, tồn kho và trạng thái đang bán bằng truy vấn PostgreSQL. |
| `projection.py` | `load_domain()` kiểm tra SHA-256 của release. `project()` kiểm tra quan hệ, scope, cardinality và mapping rồi xây các node và cạnh. |
| `neo4j_io.py` | `import_catalog()` đối chiếu toàn bộ snapshot và chỉ ghi các node, cạnh thuộc Product KG. `update_product()` thay một aggregate trong một transaction Neo4j. Import toàn phần dọn các tham chiếu dùng chung đã mất ở PostgreSQL. |
| `queries.py` | `candidates()` tìm theo catalog nội bộ, `evidence()` lấy Claim → Chunk → Source, `search_customer()` xác minh lại ứng viên ở PostgreSQL trước khi trả kết quả. |
| `run.py` | CLI import, verify, chạy lại và ghi báo cáo. |

Đặt tệp `.env` được cấp riêng ở gốc chatbot theo [hướng dẫn cài đặt](../README.md#cài-đặt-trên-windows). Pipeline và Worker tự nạp tệp này. Biến môi trường của tiến trình được ưu tiên. Đặt `CPKG_POSTGRES_DSN` theo `DATABASE_URL` của Backend, dùng cấu hình Neo4j đang chứa Domain KG và cài dependencies theo `requirements.txt`. Với instance thử nghiệm local, tùy chọn `--no-auth` chỉ dùng được cho loopback.

~~~powershell
.\.venv\Scripts\python.exe -m pipelines.product_graph.run import --verify-repeat --output artifacts/product_graph/verification.json
.\.venv\Scripts\python.exe -m pipelines.product_graph.run verify
~~~

Lệnh import toàn phần chạy khi Worker đã dừng. Worker gọi `update_product()` cho từng aggregate và lưu version cùng transaction Neo4j. Tìm kiếm khách hàng cần mở transaction PostgreSQL mới cho mỗi lần lấy dữ liệu bán hàng. Nếu graph chưa đồng bộ, bộ lọc có thể bỏ sót ứng viên mới.

## Kiểm chứng

- Import tạo 191 node và 619 cạnh. Lần lặp tạo, xóa và sửa 0 bản ghi. Nội dung từng node và cạnh khớp snapshot PostgreSQL. Domain KG khớp release gốc toàn bộ 511 node và 811 cạnh, cùng SHA-256 trước và sau.
- Cypher nội bộ tìm được 35 biến thể stoneware, 5 biến thể men ngọc, 2 biến thể màu xanh lá theo phong cách cổ điển trong phòng khách, và 5 biến thể men lam chưa có mapping. Bộ lọc cắm hoa + men ngọc + xanh lá + đất stoneware chỉ trả Bình hoa Vai Tròn. Đổi màu thành trắng trả 0, dù sản phẩm này có biến thể men rạn trắng riêng.
- Truy vấn từ stoneware về nguồn trả claim về lựa chọn nguyên liệu từ KT05 và claim có điều kiện về lò nướng từ BQ02. Báo cáo giữ claim ID, chunk ID, nguồn và locator. Đường truy vấn đi qua `HAS_ATTRIBUTE`, `MAPS_TO`, `SUBJECT` hoặc `OBJECT`, `SUPPORTED_BY` và `HAS_CHUNK`.
- **Sai khác với mốc 11B.** Tại thời điểm kiểm chứng, Neon và API công khai cùng trả 56 sản phẩm đang hoạt động, trong đó 35 sản phẩm có thuộc tính Product. Có 76 cặp Product/Variant và PostgreSQL xác nhận 73 cặp đang bán còn hàng. Kiểm thử riêng trên PostgreSQL cô lập xác nhận trạng thái ẩn, hết hàng và thay đổi giá vẫn được áp dụng ngay khi truy vấn qua PostgreSQL. Neon có 70 OutboxEvent ở trạng thái PENDING tại lúc đọc.

~~~cypher
MATCH (p:CPKGProduct)-[:HAS_VARIANT]->(v:CPKGProductVariant)
WHERE p.namespace = 'ceramic_shop_chatbot_product'
  AND all(pair IN [['GLAZE', 'MEN_NGOC'], ['COLOR', 'GREEN'], ['MATERIAL', 'STONEWARE_CLAY']] WHERE EXISTS {
    MATCH (v)-[:HAS_ATTRIBUTE]->(a:CPKGAttributeValue)-[:BELONGS_TO_TYPE]->(t:CPKGAttributeType)
    WHERE t.code = pair[0] AND a.code = pair[1]
  })
MATCH (p)-[:HAS_ATTRIBUTE]->(:CPKGAttributeValue {code: 'FLOWER_ARRANGEMENT'})
      -[:BELONGS_TO_TYPE]->(:CPKGAttributeType {code: 'USAGE'})
RETURN p.name, v.variantName;
~~~

Báo cáo lần import đầu nằm trong [verification.json](../artifacts/product_graph/verification.json). Trạng thái bán hàng thực tế dùng PostgreSQL.

## Transactional Outbox Worker

| Thành phần | Trách nhiệm |
| --- | --- |
| Backend `product-outbox.js` | `recordProductChange()` giữ payload Product hiện có. `recordCatalogChange()` tạo event Category và AttributeValue cùng transaction với thay đổi. Khóa dùng chung dạng `catalog:<entity>:<id>`, dùng enum PRODUCT và PRODUCT_CHANGED hiện có. |
| `outbox.py` | `claim()` dùng `FOR UPDATE SKIP LOCKED`, tăng attempts và cấp lease/token. `renew()`, `acknowledge()` và `retry()` yêu cầu đúng token còn hạn. Lease hết hạn được cấp lại nếu còn lượt thử. |
| `worker.py` | `Worker.drain()` xử lý ngay lúc khởi động và tiếp tục lấy batch khi còn event đủ điều kiện. `Worker.run()` chờ mặc định 3.600 giây khi đã lấy hết. Poll rỗng chỉ chạm PostgreSQL. |
| `catalog.py`, `worker.py`, `neo4j_io.py` | `sync_event()` lấy khóa ghi Neo4j theo namespace rồi gọi `read_aggregate()` trong một transaction PostgreSQL chỉ đọc ngắn. `update_product()` và `reconcile()` áp dụng snapshot. Node kỹ thuật `CPKGSync` lưu khóa và version đã commit theo aggregate, tách khỏi các node catalog và không có cạnh. |

Worker xác nhận PROCESSED sau khi Neo4j commit. Nếu tiến trình dừng sau commit, lần nhận lại kiểm tra version trong Neo4j và có thể hoàn tất acknowledgement. Retry bắt đầu từ 5 giây, tăng theo cấp số nhân đến 300 giây, với tối đa 8 lần nhận. Thời điểm đủ điều kiện retry được lưu trong PostgreSQL. Khi Worker đã vào thời gian chờ, lần kiểm tra tiếp theo có thể cách tối đa một chu kỳ polling 3.600 giây. Event dùng hết lượt chuyển DEAD và giữ lý do lỗi đã loại chi tiết kết nối.

Category đổi tên cập nhật node dùng chung. AttributeValue mới, chỉnh tên, alias hoặc trạng thái cập nhật node dùng chung kể cả khi chưa được gắn. Giá và tồn kho tiếp tục đọc trực tiếp từ PostgreSQL. Store-policy event nằm ngoài phạm vi consumer này. Thay đổi trực tiếp qua SQL nằm ngoài transactional producer và cần đối soát bằng pipeline full sync.

Sau khi thiết lập `.env`, chạy từ thư mục chatbot. File local giữ `OUTBOX_WORKER_ENABLED=false`. Bật rõ ràng trong process khi cần xử lý Outbox.

~~~powershell
$env:OUTBOX_WORKER_ENABLED='true'
..venvScriptspython.exe -m pipelines.product_graph.worker
..venvScriptspython.exe -m pipelines.product_graph.worker --once
~~~

Dùng Ctrl+C để dừng process đang chạy. Worker hoàn tất thao tác đang xử lý và trả các event đã claim nhưng chưa bắt đầu. Khởi động lại bằng cùng lệnh, các lease còn lại do lần dừng đột ngột sẽ được lấy lại khi hết hạn. Nếu cần import toàn phần để đối soát, dừng các process Worker trước. Bản phục hồi PostgreSQL cũ cần đối soát version Outbox trước khi khởi động lại.

Kiểm chứng nhiệm vụ 13 đã xử lý 70 event Neon trong lần nhận đầu, từ PENDING sang PROCESSED, và đối chiếu version của 35 aggregate. Lượt chạy tiếp theo lấy 0 event. Product KG giữ 191 node và 619 cạnh, Domain KG giữ 511 node và 811 cạnh. Neo4j có thêm 36 node kỹ thuật gồm một khóa và 35 cursor. Xem [báo cáo Outbox](../artifacts/product_graph/outbox-verification.json).
