"""Compile, preview, approve, apply, and undo narrowly scoped data fixes."""

import hashlib
import hmac
import json
from dataclasses import dataclass
from uuid import uuid4

from psycopg import IsolationLevel, sql
from psycopg.types.json import Jsonb
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from local_db import connect_local, split_table
from profile_table import TEXT_TYPES, get_metadata


ROW_LIMIT = 500
TRANSFORMS = {
    "trim": sql.SQL("pg_catalog.regexp_replace({}::text, '^[[:space:]]+|[[:space:]]+$', '', 'g')"),
    "lower_domain": sql.SQL(
        "pg_catalog.split_part({0}, '@', 1) || '@' || pg_catalog.lower(pg_catalog.split_part({0}, '@', 2))"
    ),
    "upper": sql.SQL("pg_catalog.upper({})"),
}
DELETES = {"delete_exact", "delete_near"}


class FixError(ValueError):
    pass


@dataclass(frozen=True)
class FixPlan:
    table: str
    kind: str
    primary_key: tuple
    keys: tuple
    column: str | None = None
    keep: tuple | None = None
    reason: str = ""


@dataclass(frozen=True)
class DryRun:
    plan: FixPlan
    statement: str
    identity: tuple
    before: dict
    after: dict
    affected: int
    approval_hash: str


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def make_plan(table, kind, primary_key, keys, *, column=None, keep=None, reason=""):
    def as_key(value):
        return tuple(value) if isinstance(value, (tuple, list)) else (value,)
    plan = FixPlan(table, kind, tuple(primary_key), tuple(as_key(key) for key in keys),
                   column, as_key(keep) if keep is not None else None, reason)
    check_plan(plan)
    return plan


def check_plan(plan):
    schema, _ = split_table(plan.table)
    if schema in {"dq_audit", "information_schema", "pg_catalog"} or schema.startswith("pg_"):
        raise FixError("Fixes require a user table.")
    if not plan.primary_key or len(set(plan.primary_key)) != len(plan.primary_key):
        raise FixError("A primary key is required for fixes.")
    if not 1 <= len(plan.keys) <= ROW_LIMIT:
        raise FixError(f"Select between 1 and {ROW_LIMIT} rows.")
    all_keys = (*plan.keys, plan.keep) if plan.keep is not None else plan.keys
    if any(len(key) != len(plan.primary_key) or any(
        type(value) not in {str, int, float, bool} for value in key
    ) for key in all_keys) or len({encode(key) for key in all_keys}) != len(all_keys):
        raise FixError("Use distinct, non-null values for every primary-key column.")
    if plan.kind in DELETES:
        if plan.column is not None or plan.keep is None:
            raise FixError("Choose the duplicate row to keep before preparing a deletion.")
    elif plan.kind not in TRANSFORMS or not plan.column or plan.column in plan.primary_key or plan.keep is not None:
        raise FixError("Use an allowed transform on a non-key column.")


def key_filter(primary_key, keys, *, qualifier=None):
    columns = [sql.Identifier(qualifier, column) if qualifier else sql.Identifier(column)
               for column in primary_key]
    each = sql.SQL(" AND ").join(sql.SQL("{} = %s").format(column) for column in columns)
    condition = sql.SQL(" OR ").join(sql.SQL("({})").format(each) for _ in keys)
    return sql.SQL("({})").format(condition), tuple(value for key in keys for value in key)


def compile_plan(plan):
    check_plan(plan)
    table = sql.Identifier(*split_table(plan.table))
    condition, parameters = key_filter(plan.primary_key, plan.keys)
    if plan.kind in DELETES:
        statement = sql.SQL("DELETE FROM ONLY {} WHERE {}").format(table, condition)
    else:
        column = sql.Identifier(plan.column)
        expression = TRANSFORMS[plan.kind].format(column)
        statement = sql.SQL("UPDATE ONLY {} SET {} = {} WHERE {}").format(
            table, column, expression, condition
        )
    return statement, parameters


