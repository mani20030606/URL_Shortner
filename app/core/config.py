import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _load_env_file(env_path: Path) -> None:
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


_load_env_file(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./shortener.db")
    id_offset: int = int(os.getenv("ID_OFFSET", "100000"))
    reserved_aliases: frozenset[str] = frozenset(
        {"health", "shorten", "stats", "docs", "redoc", "openapi.json"}
    )


settings = Settings()
