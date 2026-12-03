"""Freeze published policy sections separately from the immutable KB release."""
import json
from hashlib import sha256
from pathlib import Path

from app.embedding_text import policy_sections

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "artifacts/embedding"
DATASET = ROOT / "evaluation/embedding/queries.json"
KB = ROOT / "data/releases/kb-v1-b60a14119e27e7f770ed"


def digest(data):
    return sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_corpus():
    raw = (KB / "chunks.jsonl").read_bytes()
    manifest = read_json(KB / "manifest.json")
    assert digest(raw) == manifest["files"]["chunks.jsonl"]
    chunks = [json.loads(line) for line in raw.splitlines()]
    assert len(chunks) == 208
    policies = policy_sections(read_json(ARTIFACTS / "published-policies.json"))
    ids = [r["chunkId"] for r in chunks + policies]
    assert len(ids) == len(set(ids))
    return chunks + policies
