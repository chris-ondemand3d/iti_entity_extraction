"""Shared environment/config loading for the entity-extraction and graph-loading scripts."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

UMLS_API_KEY = os.environ.get("UMLS_API_KEY")
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD")


def require(*names):
    missing = [n for n in names if not globals().get(n)]
    if missing:
        raise SystemExit(
            f"Missing required config: {', '.join(missing)}. "
            f"Copy .env.example to .env and fill in the values."
        )
