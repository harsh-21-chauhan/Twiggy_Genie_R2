from __future__ import annotations

import json
import os
import socket
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)

DATASET_DIR = BASE_DIR / "twiggy_genie_v1"
IS_VERCEL = bool(os.getenv("VERCEL"))

JWT_SECRET = os.getenv("JWT_SECRET", "twiggy-genie-dev-secret-key-2026")
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 24 * 35  # Valid past Jan 31 judging window

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.meta.ai/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "muse-spark-1.3").strip()
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "muse-ember-1.1").strip()

# Muse Spark pricing ($ per 1M tokens)
LLM_INPUT_PRICE_PER_1M = float(os.getenv("LLM_INPUT_PRICE_PER_1M", "1.25"))
LLM_CACHED_INPUT_PRICE_PER_1M = float(os.getenv("LLM_CACHED_INPUT_PRICE_PER_1M", "0.15"))
LLM_OUTPUT_PRICE_PER_1M = float(os.getenv("LLM_OUTPUT_PRICE_PER_1M", "4.25"))

# Hard cap strictly under $30.00
LLM_SPEND_CAP_USD = min(29.50, float(os.getenv("LLM_SPEND_CAP_USD", "29.50")))


def resolve_database_config(raw_url: str | None = None) -> tuple[str, dict]:
    """Normalize Neon Postgres or fallback SQLite URL for SQLAlchemy async drivers."""
    url = (raw_url if raw_url is not None else os.getenv("DATABASE_URL", "")).strip()
    if not url:
        if IS_VERCEL:
            return "sqlite+aiosqlite:////tmp/twiggy_genie.db", {"timeout": 30}
        db_path = BASE_DIR / "twiggy_genie.db"
        return f"sqlite+aiosqlite:///{db_path}", {"timeout": 30}

    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    connect_args: dict = {}
    if url.startswith("postgresql+asyncpg://"):
        parts = urlsplit(url)
        hostname = parts.hostname or ""
        is_pooler = "-pooler" in hostname

        query_items = parse_qsl(parts.query, keep_blank_values=True)
        filtered_query: list[tuple[str, str]] = []
        needs_ssl = False
        for key, value in query_items:
            lower_key = key.lower()
            if lower_key == "sslmode":
                if value.lower() not in ("disable", "allow"):
                    needs_ssl = True
                continue
            if lower_key in ("channel_binding", "options"):
                continue
            filtered_query.append((key, value))
        if needs_ssl:
            connect_args["ssl"] = "require"
        connect_args["timeout"] = 10
        connect_args["command_timeout"] = 30
        if is_pooler:
            # PgBouncer transaction pooler compatibility for asyncpg
            connect_args["statement_cache_size"] = 0

        netloc = parts.netloc
        # Fallback if local ISP/campus DNS fails to resolve *.neon.tech (on Vercel, native DNS succeeds instantly)
        if hostname.endswith(".neon.tech"):
            try:
                socket.getaddrinfo(hostname, parts.port or 5432)
            except socket.gaierror:
                resolved_ip = _resolve_a_record_doh(hostname)
                if resolved_ip:
                    ep_id = hostname.split(".")[0].replace("-pooler", "")
                    connect_args.setdefault("server_settings", {})["options"] = f"endpoint={ep_id}"
                    userinfo = netloc.rsplit("@", 1)[0] + "@" if "@" in netloc else ""
                    port_suffix = f":{parts.port}" if parts.port else ""
                    netloc = f"{userinfo}{resolved_ip}{port_suffix}"

        url = urlunsplit(
            (parts.scheme, netloc, parts.path, urlencode(filtered_query), parts.fragment)
        )

    return url, connect_args


def _resolve_a_record_doh(hostname: str) -> str | None:
    """Resolve A record via public Google DNS-over-HTTPS when local router DNS fails."""
    try:
        doh_url = f"https://dns.google/resolve?name={hostname}&type=A"
        with urllib.request.urlopen(doh_url, timeout=5.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for ans in payload.get("Answer") or []:
            if ans.get("type") == 1 and ans.get("data"):
                return str(ans["data"])
    except Exception:
        return None
    return None
