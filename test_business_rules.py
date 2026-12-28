from unittest.mock import Mock

import pytest
from psycopg import sql

from business_rules import compile_rule, evaluate_rules, resolve_columns, retrieve_passages


EXAMPLE = {
    "required": ["email", "phone"], "required_mode": "any",
    "conditions": [{"column": "is_listable", "operator": "eq", "value": True}], "condition_mode": "all",
}
KINDS = {"email": "text", "phone": "text", "is_listable": "boolean"}


def test_retrieval_selects_matching_rule_and_blank_question_checks_all():
    text = "Listable profiles must have email or phone.\nA completed profile requires a city."
    matches, count = retrieve_passages(text, "Which rules mention email?")
    assert count == 2
    assert [item["id"] for item in matches] == [1]
    assert [item["id"] for item in retrieve_passages(text, "Check contact rules")[0]] == [1]
    assert len(retrieve_passages(text)[0]) == 2


def test_rule_compiler_binds_values_and_rejects_unknown_fields():
    condition, required, values = compile_rule(EXAMPLE, KINDS)
    assert '"t"."is_listable" = %s' in condition.as_string()
    assert " OR " in required.as_string()
    assert values == (True,)
    with pytest.raises(ValueError, match="existing required fields"):
        compile_rule({**EXAMPLE, "required": ["missing_column"]}, KINDS)
    invalid = {"column": "is_listable", "operator": "eq", "value": "not a boolean"}
    with pytest.raises(ValueError, match="Unsupported comparison"):
        compile_rule({**EXAMPLE, "conditions": [invalid]}, KINDS)


def test_field_aliases_are_resolved_against_schema_locally():
    raw = {**EXAMPLE, "required": ["email_address", "phone_number"],
           "conditions": [{"column": "listable", "operator": "eq", "value": True}]}
    assert resolve_columns(raw, KINDS) == EXAMPLE


def test_report_only_executes_parameterized_select_and_tracks_skips():
    cursor = Mock()
    cursor.fetchone.return_value = (45, 12, 12)
    inputs = [
        ({"id": 1, "text": "Contact policy"}, {"rule": EXAMPLE}),
        ({"id": 2, "text": "Unknown policy"}, {"rule": None, "note": "Clarify the scope."}),
    ]
    scope = (sql.SQL('"t"."state_code" = %s'), ("AL",))
    total, checked, skipped = evaluate_rules(cursor, sql.Identifier("public", "profiles"), inputs, KINDS,
                                             scope=scope)
    query, parameters = cursor.execute.call_args.args
    assert query.as_string().startswith("SELECT ")
    assert parameters == (True, True, "AL")
    assert 'WHERE "t"."state_code" = %s' in query.as_string()
    assert total == 45 and checked[0]["violations"] == checked[0]["applicable"] == 12
    assert skipped[0]["id"] == 2
