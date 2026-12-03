"""Load database configuration from the chatbot workspace or process environment."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


def load_database_env():
    path = Path(__file__).resolve().parents[1] / ".env"
    load_dotenv(path, override=False, encoding="utf-8-sig", interpolate=False)


def neo4j_connection(no_auth=False):
    load_database_env()
    uri = os.environ.get("CDKG_NEO4J_URI")
    if not uri:
        raise ValueError("CDKG_NEO4J_URI is required")
    if no_auth or os.environ.get("CDKG_NEO4J_NO_AUTH", "").lower() == "true":
        if urlsplit(uri).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Unauthenticated Neo4j requires loopback")
        auth = None
    else:
        password = os.environ.get("CDKG_NEO4J_PASSWORD")
        if not password:
            raise ValueError("CDKG_NEO4J_PASSWORD is required")
        auth = (os.environ.get("CDKG_NEO4J_USERNAME") or "neo4j", password)
    return uri, auth, os.environ.get("CDKG_NEO4J_DATABASE") or "neo4j"
