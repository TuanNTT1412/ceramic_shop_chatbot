# Chuyển Neo4j sang AuraDB Free

Chạy các lệnh từ thư mục `ceramic_shop_chatbot` bằng PowerShell.

Khi chọn Aura, tiến trình Python tự nạp CA bundle của `certifi` nếu môi trường chưa đặt `SSL_CERT_FILE`. Kết nối `neo4j+s://` vẫn xác minh chứng chỉ và hostname.

1. Điền `AURA_NEO4J_URI` (dạng `neo4j+s://…databases.neo4j.io`) và `AURA_NEO4J_PASSWORD` trong `.env`. Mặc định username và database là `neo4j`. Giữ `NEO4J_TARGET=local`.
2. Kiểm kê nguồn và kiểm tra Aura ở chế độ đọc.

   ```powershell
   .\.venv-embedding\Scripts\python.exe -m scripts.migrate_neo4j_aura audit
   .\.venv-embedding\Scripts\python.exe -m scripts.migrate_neo4j_aura preflight
   ```

   Preflight kiểm tra schema đã có, xung đột ID, tổng số node/quan hệ sau khi chép và chạy `EXPLAIN` cho DDL còn thiếu. Lệnh apply tạo schema trước transaction chép dữ liệu. [Giới hạn AuraDB Free](https://neo4j.com/docs/aura/quotas-and-limits/) · [Vector indexes](https://neo4j.com/docs/cypher-manual/current/indexes/search-indexes/vector-indexes/)

3. Dừng Outbox Worker bằng `Ctrl+C` trong terminal chạy Worker và chờ tiến trình thoát. Tạm dừng mọi tiến trình khác có thể ghi đồ thị ở cả nguồn và đích. Có thể để FastAPI tiếp tục đọc local.

   ```powershell
   .\.venv-embedding\Scripts\python.exe -m scripts.migrate_neo4j_aura apply --worker-paused
   .\.venv-embedding\Scripts\python.exe -m scripts.migrate_neo4j_aura verify
   ```

   Dữ liệu được chép trong một transaction. Chạy lại trên cùng snapshot chỉ bổ sung những mục còn thiếu. Nếu Aura có ID trùng nhưng dữ liệu khác, script dừng. Hai lookup index có sẵn trên Aura được đối chiếu theo loại node/relationship vì tên tự sinh có thể khác. Schema được tạo trước transaction dữ liệu nên có thể còn lại nếu một lần chép bị lỗi.

4. Khi `verify` in `"verified":true` và `"vectorIndexes":"ONLINE"`, đặt `NEO4J_TARGET=aura` trong `.env`. Khởi động lại FastAPI, rồi bật lại Worker nếu trước đó đang chạy. Cả hai đọc cùng cấu hình Neo4j.

   ```powershell
   .\.venv-embedding\Scripts\python.exe -m app.api
   ```

   Trong terminal khác:

   ```powershell
   $env:OUTBOX_WORKER_ENABLED = 'true'
   .\.venv-embedding\Scripts\python.exe -m pipelines.product_graph.worker --scope all
   ```

   Nếu cần quay lại local **trước khi Worker ghi lên Aura**, đặt `NEO4J_TARGET=local` và khởi động lại các tiến trình. Sau khi Worker đã đồng bộ sự kiện lên Aura, cần đối chiếu phiên bản trước khi dùng local trở lại.
