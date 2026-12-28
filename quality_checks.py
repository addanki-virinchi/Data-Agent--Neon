"""Run read-only data quality checks against the configured local table."""

import argparse
import json
import sys
from dataclasses import dataclass

import psycopg
from psycopg import IsolationLevel, sql

from local_db import connect_local, database_error, local_database_settings, split_table
from profile_table import TEXT_TYPES, get_metadata


SAMPLE_LIMIT = 5
NEAR_COLUMNS = ("first_name", "last_name", "email")
EMAIL_ATOM = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
EMAIL_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
EMAIL_PATTERN = rf"^{EMAIL_ATOM}(\.{EMAIL_ATOM})*@{EMAIL_LABEL}(\.{EMAIL_LABEL})+$"
PHONE_PATTERN = r"^\+?[0-9(). -]+$"
DATE_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
NUMERIC_TYPES = {"int2", "int4", "int8", "float4", "float8", "numeric"}
LIMITS = {
    "years_experience": (0, 80),
    "pay_min_hourly": (0, None),
    "lat": (-90, 90),
    "lng": (-180, 180),
}
ISSUES = {
    "missing_required": ("Required value is null, empty, or whitespace-only.", "high", "high"),
    "invalid_email": ("Value does not match the expected email address format.", "medium", "medium"),
    "invalid_phone": ("Value has unexpected phone characters or digit count.", "medium", "medium"),
    "invalid_date": ("Value is not a valid finite date in the expected ISO format.", "medium", "high"),
    "out_of_range": ("Value is outside the configured numeric bounds.", "medium", "high"),
    "whitespace": ("Nonblank value has leading or trailing whitespace.", "low", "high"),
    "casing": ("Email domain or state code casing differs from the field convention.", "low", "medium"),
    "exact_duplicate": ("Rows have equal values after excluding primary key columns.", "high", "high"),
    "near_duplicate": ("Rows have matching normalized identity fields or similar identity text.", "medium", "medium"),
}


@dataclass(frozen=True)
class Rule:
    kind: str
    column: str
    predicate: sql.Composable
    parameters: tuple = ()


def field(name):
    return sql.Identifier("t", name)


def trimmed(value):
    return sql.SQL("regexp_replace({}::text, '^[[:space:]]+|[[:space:]]+$', '', 'g')").format(value)


def normalize(value):
    return sql.SQL("lower({})").format(trimmed(value))


def masked_sample(columns):
    if not columns:
        return sql.SQL("'{}'::jsonb")
    fields = []
    for name in columns:
        value = field(name)
        mask = "aaaa@aaaa.com" if name == "email" or name.endswith("_email") else "[redacted]"
        fields.extend((
            sql.Literal(name),
            sql.SQL(
                "CASE WHEN {} IS NULL THEN NULL WHEN {} = '' THEN '[blank]' ELSE {} END"
            ).format(value, trimmed(value), sql.Literal(mask)),
        ))
    return sql.SQL("jsonb_build_object({})").format(sql.SQL(", ").join(fields))


