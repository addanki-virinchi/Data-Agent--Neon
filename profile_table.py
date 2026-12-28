"""Validate and profile a table in the local DataAgent database."""

import argparse
import json
import sys

import psycopg
from psycopg import IsolationLevel, sql

from local_db import connect_local, database_error, local_database_settings, split_table


TEXT_TYPES = {"text", "varchar", "bpchar", "name"}
RANGE_TYPES = TEXT_TYPES | {
    "int2", "int4", "int8", "float4", "float8", "numeric",
    "date", "time", "timetz", "timestamp", "timestamptz", "interval",
}
NATIVE_DISTINCT_TYPES = RANGE_TYPES | {"bool", "uuid", "jsonb", "bytea"}


def get_columns(cursor, schema, table):
    cursor.execute("""
        SELECT c.column_name, c.data_type, c.udt_schema, c.udt_name, c.is_nullable
        FROM information_schema.tables AS t
        JOIN information_schema.columns AS c
          ON (c.table_catalog, c.table_schema, c.table_name) =
             (t.table_catalog, t.table_schema, t.table_name)
        WHERE t.table_schema = %s AND t.table_name = %s
          AND t.table_type IN ('BASE TABLE', 'LOCAL TEMPORARY')
        ORDER BY c.ordinal_position
    """, (schema, table))
    columns = [
        {
            "name": name, "data_type": data_type, "type_schema": type_schema,
            "postgres_type": postgres_type, "nullable": nullable == "YES",
        }
        for name, data_type, type_schema, postgres_type, nullable in cursor.fetchall()
    ]
    if not columns:
        raise ValueError(f"Table {schema}.{table} was not found or is not visible to this role.")
    return columns


def get_metadata(cursor, schema, table):
    columns = get_columns(cursor, schema, table)
    cursor.execute("""
        SELECT a.attname
        FROM pg_catalog.pg_constraint AS con
        CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS key(attnum, position)
        JOIN pg_catalog.pg_attribute AS a ON a.attrelid = con.conrelid AND a.attnum = key.attnum
        WHERE con.conrelid = pg_catalog.to_regclass(%s) AND con.contype = 'p'
        ORDER BY key.position
    """, (sql.Identifier(schema, table).as_string(cursor),))
    primary_key = [name for (name,) in cursor.fetchall()]

    cursor.execute("""
        SELECT con.conname, con.conrelid::regclass::text, con.confrelid::regclass::text,
               con.conrelid = target.oid, con.confrelid = target.oid,
               pg_catalog.pg_get_constraintdef(con.oid)
        FROM pg_catalog.to_regclass(%s) AS target(oid)
        JOIN pg_catalog.pg_constraint AS con
          ON con.conrelid = target.oid OR con.confrelid = target.oid
        WHERE con.contype = 'f'
        ORDER BY con.conname, con.conrelid
    """, (sql.Identifier(schema, table).as_string(cursor),))
    foreign_keys = [
        {
            "name": name, "from_table": source, "to_table": target,
            "outgoing": outgoing, "incoming": incoming, "definition": definition,
        }
        for name, source, target, outgoing, incoming, definition in cursor.fetchall()
    ]

    cursor.execute("""
        SELECT tgname, tgenabled, pg_catalog.pg_get_triggerdef(oid)
        FROM pg_catalog.pg_trigger
        WHERE tgrelid = pg_catalog.to_regclass(%s) AND NOT tgisinternal
        ORDER BY tgname
    """, (sql.Identifier(schema, table).as_string(cursor),))
    trigger_modes = {"O": "origin", "D": "disabled", "R": "replica", "A": "always"}
    triggers = [
        {"name": name, "mode": trigger_modes[mode], "definition": definition}
        for name, mode, definition in cursor.fetchall()
    ]
    return columns, primary_key, foreign_keys, triggers


def add_column_statistics(cursor, schema, table, columns):
    expressions = [sql.SQL("count(*)")]
    statistics = []
    for column in columns:
        identifier = sql.Identifier(column["name"])
        native_type = column["postgres_type"] if column["type_schema"] == "pg_catalog" else None
        metrics = [("null_count", sql.SQL("count(*) FILTER (WHERE {} IS NULL)").format(identifier))]
        if native_type in TEXT_TYPES:
            metrics.append(("blank_count", sql.SQL(
                "count(*) FILTER (WHERE {} ~ '^[[:space:]]*$')"
            ).format(identifier)))
        distinct = identifier
        column["distinct_basis"] = "value"
        if native_type == "json":
            distinct = sql.SQL("{}::jsonb").format(identifier)
            column["distinct_basis"] = "jsonb"
        elif native_type not in NATIVE_DISTINCT_TYPES:
            distinct = sql.SQL("{}::text").format(identifier)
            column["distinct_basis"] = "text"
        metrics.append(("distinct_count", sql.SQL("count(DISTINCT {})").format(distinct)))
        if native_type in RANGE_TYPES:
            metrics.extend((
                ("min", sql.SQL("min({})").format(identifier)),
                ("max", sql.SQL("max({})").format(identifier)),
            ))
        statistics.extend((column, name) for name, _ in metrics)
        expressions.extend(expression for _, expression in metrics)

    cursor.execute(sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(expressions), sql.Identifier(schema, table)
    ))
    row_count, *values = cursor.fetchone()
    for (column, name), value in zip(statistics, values, strict=True):
        column[name] = value
    return row_count


def profile(url, table_name, *, connect=connect_local):
    schema, table = split_table(table_name)
    with connect(url) as connection:
        connection.read_only = True
        connection.isolation_level = IsolationLevel.REPEATABLE_READ
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '15s'")
            columns, primary_key, foreign_keys, triggers = get_metadata(cursor, schema, table)
            row_count = add_column_statistics(cursor, schema, table, columns)
    return {
        "table": f"{schema}.{table}",
        "row_count": row_count,
        "primary_key": primary_key,
        "foreign_keys": foreign_keys,
        "triggers": triggers,
        "columns": columns,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", help="Override LOCAL_TABLE_NAME from .env.")
    args = parser.parse_args()
    try:
        url, table = local_database_settings()
        report = profile(url, args.table or table)
    except psycopg.Error as error:
        print(database_error(error), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
