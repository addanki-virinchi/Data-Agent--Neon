from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from local_db import PROJECT_DIR, split_table
from profile_search import ProfileSearch, load_provider_details, parse_profile_search, search_profiles


def test_parse_state_city_and_resume_presence():
    query = "I want to fetch the profiles who are in Alabama, whose city is in Alabama and have resumes."
    assert parse_profile_search(query) == ProfileSearch("Alabama", has_resume=True)
    assert parse_profile_search("Show profiles in Birmingham, AL without resumes") == ProfileSearch(
        "Alabama", "Birmingham", False
    )
    assert parse_profile_search("Find profiles in Birmingham who have a resume") == ProfileSearch(
        city="Birmingham", has_resume=True
    )
    assert parse_profile_search("Is the email field valid in all rows?") is None
    assert parse_profile_search("How many providers in Alabama have resumes?").count_only
    assert parse_profile_search("Show me providers who have an email or phone") == ProfileSearch(has_contact=True)
    with pytest.raises(ValueError, match="missing contact details"):
        parse_profile_search("Show me providers in Alabama without email or phone")
    assert split_table('public."New_provider"') == ("public", "New_provider")


def test_search_uses_read_only_parameterized_sql_and_returns_rows(monkeypatch):
    cursor = MagicMock()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchall.return_value = [("p1", "Birmingham", "AL", True, 1)]
    columns = [{"name": name, "postgres_type": kind, "type_schema": "pg_catalog"}
               for name, kind in (("profile_id", "varchar"), ("city", "varchar"), ("state_code", "varchar"),
                                  ("resume_url", "text"), ("resume_sections", "json"))]
    monkeypatch.setattr("profile_search.get_columns", lambda *args: columns)
    connect = Mock(return_value=connection)
    report = search_profiles("test-db", "public.profiles", ProfileSearch("Alabama", "Birmingham", True),
                             connect=connect)
    sql, parameters = cursor.execute.call_args.args
    assert connection.read_only is True
    assert sql.as_string().startswith("SELECT ")
    assert parameters == ("AL", "ALABAMA", "Birmingham", 25)
    assert report["total"] == 1
    assert report["rows"] == [{"profile_id": "p1", "city": "Birmingham", "state_code": "AL", "has_resume": True}]


def test_provider_listing_caps_read_without_waiting_for_count(monkeypatch):
    cursor = MagicMock()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    provider = UUID(int=1)
    cursor.fetchall.side_effect = [[("AL",), ("ALABAMA",)], [(provider, "AL", "a@example.test", None, True)] * 26]
    columns = [{"name": name, "postgres_type": kind, "type_schema": "pg_catalog"}
               for name, kind in (("provider_id", "uuid"), ("state_code", "text"), ("resume_url", "text"),
                                  ("email", "text"), ("phone", "text"))]
    monkeypatch.setattr("profile_search.get_columns", lambda *_: columns)

    result = search_profiles("fixture", 'public."New_provider"', ProfileSearch("Alabama", has_resume=True),
                             connect=lambda _: connection)
    statement, values = cursor.execute.call_args.args
    assert '"t"."state_code" = ANY(%s)' in statement.as_string()
    assert '"t"."email"' in statement.as_string() and '"t"."phone"' in statement.as_string()
    assert "count(*)" not in statement.as_string().lower()
    assert values == (["AL", "ALABAMA"], 26)
    assert result["total"] is None and len(result["rows"]) == 25
    assert result["contact_required"] is True
    assert result["rows"][0]["provider_id"] == str(provider)
    assert result["rows"][0]["email"] == "a@example.test" and result["rows"][0]["phone"] is None


def test_full_details_use_only_returned_ids_and_keep_contact_rule():
    provider = UUID(int=1)
    cursor = MagicMock()
    cursor.description = [SimpleNamespace(name=name) for name in ("provider_id", "email", "resume_sections")]
    cursor.fetchall.return_value = [(provider, "a@example.test", {"summary": "example"})]
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor

    details = load_provider_details("fixture", [str(provider)], connect=lambda _: connection)
    query, parameters = cursor.execute.call_args.args
    assert connection.read_only
    assert "SELECT t.*" in query.as_string()
    assert '"t"."provider_id" = ANY(%s)' in query.as_string()
    assert '"t"."email"' in query.as_string() and '"t"."phone"' in query.as_string()
    assert parameters == ([provider], [provider])
    assert details == [{"provider_id": str(provider), "email": "a@example.test",
                        "resume_sections": '{"summary": "example"}'}]


def test_group_query_returns_aggregate_counts_with_contact_filter(monkeypatch):
    cursor, connection = MagicMock(), MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchall.side_effect = [[("AL",)], [("Birmingham", 3)]]
    columns = [{"name": field, "postgres_type": "text", "type_schema": "pg_catalog"}
               for field in ("state_code", "city", "email", "phone")]
    monkeypatch.setattr("profile_search.get_columns", lambda *_: columns)
    result = search_profiles("fixture", 'public."New_provider"', ProfileSearch(state="Alabama", group_by="city"),
                             connect=lambda _: connection)
    statement, parameters = cursor.execute.call_args.args
    assert connection.read_only
    assert "GROUP BY 1" in statement.as_string()
    assert '"t"."email"' in statement.as_string() and '"t"."phone"' in statement.as_string()
    assert parameters == (["AL"],)
    assert result["rows"] == [{"city": "Birmingham", "providers": 3}]
