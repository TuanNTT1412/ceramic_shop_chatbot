"""Offline configuration and release checks, plus opt-in model cache preparation."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
RELEASES = ROOT / "data" / "releases"
VECTOR_MANIFEST = ROOT / "artifacts" / "vector_index" / "manifest.json"
MODEL_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model.safetensors",
)


class SetupError(Exception):
    """An error message that contains no configuration values."""


def read_json(path):
    return json.loads(path.read_bytes())


def verify_files(directory, manifest):
    for name, expected in manifest["files"].items():
        path = (directory / name).resolve()
        if (not path.is_relative_to(directory.resolve()) or not path.is_file()
                or sha256(path.read_bytes()).hexdigest() != expected):
            raise SetupError(f"Missing or modified release file in {directory.name}: {name}")
    return len(manifest["files"]) + 1


def check_config(*, chat):
    from pipelines.database_config import load_database_env, neo4j_connection
    from psycopg.conninfo import conninfo_to_dict

    if not (ROOT / ".env").is_file():
        raise SetupError("Supply the deployment .env in the repository root.")
    load_database_env()
    if os.environ.get("NEO4J_TARGET") != "aura":
        raise SetupError("The Windows deployment scripts require NEO4J_TARGET=aura.")
    try:
        neo4j_connection()
    except (ValueError, OSError):
        raise SetupError("Check AURA_NEO4J_URI, AURA_NEO4J_PASSWORD and TLS configuration.") from None
    try:
        if not os.environ.get("CPKG_POSTGRES_DSN", "").strip():
            raise ValueError
        conninfo_to_dict(os.environ["CPKG_POSTGRES_DSN"])
    except Exception:
        raise SetupError("Supply a valid CPKG_POSTGRES_DSN for Neon.") from None
    if chat:
        from app.llm_provider import ProviderError, generation_models
        from app.openrouter import configured_int

        if len(os.environ.get("CHATBOT_INTERNAL_SECRET", "")) < 32:
            raise SetupError("CHATBOT_INTERNAL_SECRET must contain at least 32 characters.")
        if os.environ.get("INTENT_MODE", "hybrid") not in {"hybrid", "rule", "llm"}:
            raise SetupError("Check INTENT_MODE.")
        try:
            generation_models()
        except ProviderError:
            raise SetupError("Check CHAT_LLM_PROVIDER and its configured credential and model IDs.") from None
        try:
            return configured_int("CHATBOT_PORT", 8019, 1, 65535)
        except ProviderError:
            raise SetupError("Check CHATBOT_PORT.") from None


def prepare(*, offline):
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import LocalEntryNotFoundError
    import torch

    from app.embedding import get_encoder
    from pipelines.product_graph.worker import Config
    from pipelines.vector_index.domain import current_release, expected_chunks, require_active

    check_config(chat=True)
    Config.from_env()
    if torch.__version__ != "2.15.0+cpu" or torch.version.cuda or torch.version.hip:
        raise SetupError("Install the PyTorch 2.15.0 CPU wheel with setup.ps1.")
    published = read_json(VECTOR_MANIFEST)
    domain = published["domain"]
    encoder = get_encoder()
    if encoder.device != "cpu" or encoder.profile.dtype != "float32":
        raise SetupError("This setup uses EMBEDDING_DEVICE=cpu and EMBEDDING_DTYPE=float32.")
    try:
        release = current_release()
    except (OSError, ValueError):
        raise SetupError("KB or KG release is missing or does not match its pinned checksums.") from None
    kg, kb_version, _, _ = release
    file_count = sum(verify_files(RELEASES / version, read_json(RELEASES / version / "manifest.json"))
                     for version in (kb_version, kg.version))
    generation, contract, _ = expected_chunks(release, encoder.profile)
    if (published["status"] != "ready" or domain["release"] != generation
            or any(domain.get(key) != value for key, value in contract.items())):
        raise SetupError("Embedding profile or KB/KG release differs from the deployed vector manifest.")
    require_active({**domain, "ready": True, "token": "setup-validation",
                    "policyIndexName": published["policy"]["indexName"]}, encoder.profile)
    profile = encoder.profile
    for name in MODEL_FILES:
        try:
            hf_hub_download(profile.model, name, revision=profile.revision, local_files_only=True, token=False)
        except LocalEntryNotFoundError:
            if offline:
                raise SetupError(f"Missing cached model file: {name}. Run setup.ps1 online.") from None
            hf_hub_download(profile.model, name, revision=profile.revision, token=False)
    # Exercise the same local-only loaders as runtime without encoding any inputs.
    _ = encoder.tokenizer, encoder.model
    print(f"Verified {file_count} release files and the CPU encoder {profile.model} at {profile.revision}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "port", "worker-config"))
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(offline=args.offline)
        elif args.action == "port":
            print(check_config(chat=True))
        else:
            from pipelines.product_graph.worker import Config

            check_config(chat=False)
            Config.from_env()
    except SetupError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Setup check failed ({type(error).__name__}). Check dependencies, releases and configuration.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
