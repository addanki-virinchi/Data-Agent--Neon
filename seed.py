"""Create the 1,000-row synthetic profile fixture and its answer key."""

import json
import os
import sys
from datetime import date
from tempfile import NamedTemporaryFile

import psycopg
from psycopg import sql
from psycopg.types.json import Json

from local_db import DEFAULT_TABLE, PROJECT_DIR, connect_local, database_error, local_database_settings, split_table


FIXTURE_MARKER = "DataAgent synthetic profiles v1"
ANSWER_KEY = PROJECT_DIR / "seed_answer_key.json"


def make_fixture():
    rows = []
    for index in range(1, 1001):
        rows.append({
            "profile_id": f"fake-{index:04d}",
            "first_name": f"Given{index:04d}",
            "last_name": f"Family{index:04d}",
            "email": f"profile{index:04d}@example.test",
            "phone": f"+1-202-555-01{index % 100:02d}",
            "years_experience": index % 31,
            "city": ["Austin", "Boston", "Seattle"][index % 3],
            "state_code": ["TX", "MA", "WA"][index % 3],
            "open_to_work": index % 2 == 0,
            "job_type_prefs": [["full_time"], ["part_time"]][index % 2],
            "pay_min_hourly": 25 + index % 50,
            "available_date": date(2030, 1, 1 + index % 28),
            "merged_into": None,
        })

    issues = []
    changes = (
        (1, "first_name", "", "missing_required"),
        (2, "last_name", " \t ", "missing_required"),
        (3, "email", "invalid-email", "invalid_email"),
        (4, "phone", "123-ABC", "invalid_phone"),
        (5, "years_experience", -3, "out_of_range"),
        (6, "years_experience", 125, "out_of_range"),
        (7, "city", "  Austin  ", "whitespace"),
        (8, "state_code", "wa", "casing"),
    )
    for index, column, value, issue_type in changes:
        row = rows[index - 1]
        row[column] = value
        issues.append({"type": issue_type, "columns": [column], "row_keys": [row["profile_id"]]})

    exact_source, exact_copy = rows[9], rows[10]
    rows[10] = {**exact_source, "profile_id": exact_copy["profile_id"]}
    issues.append({
        "type": "exact_duplicate",
        "row_keys": [exact_source["profile_id"], exact_copy["profile_id"]],
    })

    near_source, near_copy = rows[19], rows[20]
    near_copy["first_name"] = near_source["first_name"].lower()
    near_copy["last_name"] = near_source["last_name"]
    near_copy["email"] = near_source["email"].upper()
    issues.append({
        "type": "near_duplicate",
        "columns": ["first_name", "last_name", "email"],
        "row_keys": [near_source["profile_id"], near_copy["profile_id"]],
    })
    issues.append({"type": "casing", "columns": ["email"], "row_keys": [near_copy["profile_id"]]})
    rows[29]["merged_into"] = rows[28]["profile_id"]
    rows[30]["email"] = None
    return rows, issues


def seed_database(url, rows):
    table = sql.Identifier(*split_table(DEFAULT_TABLE))
    columns = tuple(rows[0])
    identifiers = sql.SQL(", ").join(map(sql.Identifier, columns))
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '15s'")
        cursor.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)", (1930871913,))
        cursor.execute(
            "SELECT c.oid, pg_catalog.obj_description(c.oid, 'pg_class') "
            "FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_namespace AS n "
            "ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s",
            split_table(DEFAULT_TABLE),
        )
        existing = cursor.fetchone()
        if existing:
            if existing[1] != FIXTURE_MARKER:
                raise ValueError(f"{DEFAULT_TABLE} already exists and belongs to another fixture.")
            cursor.execute(sql.SQL("SELECT {} FROM {} ORDER BY profile_id").format(identifiers, table))
            if cursor.fetchall() != [tuple(row[column] for column in columns) for row in rows]:
                raise ValueError(f"The existing fixture in {DEFAULT_TABLE} has changed.")
            return False

        cursor.execute(sql.SQL("""
            CREATE TABLE {} (
                profile_id varchar PRIMARY KEY,
                first_name varchar NOT NULL,
                last_name varchar NOT NULL,
                email varchar,
                phone varchar,
                years_experience smallint NOT NULL,
                city varchar,
                state_code varchar,
                open_to_work boolean NOT NULL,
                job_type_prefs json NOT NULL,
                pay_min_hourly numeric,
                available_date date,
                merged_into varchar REFERENCES {} (profile_id)
            )
        """).format(table, table))
        cursor.execute(sql.SQL("COMMENT ON TABLE {} IS {}").format(table, sql.Literal(FIXTURE_MARKER)))
        insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            table, identifiers, sql.SQL(", ").join(sql.Placeholder() for _ in columns)
        )
        cursor.executemany(insert, [
            tuple(Json(row[column]) if column == "job_type_prefs" else row[column] for column in columns)
            for row in rows
        ])
    return True


def write_answer_key(rows, issues):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=ANSWER_KEY.parent, delete=False) as handle:
        temporary = handle.name
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"table": DEFAULT_TABLE, "row_count": len(rows), "issues": issues}, handle, indent=2)
            handle.write("\n")
        os.replace(temporary, ANSWER_KEY)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    try:
        url, _ = local_database_settings()
        rows, issues = make_fixture()
        created = seed_database(url, rows)
        write_answer_key(rows, issues)
    except psycopg.Error as error:
        print(database_error(error), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    action = "Created" if created else "Verified existing"
    print(f"{action} {DEFAULT_TABLE} with {len(rows):,} synthetic profiles.")
    print(f"Answer key: {ANSWER_KEY.name} ({len(issues)} labeled issues)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
