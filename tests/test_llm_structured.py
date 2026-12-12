"""structured_completion: which provider serves which model, and how failures read. No network.

    .venv/bin/python -m unittest tests.test_llm_structured -v
"""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from pydantic import BaseModel

from backend import llm


class Answer(BaseModel):
    text: str


def _fake_client(parsed=None, refusal=None, error=None):
    calls = []

    def parse(**kwargs):
        calls.append(kwargs)
        if error:
            raise error
        message = SimpleNamespace(parsed=parsed, refusal=refusal)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(beta=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse))))
    return client, calls


class RoutingTests(unittest.TestCase):
    def setUp(self):
        llm._client = None
        llm._openrouter_client = None

    def tearDown(self):
        llm._client = None
        llm._openrouter_client = None

    def test_circuit_default_is_haiku(self):
        self.assertEqual(llm.CIRCUIT_DEFAULT_MODEL, "anthropic/claude-haiku-5.5")

    def test_claude_goes_to_openrouter_even_when_gemini_key_is_set(self):
        env = {"GEMINI_API_KEY": "g", "ACCESSFLOW_OPENROUTER_API_KEY": "o"}
        with mock.patch.dict(os.environ, env):
            client, name, provider = llm._client_for("anthropic/claude-haiku-5.5")
        self.assertEqual((name, provider), ("anthropic/claude-haiku-5.5", "openrouter"))
        self.assertIn("openrouter", str(client.base_url))

    def test_google_models_keep_gemini_routing(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g"}):
            _, name, provider = llm._client_for("google/gemini-3.1-flash-lite")
        self.assertEqual((name, provider), ("gemini-3.1-flash-lite", "gemini"))

    def test_claude_without_openrouter_key_is_a_readable_error(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g", "ACCESSFLOW_OPENROUTER_API_KEY": ""}):
            self.assertFalse(llm.can_route("anthropic/claude-haiku-5.5"))
            with self.assertRaises(llm.LLMError):
                llm._client_for("anthropic/claude-haiku-5.5")


class StructuredCompletionTests(unittest.TestCase):
    def call(self, client, provider="openrouter", **kwargs):
        with mock.patch.object(llm, "_client_for", return_value=(client, "m", provider)):
            return llm.structured_completion(Answer, system="s", content="c", model="m", **kwargs)

    def test_returns_parsed_answer_and_sends_effort_to_openrouter(self):
        client, calls = _fake_client(parsed=Answer(text="hi"))
        self.assertEqual(self.call(client, effort="low").text, "hi")
        self.assertEqual(calls[0]["extra_body"], {"reasoning": {"effort": "low"}})
        self.assertIs(calls[0]["response_format"], Answer)

    def test_effort_is_not_sent_to_gemini(self):
        client, calls = _fake_client(parsed=Answer(text="hi"))
        self.call(client, provider="gemini", effort="low")
        self.assertNotIn("extra_body", calls[0])

    def test_refusal_and_missing_answer_raise(self):
        client, _ = _fake_client(refusal="no")
        with self.assertRaises(llm.LLMError):
            self.call(client)
        client, _ = _fake_client(parsed=None)
        with self.assertRaises(llm.LLMError):
            self.call(client)

    def test_provider_errors_become_llm_errors(self):
        import openai

        client, _ = _fake_client(error=openai.APIConnectionError(request=mock.Mock()))
        with self.assertRaisesRegex(llm.LLMError, "Could not reach"):
            self.call(client)


if __name__ == "__main__":
    unittest.main()
