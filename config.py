"""Configuration loader with built-in .env support."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv_file(env_path: Path) -> None:
    """Load key=value pairs from a .env file without overwriting existing env vars."""
    if not env_path.is_file():
        return

    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]
    except ImportError:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    else:
        load_dotenv(dotenv_path=env_path, override=False)


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _parse_int(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _parse_float(name: str, raw: str) -> float:
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got: {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    user_string_session: str
    bot_token: str
    admin_ids: frozenset[int]
    db_path: Path
    default_delay_seconds: float
    max_retries: int
    log_level: str


def load_config(env_file: str | Path = ".env") -> Config:
    """Load and validate runtime configuration from environment / .env file."""
    _load_dotenv_file(Path(env_file))

    api_id = _parse_int("API_ID", _require_env("API_ID"))
    api_hash = _require_env("API_HASH")
    user_string_session = _require_env("USER_STRING_SESSION")
    bot_token = _require_env("BOT_TOKEN")

    raw_admins = _require_env("ADMIN_IDS")
    admin_ids_list: list[int] = []
    for part in raw_admins.split(","):
        item = part.strip()
        if not item:
            continue
        admin_ids_list.append(_parse_int("ADMIN_IDS", item))
    if not admin_ids_list:
        raise ValueError("ADMIN_IDS must contain at least one Telegram user ID")

    db_path = Path(os.environ.get("DB_PATH", "data/forwarder.db").strip() or "data/forwarder.db")
    default_delay = _parse_float(
        "DEFAULT_DELAY_SECONDS",
        os.environ.get("DEFAULT_DELAY_SECONDS", "1.5").strip() or "1.5",
    )
    if default_delay < 0:
        raise ValueError("DEFAULT_DELAY_SECONDS must be >= 0")

    max_retries = _parse_int(
        "MAX_RETRIES",
        os.environ.get("MAX_RETRIES", "2").strip() or "2",
    )
    if max_retries < 0:
        raise ValueError("MAX_RETRIES must be >= 0")

    log_level = (os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO").upper()

    return Config(
        api_id=api_id,
        api_hash=api_hash,
        user_string_session=user_string_session,
        bot_token=bot_token,
        admin_ids=frozenset(admin_ids_list),
        db_path=db_path,
        default_delay_seconds=default_delay,
        max_retries=max_retries,
        log_level=log_level,
    )
