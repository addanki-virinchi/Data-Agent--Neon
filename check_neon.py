"""Check a Postgres table connection or list its columns."""

import argparse
import os
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("probe", "schema"),
                        help="Run only the probe or schema check. The default runs both.")
    parser.add_argument("--table", help="Override TABLE_NAME from .env.")
    args = parser.parse_args()

    try:
        import psycopg
        from dotenv import dotenv_values
        from psycopg import sql
    except ImportError:
        print('Install dependencies with python -m pip install "psycopg[binary]" python-dotenv.',
              file=sys.stderr)
        return 2

    env_path = Path(__file__).resolve().with_name(".env")
    try:
        settings = dotenv_values(env_path, encoding="utf-8-sig", interpolate=False)
    except OSError:
        print("Could not read the .env file next to this script.", file=sys.stderr)
        return 2

    table_name = args.table or settings.get("TABLE_NAME") or "public.profiles"
    parts = table_name.split(".")
    if len(parts) == 1:
        parts.insert(0, "public")
    if len(parts) != 2 or any(not part.strip() or "\x00" in part for part in parts):
        parser.error("TABLE_NAME must be a table name or schema.table.")
    schema, table = parts

    url = (
        settings.get("DATABASE_URL")
        or settings.get("NEON_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or os.environ.get("NEON_DATABASE_URL")
    )
    if not url:
        print("Fill in DATABASE_URL in the .env file next to this script.", file=sys.stderr)
        return 2

    stage = "connection"
    try:
        with psycopg.connect(url, connect_timeout=10) as connection:
            print("Connected to Postgres.")
            connection.read_only = True
            with connection.cursor() as cursor:
                stage = "schema lookup"
                cursor.execute("SET LOCAL statement_timeout = '10s'")
                cursor.execute(
                    """
                    SELECT column_name, data_type, udt_name, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    ORDER BY ordinal_position
                    """,
                    (schema, table),
                )
                columns = cursor.fetchall()
                if not columns:
                    print("Table not found or no columns are visible to this role.",
                          file=sys.stderr)
                    return 1

                if args.mode != "probe":
                    print(f"Columns in {schema}.{table}")
                    for name, data_type, udt_name, nullable in columns:
                        print(f"{name}\t{data_type} ({udt_name})\tnullable={nullable}")
                if args.mode != "schema":
                    stage = "sample query"
                    cursor.execute(
                        sql.SQL("SELECT * FROM {} LIMIT %s").format(
                            sql.Identifier(schema, table)
                        ),
                        (100,),
                    )
                    print(f"Sample SELECT succeeded. Rows returned: {cursor.rowcount}.")
    except psycopg.Error as error:
        state = f" SQLSTATE {error.sqlstate}." if error.sqlstate else ""
        print(f"Postgres {stage} failed.{state}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
