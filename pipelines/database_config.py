"""Load database configuration from the chatbot workspace or process environment."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import certifi
from dotenv import load_dotenv


def load_database_env():
    path = Path(__file__).resolve().parents[1] / ".env"
    load_dotenv(path, override=False, encoding="utf-8-sig", interpolate=False)


def aura_connection():
    load_database_env()
    uri = os.environ.get("AURA_NEO4J_URI", "").strip()
    password = os.environ.get("AURA_NEO4J_PASSWORD")
    username = os.environ.get("AURA_NEO4J_USERNAME") or "neo4j"
    if not uri:
        raise ValueError("AURA_NEO4J_URI is empty; check .env and the process environment for overrides")
    parts = urlsplit(uri)
    if (parts.scheme != "neo4j+s" or not parts.hostname or not parts.hostname.endswith(".databases.neo4j.io")
            or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise ValueError("AURA_NEO4J_URI must be the TLS URI of a Neo4j AuraDB instance")
    if not password:
        raise ValueError("AURA_NEO4J_PASSWORD is required")
    # neo4j+s uses the driver's default CA lookup and verifies the hostname.
    # Set a CA bundle for this process without modifying the Windows trust store.
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    return uri, (username, password), os.environ.get("AURA_NEO4J_DATABASE") or "neo4j"


def neo4j_connection(no_auth=False, *, target=None):
    load_database_env()
    target = target or os.environ.get("NEO4J_TARGET", "local")
    if target == "aura":
        if no_auth:
            raise ValueError("AuraDB requires authentication")
        return aura_connection()
    if target != "local":
        raise ValueError("NEO4J_TARGET must be local or aura")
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
