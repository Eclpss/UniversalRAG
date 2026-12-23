"""Talks to the language model. The backend is chosen in .env, nothing else in the project cares:

  LLM_BACKEND=lmstudio   LM Studio's OpenAI-compatible server (the shared "LM Server")
      LLM_URL=http://<ip-of-the-server-pc>:1234
      TEXT_MODEL=<model id exactly as LM Studio lists it>     (run llm_test.py to see the list)
      LLM_API_KEY=...        only if the server asks for one
      LLM_MAX_TOKENS=4096    optional
  LLM_BACKEND=ollama     (the old setup, also the default when LLM_BACKEND is missing)
      OLLAMA_URL=http://localhost:11434   TEXT_MODEL=...   OLLAMA_KEEP_ALIVE=30m

Both return the model's JSON answer as a Python dict, forced to follow the JSON schema we pass in.
"""
import json
import re

import requests


class LLMError(RuntimeError):
    pass


LAST = {}  # facts about the most recent call (tokens used), for model_bench.py


def _base(url):
    """http://ip:1234, http://ip:1234/ and http://ip:1234/v1 all mean the same server."""
    u = str(url or "").strip().rstrip("/")
    return u[:-3] if u.endswith("/v1") else u


def parse_json_reply(text):
    """The model's text -> dict. Tolerates ```json fences, <think> blocks and chatter around the JSON."""
    s = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, flags=re.S | re.I)
    if fence:
        s = fence.group(1).strip()
    try:
        return json.loads(s)
    except ValueError:
        a, b = s.find("{"), s.rfind("}")
        if a != -1 and b > a:
            try:
                return json.loads(s[a:b + 1])
            except ValueError:
                pass
    raise LLMError("the model did not return valid JSON: " + s[:200])


def _headers(env):
    h = {"Content-Type": "application/json"}
    key = str(env("LLM_API_KEY", "") or "").strip()
    if key:
        h["Authorization"] = "Bearer " + key
    return h


def _model(env):
    model = str(env("TEXT_MODEL", "") or "").strip()
    if not model:
        raise LLMError("TEXT_MODEL is not set in .env")
    return model


def _call_lmstudio(prompt, schema, env, post, timeout):
    base = _base(env("LLM_URL", ""))
    if not base:
        raise LLMError("LLM_URL is not set in .env (for example http://192.168.1.20:1234)")
    payload = {
        "model": _model(env),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": int(env("LLM_MAX_TOKENS", "4096") or 4096),
        "stream": False,
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "extraction", "strict": True, "schema": schema}},
    }
    try:
        r = post(f"{base}/v1/chat/completions", json=payload, headers=_headers(env), timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise LLMError(f"cannot reach LM Studio at {base}: is the server PC on, the server started, "
                       f"and the port open on the LAN? ({type(e).__name__})") from e
    if r.status_code >= 400:
        raise LLMError(f"LM Studio answered {r.status_code}: {r.text[:300]}")
    try:
        choice = r.json()["choices"][0]
        text = (choice.get("message") or {}).get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise LLMError("LM Studio's answer has an unexpected shape: " + r.text[:200]) from e
    LAST.clear()
    LAST["completion_tokens"] = (r.json().get("usage") or {}).get("completion_tokens")
    LAST["answer_chars"] = len(text)
    if choice.get("finish_reason") == "length":
        raise LLMError("the model's answer was cut off; raise LLM_MAX_TOKENS in .env")
    if not text.strip():
        raise LLMError("the model returned an empty answer (a reasoning model may have used all its "
                       "tokens thinking; try a non-reasoning model or raise LLM_MAX_TOKENS)")
    return parse_json_reply(text)


def _call_ollama(prompt, schema, env, post, timeout):
    payload = {
        "model": _model(env),
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "format": schema,
        "keep_alive": env("OLLAMA_KEEP_ALIVE", "30m"),  # keep the model loaded between messages
        "options": {"temperature": 0},
    }
    url = f"{env('OLLAMA_URL', 'http://localhost:11434')}/api/chat"
    try:
        r = post(url, json=payload, timeout=timeout)
        if r.status_code == 400 and "think" in r.text.lower():
            payload.pop("think")  # model has no thinking mode
            r = post(url, json=payload, timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise LLMError(f"cannot reach Ollama at {url} ({type(e).__name__})") from e
    if r.status_code >= 400:
        raise LLMError(f"Ollama answered {r.status_code}: {r.text[:300]}")
    return parse_json_reply(r.json()["message"]["content"])


def call(prompt, schema, env, post=requests.post):
    backend = str(env("LLM_BACKEND", "ollama") or "ollama").strip().lower()
    timeout = int(env("LLM_TIMEOUT", "300") or 300)
    if backend in ("lmstudio", "openai", "openai-compat"):
        return _call_lmstudio(prompt, schema, env, post, timeout)
    if backend == "ollama":
        return _call_ollama(prompt, schema, env, post, timeout)
    raise LLMError(f"unknown LLM_BACKEND '{backend}' (use lmstudio or ollama)")


def list_models(env, get=requests.get):
    """Model ids the LM Studio server offers (for checking TEXT_MODEL)."""
    base = _base(env("LLM_URL", ""))
    if not base:
        raise LLMError("LLM_URL is not set in .env")
    try:
        r = get(f"{base}/v1/models", headers=_headers(env), timeout=15)
    except requests.exceptions.RequestException as e:
        raise LLMError(f"cannot reach LM Studio at {base} ({type(e).__name__})") from e
    if r.status_code >= 400:
        raise LLMError(f"LM Studio answered {r.status_code}: {r.text[:200]}")
    return [m.get("id") for m in r.json().get("data", [])]