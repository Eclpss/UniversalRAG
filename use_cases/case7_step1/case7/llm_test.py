"""Run this on the new PC to check the language-model connection:   python llm_test.py
1) lists the models the server offers   2) sends one tiny request the same way the service does."""
from case7_common import env
import case7_llm

backend = env("LLM_BACKEND", "ollama")
print("backend:", backend, "| model (TEXT_MODEL):", env("TEXT_MODEL", "(not set)"))
if str(backend).lower() != "ollama":
    print("server:", env("LLM_URL", "(LLM_URL not set)"))
    try:
        models = case7_llm.list_models(env)
        print("models on the server:")
        for m in models:
            print("  -", m)
        if env("TEXT_MODEL", "") not in models:
            print("!! TEXT_MODEL is not in that list. Copy one of the ids above into .env exactly.")
    except case7_llm.LLMError as e:
        print("!!", e)
        raise SystemExit(1)

schema = {"type": "object", "properties": {"answer": {"type": "string"}, "number": {"type": "integer"}},
          "required": ["answer", "number"]}
try:
    out = case7_llm.call('Reply with JSON only. Put the word "ok" in answer and the number 7 in number.', schema, env)
    print("model answered:", out)
    print("OK" if isinstance(out, dict) and "answer" in out else "!! the answer is not what the schema asks for")
except case7_llm.LLMError as e:
    print("!!", e)
    raise SystemExit(1)