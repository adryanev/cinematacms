"""Typed access to CinemataCMS runtime environment variables."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)


def env_bool(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def env_csv(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


def env_optional_csv(name, default=None):
    value = os.getenv(name)
    if value is None:
        return default
    if value.strip().lower() == "__none__":
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def env_float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def env_optional_bool(name, default=None):
    if name not in os.environ:
        return default
    if os.environ[name].strip().lower() == "__none__":
        return None
    return env_bool(name, False)


REDIS_DEFAULT_DATABASE_COUNT = 16


def broker_url_beside_cache(cache_url):
    """Return the cache's Redis with the next database number, for the Celery broker.

    Clearing the cache flushes its whole database, so the queued tasks live in another one.
    Raises ValueError when the URL does not carry its database number in its path.
    """
    parts = urlsplit(cache_url)
    names_database_elsewhere = parts.scheme not in {"redis", "rediss"} or "db" in parse_qs(parts.query)
    if names_database_elsewhere:
        raise ValueError(f"cannot read the Redis database number of a {parts.scheme} cache URL")
    cache_database = int(parts.path.strip("/") or 0)
    broker_database = (cache_database + 1) % REDIS_DEFAULT_DATABASE_COUNT
    return urlunsplit(parts._replace(path=f"/{broker_database}"))


def env_optional_str(name, default=None):
    value = os.getenv(name)
    if value is None:
        return default
    if value.strip().lower() == "__none__":
        return None
    return value
