from types import SimpleNamespace
from unittest.mock import Mock


from agent import provider_json


def test_provider_passes_medium_reasoning():
    from unittest.mock import patch

    client = Mock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"tool":"stop"}'))]
    )
    settings = {
        "LLM_BASE_URL": "https://api.openai.com/v1",
        "LLM_MODEL": "gpt-6.2-sol",
        "LLM_API_KEY": "test-only",
        "LLM_REASONING_EFFORT": "medium",
    }
    with patch("agent.OpenAI", return_value=client):
        provider_json(settings)("Test policy", {})
    request = client.chat.completions.create.call_args.kwargs
    assert request["model"] == "gpt-6.2-sol"
    assert request["reasoning_effort"] == "medium"
