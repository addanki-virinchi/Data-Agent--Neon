import json

import pytest
from psycopg import sql

from evaluate import score_report
from local_db import DEFAULT_TABLE, PROJECT_DIR, connect_local, local_database_settings
from profile_table import get_metadata
from quality_checks import (
    NEAR_COLUMNS,
    build_rules,
    check_column,
    check_duplicate_groups,
    fuzzy_matches,
    near_identity_rows,
    record_key,
    run_checks,
)


@pytest.fixture(scope="module")
def local_url():
    url, _ = local_database_settings()
    return url


def test_fixture_matches_independent_answer_key(local_url):
    answer_key = json.loads((PROJECT_DIR / "seed_answer_key.json").read_text(encoding="utf-8"))
    report = run_checks(local_url, DEFAULT_TABLE, collect_matches=True)
    matched, unexpected, missed = score_report(report, answer_key)
    assert len(matched) == 11
    assert not unexpected
    assert not missed


def test_default_report_contains_masked_examples_and_no_raw_keys(local_url):
    report = run_checks(local_url, DEFAULT_TABLE)
    assert report["row_count"] == 1000
    assert all(len(finding["sample_rows"]) <= 5 for finding in report["findings"])
    findings = {finding["type"]: finding for finding in report["findings"]}
    assert findings["invalid_email"]["sample_rows"] == [{"email": "aaaa@aaaa.com"}]
    assert findings["exact_duplicate"]["row_count"] == 2
    assert findings["near_duplicate"]["row_count"] == 2
    serialized = json.dumps(report)
    for private_value in ("invalid-email", "fake-0010", "example.test", '"matches"'):
        assert private_value not in serialized


def test_dates_cover_text_leap_days_and_native_infinity(local_url):
    with connect_local(local_url) as connection, connection.cursor() as cursor:
        cursor.execute("""
            CREATE TEMP TABLE dq_format_test (
                id integer PRIMARY KEY, available_date text, other_date date
            ) ON COMMIT DROP
        """)
        cursor.execute("""
            INSERT INTO dq_format_test VALUES
                (1, '2024-02-29', '2024-02-29'), (2, '2023-02-29', '2023-02-28'),
                (3, '2024-2-29', 'infinity'), (4, NULL, NULL), (5, '  ', NULL)
        """)
        cursor.execute("SELECT nspname FROM pg_namespace WHERE oid = pg_my_temp_schema()")
        (schema,) = cursor.fetchone()
        columns, primary_key, _, _ = get_metadata(cursor, schema, "dq_format_test")
        table = sql.Identifier(schema, "dq_format_test")
        key = record_key(primary_key, collect_matches=True)
        results = {
            rule.column: check_column(cursor, table, key, rule, collect_matches=True)
            for rule in build_rules(columns) if rule.kind == "invalid_date"
        }
        assert sorted(results["available_date"]["matches"]) == [[2], [3]]
        assert results["other_date"]["matches"] == [[3]]
        connection.rollback()


def test_trigram_finds_a_typo_when_extension_is_available(local_url):
    with connect_local(local_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")
        if not cursor.fetchone():
            pytest.skip("The local Postgres installation does not include pg_trgm.")
        cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        cursor.execute("""
            SELECT n.nspname FROM pg_extension AS e JOIN pg_namespace AS n ON n.oid = e.extnamespace
            WHERE e.extname = 'pg_trgm'
        """)
        (extension_schema,) = cursor.fetchone()
        cursor.execute("""
            CREATE TEMP TABLE dq_fuzzy_test (
                id integer PRIMARY KEY, first_name text, last_name text, email text
            ) ON COMMIT DROP
        """)
        cursor.execute("""
            INSERT INTO dq_fuzzy_test VALUES
                (1, 'Christopher', 'Example', 'sample@example.test'),
                (2, 'Christopherr', 'Example', 'sample@example.test'),
                (3, 'Alex', 'Different', 'sample@example.test')
        """)
        table = sql.Identifier("pg_temp", "dq_fuzzy_test")
        key = record_key(["id"], collect_matches=True)
        identities = near_identity_rows(table, key, sql.SQL("to_jsonb(t) - 'id'"))
        finding = check_duplicate_groups(
            cursor, fuzzy_matches(identities, extension_schema), "near_duplicate",
            NEAR_COLUMNS, "pg_trgm", collect_matches=True,
        )
        assert finding["group_count"] == 1
        assert finding["row_count"] == 2
        assert sorted(finding["matches"][0]) == [1, 2]
        connection.rollback()
