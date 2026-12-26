"""Free-tier LLM access with automatic fallback (Groq -> Gemini -> any OpenAI-compatible API).

All providers speak the OpenAI chat-completions format, so one function covers
them all. If a provider is rate-limited or down, the next one takes over.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class LLMError(RuntimeError):
    """Raised when every configured provider failed."""


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    key_env: str
    model_env: str
    default_model: str
    reasoning_effort: str | None = None

    @property
    def key(self) -> str | None:
        return os.environ.get(self.key_env) or None

    @property
    def models(self) -> list[str]:
        """Comma-separated list in the env var (or default); tried in order."""
        raw = os.environ.get(self.model_env) or self.default_model
        return [m.strip() for m in raw.split(",") if m.strip()]


PROVIDERS: dict[str, Provider] = {
    "groq": Provider(
        "groq", "https://api.groq.com/openai/v1/chat/completions",
        "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b,openai/gpt-oss-20b", reasoning_effort="low",
    ),
    "gemini": Provider(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "GEMINI_API_KEY", "GEMINI_MODEL", "gemini-flash-latest,gemini-flash-lite-latest",
        reasoning_effort="low",
    ),
    # Plug in anything OpenAI-compatible: your own LLM router, OpenRouter, Ollama, ...
    "custom": Provider(
        "custom", os.environ.get("CUSTOM_LLM_URL", ""),
        "CUSTOM_LLM_KEY", "CUSTOM_LLM_MODEL", "",
    ),
}


def configured_providers() -> list[Provider]:
    order = os.environ.get("LLM_PROVIDERS", "groq,gemini,custom").split(",")
    out = []
    for name in (n.strip() for n in order):
        p = PROVIDERS.get(name)
        if not p:
            continue
        if name == "custom":
            url = os.environ.get("CUSTOM_LLM_URL", "")
            if not (url and os.environ.get("CUSTOM_LLM_MODEL")):
                continue
            p = Provider("custom", url, p.key_env, p.model_env, "")
        elif not p.key:
            continue
        out.append(p)
    return out


def _log(msg: str) -> None:
    print(f"   [llm] {msg}", file=sys.stderr, flush=True)


def _post(p: Provider, payload: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "User-Agent": "pariksha-ai-reviewer"}
    if p.key:
        headers["Authorization"] = f"Bearer {p.key}"
    req = urllib.request.Request(
        p.url, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _retry_after(err: urllib.error.HTTPError, body: str) -> float:
    header = err.headers.get("retry-after") if err.headers else None
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    m = re.search(r"try again in ([\d.]+)\s*(ms|s)", body)
    if m:
        val = float(m.group(1))
        return val / 1000 if m.group(2) == "ms" else val
    return 10.0


_SICK: dict[str, float] = {}  # "provider/model" -> time it last failed with 5xx/timeout
SICK_SECONDS = 300


def _candidates() -> list[tuple[Provider, str]]:
    """Every (provider, model) pair to try, healthy ones first."""
    pairs = [(p, m) for p in configured_providers() for m in p.models]
    now = time.monotonic()
    healthy = [x for x in pairs if now - _SICK.get(f"{x[0].name}/{x[1]}", -1e9) > SICK_SECONDS]
    return healthy + [x for x in pairs if x not in healthy]


def chat(system: str, user: str, *, max_tokens: int = 3000, temperature: float = 0.1) -> str:
    """Send one chat request, falling back across providers AND models. Returns the reply text."""
    candidates = _candidates()
    if not candidates:
        raise LLMError(
            "No LLM configured. Set GROQ_API_KEY and/or GEMINI_API_KEY "
            "(both have free tiers), or CUSTOM_LLM_URL + CUSTOM_LLM_MODEL."
        )
    errors: list[str] = []
    for round_no in range(2):  # second round gives busy models a moment to recover
        if round_no:
            time.sleep(10)
        for p, model in candidates:
            payload: dict[str, Any] = {
                "model": model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if p.reasoning_effort:
                payload["reasoning_effort"] = p.reasoning_effort
            name = f"{p.name}/{model}"

            for _attempt in range(3):
                started = time.monotonic()
                try:
                    data = _post(p, payload)
                    _log(f"{name} answered in {time.monotonic() - started:.1f}s")
                    content = (data.get("choices") or [{}])[0].get("message", {}).get("content")
                    if content and content.strip():
                        _SICK.pop(name, None)
                        return content
                    errors.append(f"{name}: empty reply")
                    break
                except urllib.error.HTTPError as e:
                    body = e.read().decode("utf-8", "replace")[:400]
                    _log(f"{name} HTTP {e.code}: {' '.join(body.split())[:160]}")
                    if e.code == 400 and "reasoning" in body.lower() and "reasoning_effort" in payload:
                        payload.pop("reasoning_effort")  # model doesn't support it; retry plainly
                        continue
                    if e.code == 429:
                        wait = _retry_after(e, body)
                        if wait <= 20:
                            time.sleep(wait + 0.5)
                            continue
                    if e.code >= 500:
                        _SICK[name] = time.monotonic()  # busy: move on to the next model now
                    errors.append(f"{name} HTTP {e.code}")
                    break
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                    _log(f"{name} error after {time.monotonic() - started:.1f}s: {e}")
                    _SICK[name] = time.monotonic()
                    errors.append(f"{name}: {e}")
                    break
    raise LLMError("All LLM providers failed:\n" + "\n".join(errors[-8:]))


def extract_json(text: str) -> Any:
    """Parse JSON from an LLM reply, tolerating ```json fences and chatter around it."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        raise ValueError("no JSON found in model reply")
    start = min(starts)
    end = max(text.rfind("}"), text.rfind("]"))
    return json.loads(text[start : end + 1])


def chat_json(system: str, user: str, **kw: Any) -> Any:
    """chat() that must return JSON; asks once more if the first reply isn't valid."""
    reply = chat(system, user, **kw)
    try:
        return extract_json(reply)
    except (ValueError, json.JSONDecodeError):
        reply = chat(system, user + "\n\nReply with ONLY valid JSON. No prose, no markdown.", **kw)
        return extract_json(reply)
