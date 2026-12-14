"""Thin wrapper over an OpenAI-compatible API, used for all LLM/VLM calls.

Provider: Google Gemini directly when GEMINI_API_KEY is set, otherwise OpenRouter
(ACCESSFLOW_OPENROUTER_API_KEY).
"""

import base64
import mimetypes
import os
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
GEMINI_BASE_URL = os.environ.get(
    "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"
)
DEFAULT_MODEL = "google/gemini-3.1-flash-lite"

MODEL_EDGES = os.environ.get("LLM_MODEL_EDGES") or DEFAULT_MODEL
MODEL_SUMMARY = os.environ.get("LLM_MODEL_SUMMARY") or DEFAULT_MODEL

_client: Optional[OpenAI] = None


def _env_key(name: str) -> str:
    """Read a key, dropping whitespace/quotes that sneak in via secret managers."""
    return os.environ.get(name, "").strip().strip("\"'").strip()


def using_gemini() -> bool:
    return bool(_env_key("GEMINI_API_KEY"))


def is_configured() -> bool:
    """True when a key for either provider is set."""
    return using_gemini() or bool(_env_key("ACCESSFLOW_OPENROUTER_API_KEY"))


def _model_name(model: str) -> str:
    # OpenRouter slugs are "google/<model>"; Google's own API wants just "<model>".
    if using_gemini() and model.startswith("google/"):
        return model[len("google/"):]
    return model


def get_client() -> OpenAI:
    global _client
    if _client is None:
        if using_gemini():
            _client = OpenAI(base_url=GEMINI_BASE_URL, api_key=_env_key("GEMINI_API_KEY"))
        else:
            api_key = _env_key("ACCESSFLOW_OPENROUTER_API_KEY")
            if not api_key:
                raise RuntimeError(
                    "Set GEMINI_API_KEY or ACCESSFLOW_OPENROUTER_API_KEY to use the AI model."
                )
            _client = OpenAI(base_url=OPENROUTER_BASE_URL, api_key=api_key)
    return _client


def _image_data_url(image_path: str) -> str:
    path = Path(image_path)
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{data}"


def complete(
    prompt: str,
    *,
    model: str,
    image_path: Optional[str] = None,
    json_mode: bool = False,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    retries: int = 3,
    retry_delay: float = 5.0,
) -> str:
    """Send one user message (optionally with an image) and return the reply text."""
    content = []
    if image_path:
        content.append({"type": "image_url", "image_url": {"url": _image_data_url(image_path)}})
    content.append({"type": "text", "text": prompt})

    kwargs = {"model": _model_name(model), "messages": [{"role": "user", "content": content}]}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens

    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            resp = get_client().chat.completions.create(**kwargs)
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:  # network / rate limit / provider errors
            last_err = e
            cause = repr(e.__cause__) if e.__cause__ else ""
            print(f"LLM attempt {attempt}/{retries} via {'gemini' if using_gemini() else 'openrouter'} failed: {e} {cause}", flush=True)
            if attempt < retries:
                time.sleep(retry_delay * attempt)
    raise RuntimeError(f"LLM call failed after {retries} attempts: {str(last_err)[:300]} {repr(last_err.__cause__)[:200] if last_err and last_err.__cause__ else ''}".strip())


# --- Structured output (circuits) ---------------------------------------------------------------
#
# Circuit reading asks the model to fill in a Pydantic schema. The model is chosen per call:
# `google/...` models keep the routing above (Gemini directly when GEMINI_API_KEY is set), and any
# other model, such as the Claude Haiku default for circuits, goes through OpenRouter, because
# Gemini's endpoint only serves Gemini models.

# Circuits default to Claude Haiku 5.5: it is the model the circuit prompts were tested on the
# most, not a requirement. Set LLM_MODEL_CIRCUIT to use another model.
CIRCUIT_DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
MODEL_CIRCUIT = os.environ.get("LLM_MODEL_CIRCUIT") or CIRCUIT_DEFAULT_MODEL

_openrouter_client: Optional[OpenAI] = None


class LLMError(RuntimeError):
    """A model call failed. The message is safe to show to the person."""


def openrouter_configured() -> bool:
    return bool(_env_key("ACCESSFLOW_OPENROUTER_API_KEY"))


def can_route(model: str) -> bool:
    """True when some configured provider can serve `model`."""
    if model.startswith("google/") and using_gemini():
        return True
    return openrouter_configured()


def _client_for(model: str):
    """(client, model name to send, provider name) for one call."""
    global _openrouter_client
    if model.startswith("google/") and using_gemini():
        return get_client(), _model_name(model), "gemini"
    if not openrouter_configured():
        raise LLMError(f"The AI model {model} needs ACCESSFLOW_OPENROUTER_API_KEY, which is not set.")
    if _openrouter_client is None:
        _openrouter_client = OpenAI(base_url=OPENROUTER_BASE_URL, api_key=_env_key("ACCESSFLOW_OPENROUTER_API_KEY"))
    return _openrouter_client, model, "openrouter"


def structured_completion(schema, *, system: str, content, model: str, effort: Optional[str] = None,
                          max_tokens: int = 16000):
    """Ask `model` to answer with an instance of the Pydantic `schema` and return it.

    `content` is the user message: a string, or a list of OpenAI content parts (text and
    image_url). `effort` ("low", "medium", "high") is sent as reasoning effort to OpenRouter and
    ignored elsewhere. Raises LLMError with a message that can be shown to the person.
    """
    import openai
    from pydantic import ValidationError

    client, name, provider = _client_for(model)
    kwargs = {
        "model": name,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        "response_format": schema,
    }
    if effort and provider == "openrouter":
        kwargs["extra_body"] = {"reasoning": {"effort": effort}}
    try:
        completion = client.beta.chat.completions.parse(**kwargs)
    except openai.AuthenticationError as e:
        raise LLMError("The AI provider rejected the API key.") from e
    except openai.RateLimitError as e:
        raise LLMError("The AI provider's rate limit was reached. Wait a moment and try again.") from e
    except openai.APIStatusError as e:
        raise LLMError(f"The AI provider returned an error ({e.status_code}).") from e
    except openai.APIConnectionError as e:
        raise LLMError("Could not reach the AI provider.") from e
    except (openai.LengthFinishReasonError, openai.ContentFilterFinishReasonError, ValidationError) as e:
        raise LLMError("The model's answer was cut off or not in the expected format.") from e

    if not completion.choices:
        raise LLMError("The AI provider returned no answer.")
    message = completion.choices[0].message
    if getattr(message, "refusal", None):
        raise LLMError("The model declined to process this request.")
    if message.parsed is None:
        raise LLMError("The model did not answer in the expected format.")
    return message.parsed
