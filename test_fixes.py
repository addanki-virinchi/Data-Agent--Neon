from dataclasses import replace
from uuid import uuid4

import pytest
from psycopg import Cursor
from psycopg import sql

from fixes import FixError, apply_fix, compile_plan, dry_run, make_plan, undo_fix, validate_sql
from local_db import connect_local, local_database_settings
from quality_checks import run_checks
from proposals import propose


@pytest.fixture
def fixture_table():
    url, _ = local_database_settings()
    name = "dq_fix_test_" + uuid4().hex[:12]
    table = sql.Identifier("public", name)
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE TABLE {} (id integer PRIMARY KEY, city text)").format(table))
        cursor.execute(sql.SQL("INSERT INTO {} VALUES (1, ' Austin '), (2, ' Austin '), (3, 'Seattle')").format(table))
    try:
        yield url, f"public.{name}", table
    finally:
        with connect_local(url) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(table))
            cursor.execute("SELECT to_regclass('dq_audit.runs')")
            if cursor.fetchone()[0]:
                cursor.execute("DELETE FROM dq_audit.runs WHERE target_table = %s", (f"public.{name}",))


def read_rows(url, table):
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("SELECT * FROM {} ORDER BY id").format(table))
        return cursor.fetchall()


def trim_plan(table):
    return make_plan(table, "trim", ["id"], [1], column="city")


def connect_preview(url):
    class ReadOnlyCursor(Cursor):
        def execute(self, query, *args, **kwargs):
            assert self.connection.read_only
            text = query.as_string(self) if isinstance(query, sql.Composable) else query
            assert text.split()[0].upper() in {"SELECT", "LOCK", "SET"}
            return super().execute(query, *args, **kwargs)

    connection = connect_local(url)
    connection.cursor_factory = ReadOnlyCursor
    return connection


def test_validator_rejects_unscoped_or_modified_sql():
    plan = trim_plan("public.fixture")
    command, parameters = compile_plan(plan)
    assert parameters == (1,)
    validate_sql(command.as_string(), plan)
    for unsafe in ("DROP TABLE public.fixture", "TRUNCATE public.fixture",
                   'DELETE FROM public.fixture', command.as_string() + "; DELETE FROM public.other",
                   command.as_string().split(" WHERE ")[0], command.as_string().replace('"fixture"', '"other"')):
        with pytest.raises(FixError):
            validate_sql(unsafe, plan)
    with pytest.raises(FixError, match="primary key"):
        make_plan("public.fixture", "trim", [], [1], column="city")
    with pytest.raises(FixError, match="500"):
        make_plan("public.fixture", "trim", ["id"], range(501), column="city")
    with pytest.raises(FixError, match="row to keep"):
        make_plan("public.fixture", "delete_near", ["id"], [1])


def test_update_preview_approval_verify_and_undo(fixture_table):
    url, name, table = fixture_table
    original = read_rows(url, table)
    preview = dry_run(url, trim_plan(name), connect=connect_preview)
    assert preview.affected == 1
    assert read_rows(url, table) == original
    with pytest.raises(FixError, match="Approval"):
        apply_fix(url, preview, "wrong-approval")
    with pytest.raises(FixError, match="Approval"):
        apply_fix(url, replace(preview, affected=2), preview.approval_hash)
    run_id = apply_fix(url, preview, preview.approval_hash)
    assert read_rows(url, table) == [(1, "Austin"), *original[1:]]
    result = run_checks(url, name, only="whitespace", column="city")
    assert result["findings"][0]["row_count"] == 1
    undo_fix(url, run_id)
    assert read_rows(url, table) == original
    with pytest.raises(FixError, match="No active backup"):
        undo_fix(url, run_id)


def test_delete_and_undo_restore_the_exact_rows(fixture_table):
    url, name, table = fixture_table
    original = read_rows(url, table)
    plan = make_plan(name, "delete_exact", ["id"], [2], keep=1)
    preview = dry_run(url, plan, connect=connect_preview)
    assert read_rows(url, table) == original
    run_id = apply_fix(url, preview, preview.approval_hash)
    assert read_rows(url, table) == [original[0], original[2]]
    assert not run_checks(url, name, only="exact_duplicate")["findings"]
    undo_fix(url, run_id)
    assert read_rows(url, table) == original


def test_plan_refuses_concurrent_row_change(fixture_table):
    url, name, table = fixture_table
    preview = dry_run(url, trim_plan(name))
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("UPDATE {} SET city = %s WHERE id = 1").format(table), ("Boston",))
    with pytest.raises(FixError, match="changed since the preview"):
        apply_fix(url, preview, preview.approval_hash)
    assert read_rows(url, table)[0] == (1, "Boston")


def test_cascading_delete_is_blocked(fixture_table):
    url, name, table = fixture_table
    child = sql.Identifier("public", name.split(".")[1] + "_child")
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE TABLE {} (fk integer REFERENCES {} ON DELETE CASCADE)").format(child, table))
        cursor.execute(sql.SQL("INSERT INTO {} VALUES (2)").format(child))
    try:
        with pytest.raises(FixError, match="foreign-key action"):
            dry_run(url, make_plan(name, "delete_exact", ["id"], [2], keep=1))
    finally:
        with connect_local(url) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP TABLE {}").format(child))


def test_undo_refuses_to_overwrite_a_later_edit(fixture_table):
    url, name, table = fixture_table
    preview = dry_run(url, trim_plan(name))
    run_id = apply_fix(url, preview, preview.approval_hash)
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("UPDATE {} SET city = %s WHERE id = 1").format(table), ("Boston",))
    with pytest.raises(FixError, match="changed since the fix"):
        undo_fix(url, run_id)
    assert read_rows(url, table)[0] == (1, "Boston")


def test_active_user_trigger_blocks_a_fix(fixture_table):
    url, name, table = fixture_table
    function = sql.Identifier("public", name.split(".")[1] + "_trigger")
    with connect_local(url) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL(
            "CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END;'"
        ).format(function))
        cursor.execute(sql.SQL(
            "CREATE TRIGGER inspect_update BEFORE UPDATE ON {} FOR EACH ROW EXECUTE FUNCTION {}()"
        ).format(table, function))
    try:
        with pytest.raises(FixError, match="inspect_update"):
            dry_run(url, trim_plan(name))
    finally:
        with connect_local(url) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP TRIGGER inspect_update ON {}").format(table))
            cursor.execute(sql.SQL("DROP FUNCTION {}()").format(function))


def test_proposal_exposes_only_opaque_row_tokens_and_rejects_changed_selection(monkeypatch):
    finding = {"type": "casing", "columns": ["email"], "description": "Domain casing differs."}

    def respond(_policy, payload):
        allowed = payload["allowed_plan"]
        assert allowed["row_keys"] == ["row-1"]
        assert "sensitive-key" not in str(payload)
        return {**allowed, "reason": "Normalize the domain while preserving the mailbox."}

    monkeypatch.setattr("proposals.provider_json", lambda _: respond)
    plan = propose("public.profiles", finding, ["id"], ["sensitive-key"], settings={"demo": True})
    statement, parameters = compile_plan(plan)
    assert parameters == ("sensitive-key",)
    assert "lower" in statement.as_string()
    validate_sql(statement.as_string(), plan)
    monkeypatch.setattr("proposals.provider_json", lambda _: lambda *_: {"row_keys": ["unapproved"]})
    with pytest.raises(FixError, match="outside the allowed"):
        propose("public.profiles", finding, ["id"], ["sensitive-key"], settings={"demo": True})
