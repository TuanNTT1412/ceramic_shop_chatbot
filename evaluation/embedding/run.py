"""Dense retrieval benchmark with fixed labels and a shared, lossless input plan."""
import argparse
from collections import defaultdict
from hashlib import sha256
from importlib.metadata import version
import math
from pathlib import Path
import platform
from statistics import mean, median, quantiles
from threading import Event, Thread
from time import perf_counter

from huggingface_hub import hf_hub_download
import numpy as np
import psutil
import torch
from transformers import AutoModel

from app.embedding import MODEL_CONFIG, formatted, load_tokenizer, pooled_vectors
from app.embedding_text import embedding_text, split_piece
from .corpus import ARTIFACTS, DATASET, load_corpus, read_json, write_json

TOP_K = 5


def tokenizer(spec):
    return load_tokenizer(spec["model"], spec["revision"])


def input_lengths(tok, spec, texts, query=False):
    return [len(ids) for ids in tok([formatted(spec["format"], t, query) for t in texts],
                                    truncation=False, verbose=False)["input_ids"]]


def freeze_plan(specs, corpus, queries):
    models = {name: tokenizer(spec) for name, spec in specs.items()}
    texts = [embedding_text(row) for row in corpus]
    measured = {}
    overflowing = set()
    for name, tok in models.items():
        spec = specs[name]
        lengths = input_lengths(tok, spec, texts)
        query_lengths = input_lengths(tok, spec, [q["question"] for q in queries], query=True)
        assert max(query_lengths) <= spec["context"], name
        overflow = [i for i, n in enumerate(lengths) if n > spec["context"]]
        overflowing.update(overflow)
        measured[name] = {
            "maxOriginalTokens": max(lengths), "maxQueryTokens": max(query_lengths),
            "overflowChunkIds": [corpus[i]["chunkId"] for i in overflow],
        }
    pieces = []
    for i, text in enumerate(texts):
        work = [(0, text)]
        if i in overflowing:
            result = []
            while work:
                start, piece = work.pop()
                if all(input_lengths(tok, specs[name], [piece])[0] <= specs[name]["context"]
                       for name, tok in models.items()):
                    result.append((start, piece))
                else:
                    first, second = split_piece(piece)
                    if not (first and second):
                        raise ValueError("Cannot split input within model context")
                    work.extend([(start + len(first), second), (start, first)])
            work = result
        assert "".join(piece for _, piece in work) == text
        pieces.extend({"chunkId": corpus[i]["chunkId"], "start": start, "end": start + len(piece)} for start, piece in work)
    plan = {
        "datasetSha256": sha256(DATASET.read_bytes()).hexdigest(), "modelConfigSha256": sha256(MODEL_CONFIG.read_bytes()).hexdigest(),
        "corpusSha256": corpus_hash(corpus), "originalChunks": len(corpus), "inputCount": len(pieces),
        "overflowingParents": len(overflowing), "tokenizers": measured, "pieces": pieces,
    }
    write_json(ARTIFACTS / "input-plan.json", plan)
    return plan


