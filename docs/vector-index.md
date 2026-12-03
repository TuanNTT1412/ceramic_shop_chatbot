# Vector Index Neo4j

## Encoder và lưu trữ

`app/embedding.py` cung cấp `EmbeddingEncoder.embed_query()`, `embed_documents()` và `get_encoder()`. Profile lấy từ `evaluation/embedding/models.json` và dùng chung logic định dạng, pooling và chuẩn hóa với benchmark. GTE là mặc định, revision `6dde5e2ebcac02a5459a3cf310346901fa1dc8ff`, CLS pooling, L2 normalization và CPU FP32 768 chiều. Qwen3 dùng instruction truy vấn và token cuối khác padding. Cả hai dùng tokenizer ghim theo revision và giữ model đã nạp trong tiến trình. Khi nạp trọng số, encoder kiểm tra dimension thực tế của model và đầu ra. [Model card GTE](https://huggingface.co/Alibaba-NLP/gte-multilingual-base) · [Model card Qwen3](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)

| Index | Node và nội dung |
| --- | --- |
| `domain_chunk_embedding_idx` | `DomainVectorChunk.embedding`. Nhãn này được gắn lên 102 node `CDKGChunk` có bằng chứng claim. 106 node bổ sung `KBOnlyChunk` trỏ theo `chunkId` đến phần KB còn lại, không tham gia các quan hệ Domain KG. |
| `policy_chunk_embedding_idx` | `PolicyChunk.embedding`. Mỗi đoạn mang code, phiên bản công bố, nội dung, vị trí trong chính sách và URL `/policies/:code`. |

Hai index dùng cosine với dimension của profile đang hoạt động, hiện là 768. Hàm truy xuất gọi `db.index.vector.queryNodes` của Neo4j 5.26. `DomainVectorChunk` và các thuộc tính embedding được loại khỏi phép chiếu kiểm tra checksum Domain KG. [Cypher Manual 5](https://neo4j.com/docs/cypher-manual/5/indexes/search-indexes/vector-indexes/)

## Xây dựng và đồng bộ

`pipelines/vector_index/domain.py` đối chiếu manifest KB, KG và toàn bộ node/cạnh tri thức gốc. Pipeline tái sử dụng vector hợp lệ theo SHA-256 của văn bản đã định dạng, revision, cấu hình encoding và dimension. `VectorState` khóa truy xuất trong lúc cập nhật và chỉ bật `ready` sau khi xác minh độ phủ của cả hai index. Retrieval đối chiếu profile và release trước khi tạo query embedding. Policy worker kiểm tra cùng release trước khi claim sự kiện và trước khi ghi. [Manifest](../artifacts/vector_index/manifest.json)

`pipelines/vector_index/policy.py` chia nội dung công bố theo heading và ranh giới văn bản. Ngưỡng chia tính theo byte để ranh giới và ID đoạn không phụ thuộc model đang chọn. Handler dùng PostgreSQL hiện hành, khóa cập nhật từng policy trong Neo4j, giữ mốc aggregate version và ghi đủ đoạn trước khi worker xác nhận sự kiện. Publication mới thay phần đã lỗi thời. Withdrawal gỡ các đoạn của policy khỏi index. Khi chỉ lưu nháp, Backend không phát sinh sự kiện công bố.

`app/retrieval.py` cung cấp `search_domain_chunks(query, top_k)` và `search_policy_chunks(query, top_k)`. Domain kiểm tra release đang sẵn sàng và trả Source, locator. Policy đối chiếu toàn bộ snapshot công bố với Neo4j. Khi snapshot lệch hoặc index không khả dụng, hàm xếp hạng các đoạn hiện hành lấy trực tiếp từ PostgreSQL bằng cùng encoder. Cách này đưa cả bản mới chưa vào index vào tập ứng viên. Hàm kiểm tra lại snapshot công bố trước khi trả kết quả.

## Vận hành

Dùng môi trường Python embedding riêng, bản CPU PyTorch 2.15.0 và `requirements-embedding.txt`. Neo4j local và dữ liệu của instance nằm trong `.venv/kg-runtime/`. `.env` chọn model, revision, dimension, device và tên index. `EMBEDDING_DTYPE` mặc định là `float32`. Khi chạy các lệnh dưới đây, Neo4j phải đang mở và cache Hugging Face phải có config, tokenizer và `model.safetensors` của revision đã ghim.

```powershell
.\.venv-embedding\Scripts\python.exe -m pipelines.vector_index.run
$env:OUTBOX_WORKER_ENABLED = 'true'
.\.venv-embedding\Scripts\python.exe -m pipelines.product_graph.worker --once --scope policy
```

Lệnh build xác minh cả hai index và ghi manifest. `--domain-only` làm mới Domain của release đang hoạt động và kiểm tra các vector policy hiện có. Worker dùng một tiến trình cho catalog và chính sách, với `--scope all` mặc định khi bật. `--scope product` chỉ lấy sự kiện catalog. Polling mặc định là 3600 giây.

### Chuyển model trong tương lai

Thực hiện trong cửa sổ bảo trì. Dừng tiến trình retrieval và policy worker, chạy một tiến trình build duy nhất và giữ nguyên hai tên index. Chuẩn bị cache của revision đích. Ví dụ dưới đây dùng biến môi trường PowerShell cho build. Sau khi thành công, đặt cùng giá trị trong cấu hình của runtime và worker.

```powershell
$env:EMBEDDING_MODEL = 'Qwen/Qwen3-Embedding-0.6B'
$env:EMBEDDING_MODEL_REVISION = '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
$env:EMBEDDING_DIMENSION = '1024'
$env:EMBEDDING_DEVICE = 'cpu'
$env:EMBEDDING_DTYPE = 'float32'
.\.venv-embedding\Scripts\python.exe -m pipelines.vector_index.run --switch-model
if ($LASTEXITCODE -ne 0) { throw 'Embedding release build failed' }
Get-Content artifacts/vector_index/manifest.json
```

`--switch-model` tái tạo index khi dimension đổi và dựng lại vector theo profile đích. Chỉ khởi động lại retrieval và worker khi manifest có `status: ready`, đúng model, revision, dimension và cả hai index ONLINE với số vector mong đợi. Nếu build gián đoạn, release ở trạng thái chưa sẵn sàng. Chạy lại lệnh với cùng profile để tiếp tục, hoặc dùng lại cấu hình GTE và `--switch-model` để dựng về GTE. Thay đổi cấu hình lúc khởi động chỉ kích hoạt kiểm tra tương thích.
