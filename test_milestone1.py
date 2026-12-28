import json
import subprocess
import sys
from decimal import Decimal

import pytest

from local_db import DEFAULT_TABLE, PROJECT_DIR, connect_local, local_database_settings
from profile_table import get_metadata, profile
from seed import ANSWER_KEY, make_fixture, seed_database


@pytest.fixture(scope="module")
def local_url():
    url, _ = local_database_settings()
    return url


def test_seed_matches_answer_key_and_can_be_rerun(local_url):
    rows, issues = make_fixture()
    assert seed_database(local_url, rows) is False
    key = json.loads(ANSWER_KEY.read_text(encoding="utf-8"))
    assert key["row_count"] == len(rows) == 1000
    assert key["table"] == DEFAULT_TABLE
    assert key["issues"] == issues
    assert len(issues) == 11


def test_profile_reports_fixture_statistics(local_url):
    result = profile(local_url, DEFAULT_TABLE)
    assert result["row_count"] == 1000
    assert result["primary_key"] == ["profile_id"]
    assert len(result["foreign_keys"]) == 1
    foreign_key = result["foreign_keys"][0]
    assert foreign_key["incoming"] and foreign_key["outgoing"]
    assert "FOREIGN KEY (merged_into)" in foreign_key["definition"]
    assert result["triggers"] == []
    columns = {column["name"]: column for column in result["columns"]}
    assert len(columns) == 13
    assert columns["profile_id"]["distinct_count"] == 1000
    assert columns["first_name"]["nullable"] is False
    assert columns["first_name"]["blank_count"] == 1
    assert columns["last_name"]["blank_count"] == 1
    assert columns["email"]["null_count"] == 1
    assert columns["merged_into"]["null_count"] == 999
    assert (columns["years_experience"]["min"], columns["years_experience"]["max"]) == (-3, 125)
    assert (columns["pay_min_hourly"]["min"], columns["pay_min_hourly"]["max"]) == (
        Decimal(25), Decimal(74),
    )
    assert columns["job_type_prefs"]["postgres_type"] == "json"
    assert columns["job_type_prefs"]["distinct_count"] == 2


def test_profile_cli_reports_missing_table():
    result = subprocess.run(
        [sys.executable, str(PROJECT_DIR / "profile_table.py"), "--table", "public.no_such_dq_table"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "Table public.no_such_dq_table was not found" in result.stderr
    assert not result.stdout


def test_metadata_reports_a_user_trigger_and_missing_primary_key(local_url):
    with connect_local(local_url) as connection, connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE dq_trigger_test (value integer) ON COMMIT DROP")
        cursor.execute("""
            CREATE FUNCTION pg_temp.dq_before_insert() RETURNS trigger
            LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END;'
        """)
        cursor.execute("""
            CREATE TRIGGER dq_before_insert BEFORE INSERT ON dq_trigger_test
            FOR EACH ROW EXECUTE FUNCTION pg_temp.dq_before_insert()
        """)
        cursor.execute("SELECT nspname FROM pg_namespace WHERE oid = pg_my_temp_schema()")
        (schema,) = cursor.fetchone()
        _, primary_key, _, triggers = get_metadata(cursor, schema, "dq_trigger_test")
        assert primary_key == []
        assert triggers[0]["name"] == "dq_before_insert"
        assert triggers[0]["mode"] == "origin"
        assert "BEFORE INSERT" in triggers[0]["definition"]
        connection.rollback()