def corpus_hash(corpus):
    from json import dumps
    return sha256(dumps(corpus, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def encode(model, tok, spec, texts, device, batch, query=False):
    vectors = []
    with torch.inference_mode():
        for i in range(0, len(texts), batch):
            rows = [formatted(spec["format"], text, query) for text in texts[i:i + batch]]
            tokens = tok(rows, padding=True, truncation=False, return_tensors="pt").to(device)
            if tokens.input_ids.shape[1] > spec["context"]:
                raise ValueError("Plan exceeds model context")
            output = model(**tokens).last_hidden_state
            vectors.append(pooled_vectors(output, tokens.attention_mask, spec["pool"]).cpu().numpy())
    return np.concatenate(vectors)


def scores_for_query(scores, order, chunk_ids, relevance):
    rank = {chunk_ids[index]: i for i, index in enumerate(order, 1)}
    top = [relevance.get(chunk_ids[index], 0) for index in order[:TOP_K]]
    positives = sum(grade > 0 for grade in top)
    dcg = lambda grades: sum((2 ** grade - 1) / math.log2(i + 2) for i, grade in enumerate(grades))
    ideal = sorted(relevance.values(), reverse=True)[:TOP_K]
    return {
        "recall@5": positives / len(relevance),
        "mrr@5": next((1 / i for i, grade in enumerate(top, 1) if grade), 0.0),
        "ndcg@5": dcg(top) / dcg(ideal),
        "relevantRanks": {key: rank[key] for key in relevance},
        "hits": [{"chunkId": chunk_ids[index], "score": float(scores[index]),
                  "relevance": relevance.get(chunk_ids[index], 0)} for index in order[:10]],
    }


def latency(durations):
    return {"medianMs": median(durations), "p95Ms": quantiles(durations, n=100, method="inclusive")[94]}


def benchmark(name, spec, corpus, queries, plan, device, batch, repeats):
    assert sha256(DATASET.read_bytes()).hexdigest() == plan["datasetSha256"]
    assert sha256(MODEL_CONFIG.read_bytes()).hexdigest() == plan["modelConfigSha256"]
    assert corpus_hash(corpus) == plan["corpusSha256"]
    assert len({q["queryId"] for q in queries}) == len(queries)
    chunk_ids = [row["chunkId"] for row in corpus]
    known = set(chunk_ids)
    assert all(q["relevance"] and set(q["relevantChunkIds"]) == set(q["relevance"]) <= known for q in queries)
    parents = {key: index for index, key in enumerate(chunk_ids)}
    owner = np.asarray([parents[p["chunkId"]] for p in plan["pieces"]])
    doc_texts = {row["chunkId"]: embedding_text(row) for row in corpus}
    pieces = [doc_texts[p["chunkId"]][p["start"]:p["end"]] for p in plan["pieces"]]
    tok = tokenizer(spec)
    if spec["pool"] == "last":
        tok.padding_side = "left"
    weights_path = Path(hf_hub_download(spec["model"], "model.safetensors",
                                       revision=spec["revision"], local_files_only=True))
    weights = weights_path.stat().st_size
    process = psutil.Process()
    stop = Event()
    peak = [process.memory_info().rss]

    def sample_rss():
        while not stop.wait(0.05):
            peak[0] = max(peak[0], process.memory_info().rss)

    monitor = Thread(target=sample_rss, daemon=True)
    monitor.start()
    dtype = torch.float16 if device == "cuda" else torch.float32
    if device == "cuda":
        torch.cuda.reset_peak_memory_stats()
    try:
        model = AutoModel.from_pretrained(weights_path.parent, local_files_only=True,
                                          use_safetensors=True, trust_remote_code=False, dtype=dtype).to(device).eval()
        parameters = sum(p.numel() for p in model.parameters())
        question = queries[0]["question"]
        for _ in range(5):
            encode(model, tok, spec, [question], device, 1, query=True)
        t = perf_counter()
        matrix = encode(model, tok, spec, pieces, device, batch)
        corpus_seconds = perf_counter() - t
        assert matrix.shape == (len(pieces), spec["dimension"])
        assert np.isfinite(matrix).all()

        records = []
        for q in queries:
            qlat, slat = [], []
            for _ in range(repeats):
                t = perf_counter()
                vector = encode(model, tok, spec, [q["question"]], device, 1, query=True)[0]
                qlat.append((perf_counter() - t) * 1000)
                t = perf_counter()
                aggregate = np.full(len(corpus), -np.inf, dtype=np.float32)
                np.maximum.at(aggregate, owner, matrix @ vector)
                order = np.argsort(-aggregate, kind="stable")
                slat.append((perf_counter() - t) * 1000)
            result = scores_for_query(aggregate, order, chunk_ids, q["relevance"])
            records.append({
                "queryId": q["queryId"], "datasetId": q["datasetId"], **result,
                "queryMs": qlat, "searchMs": slat,
            })
    finally:
        stop.set()
        monitor.join()

    grouped = defaultdict(list)
    for record in records:
        grouped[record["datasetId"]].append(record)
        grouped["ALL"].append(record)
    metrics = {group: {
        "queries": len(rows), **{key: mean(x[key] for x in rows) for key in ("recall@5", "mrr@5", "ndcg@5")},
        "embeddingLatency": latency([n for r in rows for n in r["queryMs"]]),
        "searchLatency": latency([n for r in rows for n in r["searchMs"]]),
    } for group, rows in sorted(grouped.items())}
    return {
        "model": spec["model"], "revision": spec["revision"], "parameters": parameters, "weightsBytes": weights,
        "dimension": spec["dimension"], "vectorBytes": spec["dimension"] * 4, "corpusVectorBytes": matrix.nbytes,
        "datasetSha256": plan["datasetSha256"], "corpusSha256": plan["corpusSha256"], "modelConfigSha256": plan["modelConfigSha256"],
        "device": torch.cuda.get_device_name() if device == "cuda" else "CPU",
        "python": platform.python_version(), "precision": str(dtype), "cpuThreads": torch.get_num_threads(),
        "software": {name: version(name) for name in ("torch", "transformers", "tokenizers", "numpy", "psutil")},
        "cudaRuntime": torch.version.cuda, "corpusBatch": batch, "queryBatch": 1, "warmupQueries": 5, "repeats": repeats,
        "corpusEmbeddingSeconds": corpus_seconds, "peakRssBytes": peak[0],
        "peakCudaAllocatedBytes": torch.cuda.max_memory_allocated() if device == "cuda" else None,
        "peakCudaReservedBytes": torch.cuda.max_memory_reserved() if device == "cuda" else None,
        "lengths": plan["tokenizers"][name], "metrics": metrics, "results": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="Model key or 'plan' to prepare the shared input plan")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=2)
    args = parser.parse_args()
    if args.batch < 1 or args.repeats < 2:
        parser.error("batch must be positive; at least two timed repeats are required")
    torch.set_num_threads(4)
    specs = read_json(MODEL_CONFIG)
    corpus, queries = load_corpus(), read_json(DATASET)
    if args.model == "plan":
        plan = freeze_plan(specs, corpus, queries)
        print(f"{plan['originalChunks']} parents, {plan['inputCount']} input passages")
        return
    if args.model not in specs:
        parser.error("Unknown model")
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA is unavailable; select CPU explicitly")
    plan = read_json(ARTIFACTS / "input-plan.json")
    result = benchmark(args.model, specs[args.model], corpus, queries, plan, args.device, args.batch, args.repeats)
    write_json(ARTIFACTS / (args.model + ".json"), result)
    print(args.model, result["metrics"]["ALL"], flush=True)


if __name__ == "__main__":
    main()
