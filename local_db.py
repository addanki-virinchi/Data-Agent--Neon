"""Shared configuration and connection helpers for the local milestone."""

from pathlib import Path
import re

import psycopg
from dotenv import dotenv_values
from psycopg.conninfo import conninfo_to_dict


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_TABLE = "public.dq_test_profiles"
IDENTIFIER = r'"(?:[^"]|"")*"|[^".]+'
TABLE_REFERENCE = re.compile(rf"\s*({IDENTIFIER})(?:\s*\.\s*({IDENTIFIER}))?\s*")


def local_database_settings():
    settings = dotenv_values(PROJECT_DIR / ".env", encoding="utf-8-sig", interpolate=False)
    url = settings.get("LOCAL_DATABASE_URL")
    if not url:
        raise ValueError("Set LOCAL_DATABASE_URL in the .env file beside this script.")
    try:
        options = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        raise ValueError("LOCAL_DATABASE_URL is not a valid Postgres connection string.") from None
    if (
        options.get("host") != "127.0.0.1"
        or options.get("hostaddr", "127.0.0.1") != "127.0.0.1"
        or options.get("dbname") != "dataagent_test"
        or not options.get("port")
        or "service" in options
    ):
        raise ValueError("Use the dedicated local dataagent_test database at 127.0.0.1 with an explicit port.")
    return url, settings.get("LOCAL_TABLE_NAME") or DEFAULT_TABLE


def connect_local(url):
    return psycopg.connect(url, hostaddr="127.0.0.1", connect_timeout=5)


def split_table(name):
    match = TABLE_REFERENCE.fullmatch(name)
    if not match or "\x00" in name:
        raise ValueError("Use a table name or schema.table.")
    parts = [value.strip() for value in match.groups() if value is not None]
    parts = [part[1:-1].replace('""', '"') if part.startswith('"') else part for part in parts]
    if any(not part.strip() for part in parts):
        raise ValueError("Use a table name or schema.table.")
    return tuple(parts) if len(parts) == 2 else ("public", parts[0])


def database_error(error):
    state = f" SQLSTATE {error.sqlstate}." if error.sqlstate else ""
    if isinstance(error, psycopg.OperationalError) and not error.sqlstate:
        return "Could not connect to local Postgres. Check that it is running and .env is correct."
    return f"Postgres operation failed.{state}"