def validate_sql(candidate, plan):
    expected, _ = compile_plan(plan)
    # Exact template matching rejects changes even when two statements parse to similar trees.
    if candidate != expected.as_string():
        raise FixError("The SQL does not match the approved, primary-key-scoped template.")
    try:
        statements = parse(candidate, read="postgres")
    except SqlglotError:
        raise FixError("The generated SQL could not be parsed as one Postgres fix.") from None
    expected_type = exp.Delete if plan.kind in DELETES else exp.Update
    if len(statements) != 1 or not isinstance(statements[0], expected_type) or not statements[0].args.get("where"):
        raise FixError("A fix must be one UPDATE or DELETE with a primary-key predicate.")


def database_identity(cursor, table):
    cursor.execute(
        "SELECT current_database(), current_user, pg_catalog.to_regclass(%s)::oid",
        (table.as_string(cursor),),
    )
    return cursor.connection.info.host, cursor.connection.info.port, *cursor.fetchone()


def guard_table(cursor, plan, *, for_write=True):
    schema, name = split_table(plan.table)
    table = sql.Identifier(schema, name)
    cursor.execute("SET LOCAL statement_timeout = '15s'")
    cursor.execute("SET LOCAL search_path = pg_catalog, pg_temp")
    mode = sql.SQL("SHARE ROW EXCLUSIVE") if for_write else sql.SQL("ACCESS SHARE")
    cursor.execute(sql.SQL("LOCK TABLE ONLY {} IN {} MODE").format(table, mode))
    columns, primary_key, _, triggers = get_metadata(cursor, schema, name)
    if tuple(primary_key) != plan.primary_key:
        raise FixError("The table primary key changed or does not match this plan.")
    cursor.execute("""
        SELECT c.relkind, c.relispartition, EXISTS (
            SELECT 1 FROM pg_rewrite AS r WHERE r.ev_class = c.oid AND r.ev_enabled <> 'D'
        )
        FROM pg_class AS c WHERE c.oid = pg_catalog.to_regclass(%s)
    """, (table.as_string(cursor),))
    if cursor.fetchone() != ("r", False, False):
        raise FixError("Fixes require an ordinary table without active rewrite rules.")
    enabled = [trigger["name"] for trigger in triggers if trigger["mode"] != "disabled"]
    if enabled:
        raise FixError("Active user triggers may cause side effects. Fix blocked: " + ", ".join(enabled))

    metadata = {column["name"]: column for column in columns}
    if plan.column is not None:
        target = metadata.get(plan.column)
        if not target or target["type_schema"] != "pg_catalog" or target["postgres_type"] not in TEXT_TYPES:
            raise FixError("The selected transform requires a text column.")
        if plan.kind == "lower_domain" and plan.column != "email" and not plan.column.endswith("_email"):
            raise FixError("Email-domain normalization requires an email column.")
        cursor.execute("""
            SELECT 1 FROM pg_constraint AS c
            JOIN pg_attribute AS a ON a.attrelid = c.confrelid AND a.attnum = ANY(c.confkey)
            WHERE c.contype = 'f' AND c.confrelid = pg_catalog.to_regclass(%s)
              AND c.confupdtype IN ('c', 'n', 'd') AND a.attname = %s
        """, (table.as_string(cursor), plan.column))
    else:
        cursor.execute("""
            SELECT 1 FROM pg_constraint
            WHERE contype = 'f' AND confrelid = pg_catalog.to_regclass(%s)
              AND confdeltype IN ('c', 'n', 'd')
        """, (table.as_string(cursor),))
    if cursor.fetchone():
        raise FixError("The foreign-key action could modify rows outside this fix.")
    return table


def snapshots(cursor, table, primary_key, keys, *, projection=None):
    condition, parameters = key_filter(primary_key, keys, qualifier="t")
    key = sql.SQL("jsonb_build_array({})").format(
        sql.SQL(", ").join(sql.Identifier("t", column) for column in primary_key)
    )
    row_value = projection if projection is not None else sql.SQL("pg_catalog.to_jsonb(t)")
    cursor.execute(sql.SQL("""
        SELECT {}::text, ({})::text, t.xmin::text
        FROM ONLY {} AS t WHERE {}
    """).format(key, row_value, table, condition), parameters)
    return {row_key: {"row": value, "version": version} for row_key, value, version in cursor.fetchall()}


