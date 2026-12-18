"""Inference-only chat adapters. The examiner and the live route share this client."""
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
import json
import re

from .jobs import _unique, compact

KINDS = ("ollama", "bitnet.cpp", "llama.cpp", "openai-local")
TIMEOUT = 3.5
MAX_RESPONSE = 65536


class EndpointUnavailable(RuntimeError):
    """No trustworthy inference occurred. The examiner must discard this comparison."""


def _answer(reply, model, ollama):
    if not isinstance(reply, dict) or reply.get("model") != model or reply.get("error") is not None:
        raise EndpointUnavailable("Unverified model response")
    if ollama:
        if reply.get("done") is not True:
            raise EndpointUnavailable("Incomplete response")
        reason = reply.get("done_reason")
        message = reply.get("message")
    else:
        choices = reply.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise EndpointUnavailable("Missing or ambiguous completion")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise EndpointUnavailable("Invalid completion")
        reason = choice.get("finish_reason")
        message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise EndpointUnavailable("Invalid assistant message")
    # A refusal, tool call or token limit is a genuine failure on this task.
    if reason in ("length", "content_filter", "tool_calls", "function_call"):
        return None
    if reason != "stop":
        raise EndpointUnavailable("Unrecognized completion status")
    if any(message.get(key) for key in ("tool_calls", "function_call", "refusal", "images", "audio")):
        return None
    text = message.get("content")
    if not isinstance(text, str):
        raise EndpointUnavailable("Missing assistant text")
    if len(text) <= 2000 and text.strip():
        return text.strip()
    return None


def load(kind: str, port: int, model: str, *, strict: bool = False) -> Callable[[str], str | None]:
    """On endpoint failure live requests abstain, while strict exams raise EndpointUnavailable."""
    if kind not in KINDS or type(port) is not int or not 1 <= port <= 65535 or port == 8765:
        raise ValueError("Invalid local endpoint")
    if (not isinstance(model, str) or not 1 <= len(model) <= 256 or not model.isprintable()
            or model.strip() != model or "://" in model or re.search(r"[:-]cloud(?:$|:)", model, re.I)):
        raise ValueError("Invalid local model name")
    ollama = kind == "ollama"
    path = "/api/chat" if ollama else "/v1/chat/completions"

    def predict(prompt: str) -> str | None:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
            return None
        payload = {"model": model, "stream": False, "messages": [{"role": "user", "content": prompt}]}
        if ollama:
            payload.update(format="json", options={"temperature": 0, "num_predict": 128})
        else:
            payload.update(temperature=0, max_tokens=128)
        # No proxy discovery, URL interpolation, redirect handler, or inherited bearer.
        client = HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
        try:
            client.request("POST", path, compact(payload).encode(),
                           {"Content-Type": "application/json", "Accept": "application/json"})
            with client.getresponse() as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise EndpointUnavailable("Local endpoint did not return JSON success")
                size = response.length
                if size is not None and size > MAX_RESPONSE:
                    raise EndpointUnavailable("Excessive response size")
                body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE or (size is not None and size != len(body)):
                    raise EndpointUnavailable("Excessive or incomplete response")
                return _answer(json.loads(body.decode("utf8"), object_pairs_hook=_unique), model, ollama)
        except (EndpointUnavailable, OSError, HTTPException, ValueError, RecursionError):
            if strict:
                raise EndpointUnavailable("Local inference unavailable") from None
            return None
        finally:
            client.close()

    return predict
