"""Builds the ready-to-paste System Message of every agent from data/people.csv.   python make_prompts.py
A user gets data/user_agent_prompt.txt, a provider gets data/provider_agent_prompt.txt, with the person's name filled in.
Output: prompts_out/<person_id>.txt  (git-ignored: it holds real names). Paste each file into that agent's n8n System Message."""
import csv
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
OUT = HERE / "prompts_out"
TEMPLATES = {"user": ("user_agent_prompt.txt", "{USER_NAME}"), "provider": ("provider_agent_prompt.txt", "{PROVIDER_NAME}")}

people = DATA / "people.csv"
if not people.exists():
    raise SystemExit("data/people.csv not found (copy data/people.example.csv and fill it in)")
OUT.mkdir(exist_ok=True)
made = 0
for row in csv.DictReader(open(people, encoding="utf-8-sig")):
    role, pid, name = (row.get("role") or "").strip().lower(), (row.get("person_id") or "").strip(), (row.get("name") or "").strip()
    if role not in TEMPLATES or not pid or not name:
        continue  # other roles (admin, candidate, ...) have no n8n agent
    file, placeholder = TEMPLATES[role]
    text = (DATA / file).read_text(encoding="utf-8").replace(placeholder, name)
    (OUT / f"{pid}.txt").write_text(text, encoding="utf-8", newline="\n")
    print(f"{pid:10s} {role:9s} {name:25s} -> prompts_out/{pid}.txt")
    made += 1
print(f"{made} prompt(s) written. Paste each into the System Message of the agent with that person_id.")