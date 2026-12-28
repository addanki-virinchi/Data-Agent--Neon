"""Connection boundary for Neon URLs supplied through the local app."""

import re

import certifi
import psycopg
from psycopg.conninfo import conninfo_to_dict


def connect_neon(url):
    try:
        options = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        raise ValueError("Enter a valid Neon Postgres connection URL.") from None
    host = options.get("host", "")
    if not re.fullmatch(r"(?i)ep-[a-z0-9-]+(?:\.[a-z0-9-]+)+\.neon\.tech", host) or not all(
        options.get(key) for key in ("user", "password", "dbname")
    ):
        raise ValueError("Enter a Neon endpoint URL with a database, role, and password.")
    return psycopg.connect(
        host=host, port=options.get("port", "5432"), dbname=options["dbname"], user=options["user"],
        password=options["password"], sslmode="verify-full", sslrootcert=certifi.where(),
        channel_binding="require", connect_timeout=10, prepare_threshold=None,
    )
