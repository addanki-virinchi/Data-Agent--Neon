import json
from types import SimpleNamespace
from unittest.mock import Mock

from agent import CALL_LIMIT, investigate, provider_decider
from local_db import local_database_settings


def test_model_loop_uses_results_and_stops_on_local_fixture(monkeypatch):
    url, table = local_database_settings()
    client = Mock()
    requests = []

    def reply(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        requests.append(payload)
        if not payload["previous_results"]:
            choice = {"tool": "invalid_email:email", "reason": "Email is populated on most profiles."}
        elif len(payload["previous_results"]) == 1:
            assert payload["previous_results"][0]["affected_rows"] == 1
            choice = {"tool": "casing:email", "reason": "Check whether inconsistent casing is also present."}
        else:
            choice = {"tool": "stop", "reason": "The two contact checks cover this investigation."}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(choice)))])

    client.chat.completions.create.side_effect = reply
    monkeypatch.setattr("agent.OpenAI", lambda **_: client)
    decide = provider_decider({"LLM_BASE_URL": "https://example.test/v1",
                               "LLM_API_KEY": "fake-key", "LLM_MODEL": "fake-model"})
    report = investigate(url, table, decide)
    assert report["row_count"] == 1000
    assert report["tool_calls"] == 2
    assert [entry["tool"] for entry in report["log"]] == ["invalid_email:email", "casing:email"]
    assert "contact checks" in report["stop_reason"]
    assert all(entry["reason"] for entry in report["log"])
    serialized = json.dumps(requests)
    for value in (url, "example.test", "invalid-email", "fake-0003", "Given0001", "fake-key"):
        assert value not in serialized


def test_graph_enforces_exact_call_cap_even_when_more_tools_exist():
    url, table = local_database_settings()
    decisions = []

    def decide(_evidence, options, _observations):
        tool = next(iter(options))
        decisions.append(tool)
        return {"tool": tool, "reason": "Check this profile field."}

    report = investigate(url, table, decide)
    assert len(decisions) == report["tool_calls"] == CALL_LIMIT
    assert report["log"][-1]["call"] == 10
    assert "limit" in report["stop_reason"]


def test_invalid_tool_is_rejected_without_a_database_check():
    url, table = local_database_settings()
    report = investigate(url, table, lambda *_: {"tool": "drop_table", "reason": "Unlisted tool."})
    assert report["tool_calls"] == 0
    assert "unavailable" in report["stop_reason"]
