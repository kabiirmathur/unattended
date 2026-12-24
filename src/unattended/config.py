"""Settings, read once from the environment (and an optional local .env that is never committed)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    # One Postgres server. Each run can use its own database so tests never share state.
    pg_admin_dsn: str = field(default_factory=lambda: env("UA_PG_ADMIN", "postgresql:///postgres"))
    db_name: str = field(default_factory=lambda: env("UA_DB", "unattended"))
    pg_host: str = field(default_factory=lambda: env("UA_PG_HOST", ""))
    pg_port: str = field(default_factory=lambda: env("UA_PG_PORT", "5432"))
    # Models. Local by default; any OpenAI-compatible endpoint works (Groq, Cerebras, Gemini's compatibility API).
    model: str = field(default_factory=lambda: env("UA_MODEL", "ollama/llama3.2:1b"))
    embed_model: str = field(default_factory=lambda: env("UA_EMBED_MODEL", "nomic-embed-text"))
    ollama_url: str = field(default_factory=lambda: env("OLLAMA_URL", "http://127.0.0.1:11434"))
    cassette_mode: str = field(default_factory=lambda: env("UA_CASSETTE", "auto"))  # live | record | replay | auto
    # The clock the business runs on. Fixed by default so every eval is repeatable.
    clock: str = field(default_factory=lambda: env("UA_NOW", "2027-01-04T09:00:00+00:00"))
    stripe_key: str = field(default_factory=lambda: env("STRIPE_SECRET_KEY", ""))
    spans_dir: str = field(default_factory=lambda: env("UA_SPANS", str(ROOT / "spans")))

    def dsn(self, role: str, password: str, db: str | None = None) -> str:
        host = f"host={self.pg_host} port={self.pg_port} " if self.pg_host else ""
        pw = f" password={password}" if password else ""
        return f"{host}dbname={db or self.db_name} user={role}{pw} options='-c TimeZone=UTC'"


S = Settings()


def now() -> datetime:
    """The business clock. Real time only when UA_NOW=real."""
    if S.clock == "real":
        return datetime.now(UTC)
    return datetime.fromisoformat(S.clock)