def build_rules(columns):
    for column in columns:
        name = column["name"]
        kind = column["postgres_type"] if column["type_schema"] == "pg_catalog" else None
        value = field(name)
        text_value = kind in TEXT_TYPES
        cleaned = trimmed(value)
        if not column["nullable"]:
            predicate = sql.SQL("{} IS NULL").format(value)
            if text_value:
                predicate += sql.SQL(" OR {} = ''").format(cleaned)
            yield Rule("missing_required", name, predicate)
        if text_value:
            yield Rule("whitespace", name, sql.SQL("{} <> '' AND {}::text <> {}").format(
                cleaned, value, cleaned
            ))
            if name == "email" or name.endswith("_email"):
                yield Rule("invalid_email", name, sql.SQL("{} <> '' AND {} !~* %s").format(
                    cleaned, cleaned
                ), (EMAIL_PATTERN,))
                domain = sql.SQL("split_part({}, '@', 2)").format(cleaned)
                yield Rule("casing", name, sql.SQL("{} ~* %s AND {} <> lower({})").format(
                    cleaned, domain, domain
                ), (EMAIL_PATTERN,))
            elif name == "phone" or name.endswith("_phone"):
                yield Rule("invalid_phone", name, sql.SQL(
                    "{} <> '' AND ({} !~ %s OR length(regexp_replace({}, '[^0-9]', '', 'g')) NOT BETWEEN 7 AND 15)"
                ).format(cleaned, cleaned, cleaned), (PHONE_PATTERN,))
            elif name == "state_code":
                yield Rule("casing", name, sql.SQL("{} <> upper({})").format(cleaned, cleaned))
            elif name in {"date", "dob"} or name.endswith("_date"):
                yield Rule("invalid_date", name, sql.SQL(
                    "{} <> '' AND ({} !~ %s OR NOT pg_catalog.pg_input_is_valid({}, 'date'))"
                ).format(cleaned, cleaned, cleaned), (DATE_PATTERN,))
        elif kind == "date":
            yield Rule("invalid_date", name, sql.SQL("NOT pg_catalog.isfinite({})").format(value))
        if kind in NUMERIC_TYPES and name in LIMITS:
            lower, upper = LIMITS[name]
            predicate = sql.SQL("{} < %s").format(value)
            parameters = (lower,)
            if upper is None:
                predicate += sql.SQL(" OR {}::text IN ('NaN', 'Infinity')").format(value)
            else:
                predicate += sql.SQL(" OR {} > %s").format(value)
                parameters += (upper,)
            yield Rule("out_of_range", name, predicate, parameters)


def report_item(kind, columns, count, samples):
    description, severity, confidence = ISSUES[kind]
    return {
        "type": kind, "columns": list(columns), "description": description,
        "row_count": count, "sample_rows": samples, "severity": severity,
        "confidence": confidence,
    }


def record_key(primary_key, collect_matches):
    if not primary_key or not collect_matches:
        return sql.SQL("NULL::jsonb")
    if len(primary_key) == 1:
        return sql.SQL("to_jsonb({})").format(field(primary_key[0]))
    return sql.SQL("jsonb_build_array({})").format(sql.SQL(", ").join(map(field, primary_key)))


def check_column(cursor, table, key, rule, collect_matches):
    cursor.execute(sql.SQL("""
        SELECT {}, {}, count(*) OVER ()
        FROM {} AS t
        WHERE {}
        LIMIT %s
    """).format(key, masked_sample((rule.column,)), table, rule.predicate),
        (*rule.parameters, None if collect_matches else SAMPLE_LIMIT))
    rows = cursor.fetchall()
    if not rows:
        return None
    result = report_item(rule.kind, (rule.column,), rows[0][2], [row[1] for row in rows[:SAMPLE_LIMIT]])
    if collect_matches:
        result["matches"] = [[row[0]] for row in rows]
    return result


def check_duplicate_groups(cursor, matched, kind, columns, method, collect_matches):
    keys = sql.SQL("jsonb_agg(row_key ORDER BY ordinal)") if collect_matches else sql.SQL("NULL::jsonb")
    require_distinct = sql.SQL(" AND count(DISTINCT fingerprint) > 1") if method == "normalized" else sql.SQL("")
    cursor.execute(sql.SQL("""
        WITH matched AS ({}),
        ranked AS (
            SELECT *, row_number() OVER (PARTITION BY group_key ORDER BY ordinal) AS position
            FROM matched
        ),
        groups AS (
            SELECT group_key, count(*) AS size, {} AS keys,
                   jsonb_agg(sample ORDER BY position) FILTER (WHERE position <= %s) AS samples
            FROM ranked
            GROUP BY group_key
            HAVING count(*) > 1 {}
        )
        SELECT keys, samples, count(*) OVER (),
               (SELECT count(DISTINCT matched.ordinal) FROM matched JOIN groups USING (group_key))
        FROM groups
        ORDER BY size DESC, group_key
        LIMIT %s
    """).format(matched, keys, require_distinct), (SAMPLE_LIMIT, None if collect_matches else SAMPLE_LIMIT))
    groups = cursor.fetchall()
    if not groups:
        return None
    samples = [sample for group in groups for sample in group[1]][:SAMPLE_LIMIT]
    result = report_item(kind, columns, groups[0][3], samples)
    result.update(method=method, group_count=groups[0][2])
    if collect_matches:
        result["matches"] = [group[0] for group in groups]
    return result


