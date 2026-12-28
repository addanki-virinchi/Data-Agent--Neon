from unittest.mock import Mock

import psycopg
import pytest
from streamlit.testing.v1 import AppTest

from local_db import PROJECT_DIR
from provider_agent import ask_providers


def test_streamlit_uses_one_input_and_shows_provider_answer(monkeypatch):
    ask = Mock(return_value={"answer": "1 matching provider.", "filters": [
        "State = Alabama", "Credential = Registered Nurse (RN)", "Has an email or phone",
    ], "rows": [{"provider_id": "fixture", "email": "a@example.test", "phone": None}]})
    details = Mock(return_value=[{"provider_id": "fixture", "resume_sections": "{}"}])
    monkeypatch.setattr("provider_agent.ask_providers", ask)
    monkeypatch.setattr("profile_search.load_provider_details", details)
    monkeypatch.setattr("dotenv.dotenv_values", lambda *_args, **_kwargs: {"DATABASE_URL": "mock"})
    app = AppTest.from_file(str(PROJECT_DIR / "app.py")).run()
    assert not app.exception
    assert len(app.text_input) == 1
    assert not app.radio and not app.selectbox and not app.text_area
    question = "show the Registered Nurse or RN in Alabama"
    app.text_input[0].set_value(question)
    app.button[0].click().run()
    assert not app.exception
    ask.assert_called_once_with("mock", question)
    assert app.subheader[0].value == "1 matching provider."
    assert any("Credential = Registered Nurse (RN)" in item.value for item in app.text)
    assert list(app.dataframe[0].value.columns) == ["provider_id", "email", "phone"]
    details.assert_not_called()
    next(button for button in app.button if button.label == "Show all columns").click().run()
    assert not app.exception
    assert details.call_args.args == ("mock", ["fixture"])
    assert "resume_sections" in app.dataframe[0].value.columns


def test_streamlit_explains_timeout_without_sqlstate(monkeypatch):
    monkeypatch.setattr("provider_agent.ask_providers", Mock(side_effect=psycopg.errors.QueryCanceled()))
    monkeypatch.setattr("dotenv.dotenv_values", lambda *_args, **_kwargs: {"DATABASE_URL": "mock"})
    app = AppTest.from_file(str(PROJECT_DIR / "app.py")).run()
    app.text_input[0].set_value("Show providers in Alabama")
    app.button[0].click().run()
    assert not app.exception and not app.error
    assert "took longer than expected" in app.info[0].value


def test_agent_retrieves_and_applies_rn_policy_before_lookup():
    lookup = Mock(return_value={"total": 1, "rows": [{"provider_id": "fixture"}]})
    model = Mock(side_effect=AssertionError("Simple lookup reached OpenAI"))
    result = ask_providers("mock", "show the Registered Nurse or RN in Alabama",
                           lookup=lookup, model_request=model)
    url, table, filters = lookup.call_args.args
    assert (url, table) == ("mock", 'public."New_provider"')
    assert filters.state == "Alabama" and "RN" in filters.credentials
    assert "Has an email or phone" in result["filters"]
    assert any("same credential" in source for source in result["sources"])
    model.assert_not_called()


def test_open_ended_question_gets_policy_context_and_a_validated_breakdown():
    lookup = Mock(return_value={"total": None, "group_by": "city",
                                "rows": [{"city": "Birmingham", "providers": 3}]})
    request = Mock(return_value={"action": "group_city", "state": "Alabama", "city": None,
                                 "roles": ["rn"], "resume": True})
    url = "postgresql://test:secret@host.example/db"
    result = ask_providers(url, "Which Alabama cities have the most RNs with resumes?",
                           lookup=lookup, model_request=request)
    _, payload = request.call_args.args
    assert set(payload) == {"question", "retrieved_policies", "supported_roles"}
    assert "New_provider" not in str(payload) and url not in str(payload)
    _, _, search = lookup.call_args.args
    assert search.state == "Alabama" and search.group_by == "city" and search.has_resume
    assert "RN" in search.credentials
    assert result["interpreted_by"] == "OpenAI with retrieved policies"


def test_model_cannot_send_sql_into_neon_lookup():
    lookup = Mock()
    request = Mock(return_value={"sql": "SELECT now()"})
    with pytest.raises(ValueError, match="complete search plan"):
        ask_providers("mock", "Which Alabama cities are most represented?", lookup=lookup, model_request=request)
    lookup.assert_not_called()


def test_open_ended_question_with_contact_values_stays_local():
    model = Mock()
    lookup = Mock()
    with pytest.raises(ValueError, match="keep connection URLs"):
        ask_providers("mock", "Which location has abc@example.test?", lookup=lookup, model_request=model)
    model.assert_not_called()
    lookup.assert_not_called()