def approval_digest(plan, statement, identity, before, after, count):
    # Predicted rows have no new transaction ID until the approved write runs.
    payload = (statement, identity, plan.keys, plan.keep, before,
               {key: item["row"] for key, item in after.items()}, count)
    return hashlib.sha256(encode(payload).encode()).hexdigest()


def dry_run(url, plan, *, connect=connect_local):
    command, _ = compile_plan(plan)
    statement = command.as_string()
    validate_sql(statement, plan)
    watched = (*plan.keys, plan.keep) if plan.keep else plan.keys
    with connect(url) as connection:
        connection.read_only = True
        connection.isolation_level = IsolationLevel.REPEATABLE_READ
        with connection.cursor() as cursor:
            table = guard_table(cursor, plan, for_write=False)
            identity = database_identity(cursor, table)
            before = snapshots(cursor, table, plan.primary_key, watched)
            if len(before) != len(watched):
                raise FixError("Some selected rows are missing. Refresh the finding and try again.")
            if plan.kind in DELETES:
                after = snapshots(cursor, table, plan.primary_key, (plan.keep,))
            else:
                expression = TRANSFORMS[plan.kind].format(sql.Identifier("t", plan.column))
                projection = sql.SQL("""
                    pg_catalog.to_jsonb(
                        pg_catalog.jsonb_populate_record(t, pg_catalog.jsonb_build_object({}, {}))
                    )
                """).format(sql.Literal(plan.column), expression)
                after = snapshots(cursor, table, plan.primary_key, plan.keys, projection=projection)
                if all(item["row"] == after[key]["row"] for key, item in before.items()):
                    raise FixError("The selected transform would leave every row unchanged.")
    count = len(plan.keys)
    digest = approval_digest(plan, statement, identity, before, after, count)
    return DryRun(plan, statement, identity, before, after, count, digest)


def initialize_audit(cursor):
    cursor.execute("CREATE SCHEMA IF NOT EXISTS dq_audit")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS dq_audit.runs (
            run_id uuid PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            undone_at timestamptz, approval_hash text NOT NULL, target_table text NOT NULL,
            plan jsonb NOT NULL, identity jsonb NOT NULL, before_rows jsonb NOT NULL,
            after_rows jsonb NOT NULL
        )
    """)
    guard_audit(cursor)


def guard_audit(cursor):
    cursor.execute("LOCK TABLE ONLY dq_audit.runs IN ROW EXCLUSIVE MODE")
    cursor.execute("""
        SELECT c.relkind = 'r' AND NOT c.relispartition
            AND NOT EXISTS (
                SELECT 1 FROM pg_trigger AS t
                WHERE t.tgrelid = c.oid AND NOT t.tgisinternal AND t.tgenabled <> 'D'
            )
            AND NOT EXISTS (
                SELECT 1 FROM pg_rewrite AS r WHERE r.ev_class = c.oid AND r.ev_enabled <> 'D'
            )
            AND NOT EXISTS (
                SELECT 1 FROM pg_constraint AS fk
                WHERE fk.confrelid = c.oid AND fk.contype = 'f' AND fk.confupdtype IN ('c', 'n', 'd')
            )
        FROM pg_class AS c WHERE c.oid = 'dq_audit.runs'::regclass
    """)
    if cursor.fetchone() != (True,):
        raise FixError("The audit table has configuration that could cause additional writes.")


def apply_fix(url, preview, approval_hash, *, connect=connect_local):
    plan = preview.plan
    command, parameters = compile_plan(plan)
    validate_sql(preview.statement, plan)
    expected = approval_digest(plan, preview.statement, preview.identity,
                               preview.before, preview.after, preview.affected)
    if not hmac.compare_digest(expected, preview.approval_hash) or not hmac.compare_digest(expected, approval_hash):
        raise FixError("Approval does not match this SQL, row selection and preview.")
    watched = (*plan.keys, plan.keep) if plan.keep else plan.keys
    run_id = uuid4()
    with connect(url) as connection, connection.cursor() as cursor:
        table = guard_table(cursor, plan)
        if database_identity(cursor, table) != preview.identity:
            raise FixError("This approval belongs to another table or connection.")
        before = snapshots(cursor, table, plan.primary_key, watched)
        if before != preview.before:
            raise FixError("Rows changed since the preview. Review a fresh preview.")

        initialize_audit(cursor)
        cursor.execute("""
            INSERT INTO dq_audit.runs
                (run_id, approval_hash, target_table, plan, identity, before_rows, after_rows)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (run_id, expected, plan.table, Jsonb(plan.__dict__), Jsonb(preview.identity),
              Jsonb(before), Jsonb({})))
        cursor.execute(command, parameters)
        if cursor.rowcount != preview.affected:
            raise FixError("Affected row count differs from the preview. Changes rolled back.")
        after = snapshots(cursor, table, plan.primary_key, watched)
        if approval_digest(plan, preview.statement, preview.identity, before, after, preview.affected) != expected:
            raise FixError("Actual result differs from the approved preview. Changes rolled back.")
        cursor.execute("UPDATE dq_audit.runs SET after_rows = %s WHERE run_id = %s", (Jsonb(after), run_id))
    return str(run_id)


