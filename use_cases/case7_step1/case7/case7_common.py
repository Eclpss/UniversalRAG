import os
import re

from dotenv import load_dotenv
from neo4j import GraphDatabase

load_dotenv()


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing environment variable: {name} (see .env.example)")
    return value


def get_driver():
    return GraphDatabase.driver(
        env("NEO4J_URI"), auth=(env("NEO4J_USER"), env("NEO4J_PASSWORD"))
    )


def load_config(session):
    rows = session.run("MATCH (c:Config) RETURN c.key AS k, c.value AS v")
    return {r["k"]: r["v"] for r in rows}


def split_list(value):
    return [x.strip() for x in (value or "").split("|") if x.strip()]


def normalize_alias(text, honorifics):
    """Lowercase, drop punctuation and honorifics: 'Pak Budi.' -> 'budi'."""
    cleaned = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return " ".join(w for w in cleaned.split() if w not in honorifics)


def normalize_phone(raw, country_code):
    """'0812-000' / '+62 812 000' / '62812000' -> '62812000'."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    if digits.startswith("0"):
        return country_code + digits[1:]
    return digits