def exact_matches(table, key, fingerprint, examples):
    return sql.SQL("""
        SELECT row_number() OVER () AS ordinal, {} AS row_key, {} AS sample, {} AS group_key
        FROM {} AS t
    """).format(key, examples, fingerprint, table)


def near_identity_rows(table, key, fingerprint):
    names = [normalize(field(name)) for name in NEAR_COLUMNS]
    return sql.SQL("""
        SELECT row_number() OVER () AS ordinal, {} AS row_key, {} AS sample,
               {} AS fingerprint, {} AS first_name, {} AS last_name, {} AS email
        FROM {} AS t
        WHERE {} <> '' AND {} <> '' AND {} <> ''
    """).format(key, masked_sample(NEAR_COLUMNS), fingerprint, *names, table, *names)


def fuzzy_matches(identity_rows, extension_schema):
    similarity = sql.Identifier(extension_schema, "similarity")
    return sql.SQL("""
        WITH identities AS MATERIALIZED ({}),
        pairs AS (
            SELECT a.ordinal AS left_id, b.ordinal AS right_id
            FROM identities AS a
            JOIN identities AS b ON a.ordinal < b.ordinal AND a.last_name = b.last_name
            WHERE (
                a.email = b.email AND a.first_name <> b.first_name
                AND {}(a.first_name, b.first_name) >= 0.7
            ) OR (
                a.first_name = b.first_name AND a.email <> b.email
                AND split_part(a.email, '@', 2) <> ''
                AND split_part(a.email, '@', 2) = split_part(b.email, '@', 2)
                AND {}(split_part(a.email, '@', 1), split_part(b.email, '@', 1)) >= 0.7
            )
        )
        SELECT identity.ordinal, identity.row_key, identity.sample,
               jsonb_build_array(pairs.left_id, pairs.right_id) AS group_key
        FROM pairs
        JOIN identities AS identity ON identity.ordinal IN (pairs.left_id, pairs.right_id)
    """).format(identity_rows, similarity, similarity)


def empty_columns(cursor, table, columns, row_count):
    if not row_count:
        return []
    counts = []
    for column in columns:
        value = field(column["name"])
        empty = sql.SQL("{} IS NULL").format(value)
        if column["type_schema"] == "pg_catalog" and column["postgres_type"] in TEXT_TYPES:
            empty += sql.SQL(" OR {} = ''").format(trimmed(value))
        counts.append(sql.SQL("count(*) FILTER (WHERE {})").format(empty))
    cursor.execute(sql.SQL("SELECT {} FROM {} AS t").format(sql.SQL(", ").join(counts), table))
    return [column["name"] for column, count in zip(columns, cursor.fetchone(), strict=True)
            if count == row_count]


def email_summary(cursor, table, column):
    cursor.execute(sql.SQL("""
        WITH values_to_check AS (
            SELECT {} AS raw, {} AS cleaned FROM {} AS t
        )
        SELECT count(*), count(*) FILTER (WHERE raw IS NULL), count(*) FILTER (WHERE cleaned = ''),
               count(*) FILTER (WHERE cleaned ~* %s),
               count(*) FILTER (WHERE cleaned <> '' AND cleaned !~* %s)
        FROM values_to_check
    """).format(field(column), trimmed(field(column)), table), (EMAIL_PATTERN, EMAIL_PATTERN))
    total, nulls, blanks, valid, invalid = cursor.fetchone()
    return {"column": column, "total": total, "nulls": nulls, "blanks": blanks,
            "format_pass": valid, "malformed": invalid}