def undo_fix(url, run_id, *, expected_table=None, connect=connect_local):
    with connect(url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '15s'")
        cursor.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        cursor.execute("SELECT pg_catalog.to_regclass('dq_audit.runs')")
        if cursor.fetchone()[0] is None:
            raise FixError("There are no saved fixes in this database.")
        guard_audit(cursor)
        cursor.execute("""
            SELECT plan, identity, before_rows, after_rows, undone_at
            FROM dq_audit.runs WHERE run_id = %s FOR UPDATE
        """, (run_id,))
        record = cursor.fetchone()
        if not record or record[4] is not None:
            raise FixError("No active backup matches that run.")
        data, identity, before, after, _ = record
        plan = make_plan(data["table"], data["kind"], data["primary_key"], data["keys"],
                         column=data["column"], keep=data["keep"], reason=data["reason"])
        if expected_table and split_table(plan.table) != split_table(expected_table):
            raise FixError("The backup belongs to another table.")
        table = guard_table(cursor, plan)
        watched = (*plan.keys, plan.keep) if plan.keep else plan.keys
        if tuple(identity) != database_identity(cursor, table) or snapshots(cursor, table, plan.primary_key, watched) != after:
            raise FixError("Rows or table changed since the fix. Undo stopped before writing.")
        if plan.kind in DELETES:
            cursor.execute("""
                SELECT attname FROM pg_attribute WHERE attrelid = pg_catalog.to_regclass(%s)
                AND attnum > 0 AND NOT attisdropped AND attgenerated = '' ORDER BY attnum
            """, (table.as_string(cursor),))
            fields = sql.SQL(", ").join(sql.Identifier(name) for (name,) in cursor.fetchall())
            restore = sql.SQL("""
                INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE
                SELECT {} FROM pg_catalog.jsonb_populate_recordset(NULL::{}, %s::jsonb)
            """).format(table, fields, fields, table)
            deleted = "[" + ",".join(item["row"] for key, item in before.items() if key not in after) + "]"
            cursor.execute(restore, (deleted,))
        else:
            column = sql.Identifier(plan.column)
            for key in plan.keys:
                condition, parameters = key_filter(plan.primary_key, (key,))
                cursor.execute(sql.SQL("""
                    UPDATE ONLY {} SET {} = (pg_catalog.jsonb_populate_record(NULL::{}, %s::jsonb)).{}
                    WHERE {}
                """).format(table, column, table, column, condition),
                    (pre_fix_row(key, before), *parameters))
        restored = snapshots(cursor, table, plan.primary_key, watched)
        if {key: item["row"] for key, item in restored.items()} != {
            key: item["row"] for key, item in before.items()
        }:
            raise FixError("Restored rows differ from the backup. Undo rolled back.")
        cursor.execute("UPDATE dq_audit.runs SET undone_at = clock_timestamp() WHERE run_id = %s", (run_id,))


def pre_fix_row(key, before):
    for saved_key, item in before.items():
        if tuple(json.loads(saved_key)) == key:
            return item["row"]
    raise FixError("The audit backup does not contain an approved row.")
