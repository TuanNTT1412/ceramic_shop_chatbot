"""Cached embedding profiles shared by ingestion and retrieval."""

from dataclasses import dataclass
from functools import cached_property, lru_cache
import json
from math import isclose, isfinite
import os
from pathlib import Path
from threading import Lock

from pipelines.database_config import load_database_env

MODEL_CONFIG = Path(__file__).resolve().parents[1] / "evaluation/embedding/models.json"
OFFICIAL_MODELS = ("gte-base", "qwen3-06b")
VECTOR = "embedding"
METADATA = ("embeddingModel", "modelRevision", "embeddingDimension", "encodingVersion",
            "embeddingContentHash", "embeddedAt")
INSTRUCTION = "Instruct: Given a Vietnamese customer question, retrieve passages that answer the question about ceramics or store policies.\nQuery:"
_ENCODER_LOCK = Lock()


class EmbeddingReleaseError(RuntimeError):
    """The configured encoder cannot use the active vector release."""


@dataclass(frozen=True)
class ModelProfile:
    model: str
    revision: str
    dimension: int
    context: int
    pool: str
    format: str
    dtype: str

    def metadata(self, content_hash=None):
        version = f"{'gte' if self.format == 'plain' else self.format}-{self.pool}-l2-{self.dtype.replace('float', 'fp')}-v1"
        fields = {"embeddingModel": self.model, "modelRevision": self.revision,
                  "embeddingDimension": self.dimension, "encodingVersion": version}
        if content_hash is not None:
            fields["embeddingContentHash"] = content_hash
        return fields


def configured_profile():
    load_database_env()
    specs = json.loads(MODEL_CONFIG.read_text(encoding="utf-8"))
    default = specs[OFFICIAL_MODELS[0]]
    model = os.environ.get("EMBEDDING_MODEL", default["model"])
    spec = next((specs[key] for key in OFFICIAL_MODELS if specs[key]["model"] == model), None)
    if spec is None:
        raise ValueError("Unsupported EMBEDDING_MODEL")
    if os.environ.get("EMBEDDING_MODEL_REVISION", spec["revision"]) != spec["revision"]:
        raise ValueError("EMBEDDING_MODEL_REVISION does not match the pinned revision for " + model)
    if os.environ.get("EMBEDDING_DIMENSION", str(spec["dimension"])) != str(spec["dimension"]):
        raise ValueError(f"EMBEDDING_DIMENSION must be {spec['dimension']} for {model}")
    dtype = os.environ.get("EMBEDDING_DTYPE", "float32")
    device = os.environ.get("EMBEDDING_DEVICE", "cpu")
    if device not in ("cpu", "cuda") or dtype not in ("float32", "float16") or (device == "cpu" and dtype != "float32"):
        raise ValueError("Embedding device/dtype must be CPU float32 or CUDA float32/float16")
    return ModelProfile(**spec, dtype=dtype), device


def load_tokenizer(model, revision):
    from huggingface_hub import hf_hub_download
    from transformers import AutoTokenizer

    path = hf_hub_download(model, "tokenizer.json", revision=revision, local_files_only=True)
    return AutoTokenizer.from_pretrained(model, revision=revision, tokenizer_file=path,
                                         local_files_only=True, trust_remote_code=False)


def formatted(style, text, query=False):
    if style == "e5":
        return ("query: " if query else "passage: ") + text
    if style == "qwen" and query:
        return INSTRUCTION + text
    return text


def pooled_vectors(hidden, mask, pool):
    import torch
    from torch.nn.functional import normalize

    hidden = hidden.float()
    if pool == "mean":
        output = (hidden * mask.unsqueeze(-1)).sum(1) / mask.sum(1).unsqueeze(-1)
    elif pool == "last":
        positions = torch.arange(mask.shape[1], device=mask.device).expand_as(mask)
        last = positions.masked_fill(mask == 0, -1).max(1).values
        output = hidden[torch.arange(mask.shape[0], device=mask.device), last]
    elif pool == "cls":
        output = hidden[:, 0]
    else:
        raise ValueError("Unsupported embedding pooling")
    return normalize(output, p=2, dim=1)


def valid_vector(vector, dimension):
    return (isinstance(vector, list) and type(dimension) is int and len(vector) == dimension
            and all(type(v) in (int, float) and isfinite(v) for v in vector)
            and isclose(sum(v * v for v in vector), 1.0, abs_tol=1e-4))


class EmbeddingEncoder:
    def __init__(self, profile, device, batch_size=8):
        if not 1 <= batch_size <= 32:
            raise ValueError("Embedding batch size must be between 1 and 32")
        self.profile, self.device, self.batch_size = profile, device, batch_size
        self._initialization = Lock()

    @cached_property
    def _tokenizer(self):
        tokenizer = load_tokenizer(self.profile.model, self.profile.revision)
        if self.profile.pool == "last":
            tokenizer.padding_side = "left"
        return tokenizer

    @property
    def tokenizer(self):
        with self._initialization:
            return self._tokenizer

    @cached_property
    def _model(self):
        from huggingface_hub import hf_hub_download
        import torch
        from transformers import AutoModel

        if self.device == "cuda" and not torch.cuda.is_available():
            raise ValueError("CUDA requested but unavailable")
        torch.set_num_threads(4)
        profile = self.profile
        path = hf_hub_download(profile.model, "model.safetensors", revision=profile.revision, local_files_only=True)
        model = AutoModel.from_pretrained(Path(path).parent, dtype=getattr(torch, profile.dtype), use_safetensors=True,
                                          local_files_only=True, trust_remote_code=False)
        if model.config.hidden_size != profile.dimension:
            raise ValueError("Actual model hidden size differs from the embedding profile")
        return model.to(self.device).eval()

    @property
    def model(self):
        with self._initialization:
            return self._model

    def fits(self, text):
        document = formatted(self.profile.format, text)
        return len(self.tokenizer(document, truncation=False, verbose=False)["input_ids"]) <= self.profile.context

    def _encode(self, rows, query=False):
        import torch

        if any(not isinstance(text, str) or not text.strip() for text in rows):
            raise ValueError("Embedding input must contain non-empty text")
        if not rows:
            return []
        model, tokenizer = self.model, self.tokenizer
        profile = self.profile
        vectors = []
        with torch.inference_mode():
            for start in range(0, len(rows), self.batch_size):
                inputs = [formatted(profile.format, text, query) for text in rows[start:start + self.batch_size]]
                tokens = tokenizer(inputs, padding=True, truncation=False, return_tensors="pt", verbose=False)
                if tokens.input_ids.shape[1] > profile.context:
                    raise ValueError("Embedding input exceeds the configured model context")
                tokens = tokens.to(self.device)
                hidden = model(**tokens).last_hidden_state
                vectors.extend(pooled_vectors(hidden, tokens.attention_mask, profile.pool).cpu().tolist())
        if not all(valid_vector(vector, profile.dimension) for vector in vectors):
            raise ValueError("Encoder returned a vector with invalid dimension or normalization")
        return vectors

    def embed_documents(self, texts):
        return self._encode([texts] if isinstance(texts, str) else list(texts))

    def embed_query(self, question):
        return self._encode([question], query=True)[0]


@lru_cache(maxsize=1)
def _encoder(profile, device):
    return EmbeddingEncoder(profile, device)


def get_encoder():
    profile, device = configured_profile()
    with _ENCODER_LOCK:
        return _encoder(profile, device)