def run_checks(url, table_name, *, collect_matches=False, only=None, column=None,
               email_column=None, connect=connect_local):
    schema, name = split_table(table_name)
    table = sql.Identifier(schema, name)
    findings, skipped, coverage = [], [], []
    completeness, email = [], None
    with connect(url) as connection:
        connection.read_only = True
        connection.isolation_level = IsolationLevel.REPEATABLE_READ
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '15s'")
            columns, primary_key, _, triggers = get_metadata(cursor, schema, name)
            if collect_matches and not primary_key:
                raise ValueError("Evaluation requires a primary key to match findings to the answer key.")
            cursor.execute(sql.SQL("SELECT count(*) FROM {}").format(table))
            (row_count,) = cursor.fetchone()
            key = record_key(primary_key, collect_matches)
            rules = list(build_rules(columns))
            if email_column:
                if not any(rule.kind == "invalid_email" and rule.column == email_column for rule in rules):
                    raise ValueError(f"{email_column} is not an available text email column.")
                email = email_summary(cursor, table, email_column)
            if only is None:
                completeness = empty_columns(cursor, table, columns, row_count)
            for rule in rules:
                if (only and rule.kind != only) or (column and rule.column != column):
                    continue
                result = check_column(cursor, table, key, rule, collect_matches)
                coverage.append({"type": rule.kind, "columns": [rule.column],
                                 "rows_flagged": result["row_count"] if result else 0})
                if result:
                    findings.append(result)

            data_columns = [column["name"] for column in columns if column["name"] not in primary_key]
            fingerprint = sql.SQL("to_jsonb(t) - {}::text[]").format(sql.Literal(primary_key))
            if data_columns and only in (None, "exact_duplicate"):
                examples = masked_sample(data_columns[:5])
                result = check_duplicate_groups(cursor, exact_matches(table, key, fingerprint, examples),
                                                "exact_duplicate", (), "non_key_values", collect_matches)
                coverage.append({"type": "exact_duplicate", "columns": [],
                                 "rows_flagged": result["row_count"] if result else 0})
                if result:
                    findings.append(result)

            text_columns = {column["name"] for column in columns
                            if column["type_schema"] == "pg_catalog" and column["postgres_type"] in TEXT_TYPES}
            if only not in (None, "near_duplicate"):
                pass
            elif set(NEAR_COLUMNS) <= text_columns:
                identities = near_identity_rows(table, key, fingerprint)
                normalized = sql.SQL("""
                    SELECT *, jsonb_build_array(first_name, last_name, email) AS group_key
                    FROM ({}) AS identities
                """).format(identities)
                result = check_duplicate_groups(cursor, normalized, "near_duplicate", NEAR_COLUMNS,
                                                "normalized", collect_matches)
                coverage.append({"type": "near_duplicate", "columns": list(NEAR_COLUMNS),
                                 "method": "normalized", "rows_flagged": result["row_count"] if result else 0})
                if result:
                    findings.append(result)
                cursor.execute("""
                    SELECT n.nspname FROM pg_catalog.pg_extension AS e
                    JOIN pg_catalog.pg_namespace AS n ON n.oid = e.extnamespace
                    WHERE e.extname = 'pg_trgm'
                """)
                extension = cursor.fetchone()
                if extension:
                    result = check_duplicate_groups(cursor, fuzzy_matches(identities, extension[0]),
                                                    "near_duplicate", NEAR_COLUMNS, "pg_trgm", collect_matches)
                    coverage.append({"type": "near_duplicate", "columns": list(NEAR_COLUMNS),
                                     "method": "pg_trgm", "rows_flagged": result["row_count"] if result else 0})
                    if result:
                        findings.append(result)
                else:
                    skipped.append("pg_trgm is absent. Normalized near-duplicate checking ran.")
            else:
                skipped.append("Near-duplicate checking requires text first_name, last_name, and email columns.")
    return {"table": f"{schema}.{name}", "row_count": row_count, "primary_key": primary_key,
            "triggers": triggers, "findings": findings, "skipped": skipped, "checks": coverage,
            "empty_columns": completeness, "email_summary": email}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", help="Override LOCAL_TABLE_NAME from .env.")
    args = parser.parse_args()
    try:
        url, table = local_database_settings()
        report = run_checks(url, args.table or table)
    except psycopg.Error as error:
        print(database_error(error), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
