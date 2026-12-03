"""Summarize completed benchmark runs without comparing mixed devices."""
import csv
from statistics import mean

from .corpus import ARTIFACTS, DATASET, load_corpus, read_json, write_json

ENGLISH = {"KT05", "BQ02", "TV02", "TV03", "TV04", "PT01"}
METRICS = ("recall@5", "mrr@5", "ndcg@5")


def summarize():
    specs = read_json(DATASET.with_name("models.json"))
    queries = read_json(DATASET)
    lookup = {row["chunkId"]: row for row in load_corpus()}
    groups = {
        "VI_EN": {q["queryId"] for q in queries if all(lookup[i]["sourceId"] in ENGLISH for i in q["relevantChunkIds"])},
        "TABLE": {q["queryId"] for q in queries if any(lookup[i]["contentType"] == "table" for i in q["relevantChunkIds"])},
    }
    full = {}
    rows = []
    for key in specs:
        output = ARTIFACTS / (key + ".json")
        if not output.exists():
            continue
        result = read_json(output)
        full[key] = result
        metrics = dict(result["metrics"])
        for group, query_ids in groups.items():
            chosen = [r for r in result["results"] if r["queryId"] in query_ids]
            metrics[group] = {"queries": len(chosen), **{m: mean(r[m] for r in chosen) for m in METRICS}}
        for group, entry in metrics.items():
            rows.append({
                "model": key, "group": group, "queries": entry["queries"],
                **{m: entry[m] for m in METRICS},
                "embeddingMedianMs": entry.get("embeddingLatency", {}).get("medianMs"),
                "embeddingP95Ms": entry.get("embeddingLatency", {}).get("p95Ms"),
                "searchMedianMs": entry.get("searchLatency", {}).get("medianMs"),
                "device": result["device"], "precision": result["precision"],
            })
    if not rows:
        raise SystemExit("No completed model runs")
    hashes = {(x["datasetSha256"], x["corpusSha256"], x["modelConfigSha256"]) for x in full.values()}
    if len(hashes) != 1:
        raise SystemExit("Model runs do not share the same benchmark inputs")
    write_json(ARTIFACTS / "summary.json", {
        "status": "complete" if len(full) == len(specs) else "partial",
        "missing": [key for key in specs if key not in full],
        "comparableLatency": len({(x["device"], x["precision"], x["software"]["torch"]) for x in full.values()}) == 1,
        "groups": {group: len(ids) for group, ids in groups.items()},
        "rows": rows,
    })
    with (ARTIFACTS / "summary.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    summarize()
