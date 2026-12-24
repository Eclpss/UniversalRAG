# Case 7: negotiating scheduling agents

A small open-source "personal scheduling agent" demo.

A **user agent** and one or more **provider agents** (a salon, a doctor, ...) are separate n8n workflows. Each has its own chat, its own memory and its own Google Calendar. They book appointments by sending each other short messages. A provider never sees the user's calendar, and the user's agent never sees the provider's.

```
you --chat--> user agent --> Python service --webhook--> provider agent
                 ^            (rules, Neo4j)                    |
                 +------- offer / accept / decline / confirm ---+
```

**The model proposes, code verifies.** Calendar checks, date fixing, overlaps, the round limit and auto-decline are plain Python. The language model only understands and talks.

Flow: the provider **offers** a time, the user's agent checks its own calendar and **accepts** or **declines** (busy means automatic decline, then it waits for the next offer), the provider **confirms**, the user's agent **finalizes**. After 6 declined offers the negotiation stops with no booking. Either side can start.

## What you need

| | |
|---|---|
| Docker Desktop (or Docker Engine + Compose) | runs Neo4j and n8n |
| Python 3.10+ | runs the service on your computer |
| [LM Studio](https://lmstudio.ai) | local model. Tested: Qwen3.5-9B on a 12 GB GPU |
| A Google account | one calendar per agent (user, salon, doctor) |

Any OpenAI-compatible server works instead of LM Studio, and Ollama too (see `.env.example`).

## Install

**1. Get the code and Python packages**

```bash
git clone https://github.com/Eclpss/UniversalRAG.git
cd UniversalRAG/use_cases/case7_step1/case7
python -m venv .venv
# Windows PowerShell:  .venv\Scripts\Activate.ps1      macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt
```

**2. Settings**

```bash
cp .env.example .env          # Windows: copy .env.example .env
```
Edit `.env`: set `NEO4J_PASSWORD` (8+ characters) and leave the rest for now.

**3. Start Neo4j and n8n**

```bash
docker compose up -d
```
Neo4j: http://localhost:7474, n8n: http://localhost:5678. Already running your own? Skip this and point `.env` at yours.

**4. Three Google calendars**

In Google Calendar create three new calendars, for example `Me`, `Salon Test` and `Dokter Test`. For each one open *Settings and sharing → Integrate calendar* and copy the **Calendar ID**.

**5. People**

```bash
cp data/people.example.csv data/people.csv
```
Open `data/people.csv` and paste each calendar id into its row. `data/people.csv` is git-ignored, so your ids stay on your computer.

If you want a default calendar id for anyone without one, put it in a git-ignored `data/config.local.csv`:
```csv
key,value
default_calendar_id,your-real-calendar-id@gmail.com
```
`config.local.csv` overrides `data/config.csv`.

**6. Load people and settings into Neo4j**

```bash
python load_data.py
```
Safe to run again. Run it after every change to `data/*.csv`.

**7. Language model**

In LM Studio: download a model, then *Developer → start server*. Turn **off** just-in-time model loading, otherwise a request with a wrong model name can load a different, huge model. Qwen3.5 thinks by default and then answers slowly. In the model's prompt template, put this as the first line: `{%- set enable_thinking = false %}`.

Set `TEXT_MODEL` in `.env` to the model id exactly as LM Studio shows it, then:
```bash
python llm_test.py       # lists the models and sends one tiny request
python model_bench.py    # 7 typical sentences, PASS/FAIL and timing (optional)
```

**8. Start the service**

```bash
python case7_service.py
```
Check http://localhost:5001/health. **Restart the service after every change to `.env` or the Python files.**

Want to see a negotiation first, with no n8n, no Google and no model? Run `python simulate.py`.

**9. n8n**

Open http://localhost:5678 and create the owner account. Then follow [n8n/README.md](n8n/README.md): credentials (Google Calendar, LM Studio), importing the workflows, the few values to set, publishing.

### Agent prompts
Every agent (the user and each provider) has its own System Message in n8n. `n8n/prompts_example/` has ready examples (user, salon, doctor).
For your own people: edit `data/people.csv`, run `python make_prompts.py`, and paste `prompts_out/<person_id>.txt` into the agent with that person_id.
More providers: add a row to `people.csv`, run the script again, and make one more n8n agent (duplicate a provider workflow).

## Try it

Open the **user agent**'s chat in n8n and write something like:

> I want a haircut next Wednesday after 2pm

Watch the conversation at **http://localhost:5001/transcript** (refreshes by itself). You should see: request, offer, accept or decline, confirm, and finally an event in both calendars. Busy at the offered time? The user's agent declines by itself and waits for the next offer.

## Cancel a booking and add notes

- Either side can cancel a confirmed booking ("batalkan potong rambut besok"). The agent calls `my_bookings`, picks the match and calls `cancel_booking`. The other agent is notified and removes the event from its own calendar. A provider never touches the customer's calendar and the reverse.
- The event is found by the negotiation id written in its description, inside a small time window (`cancel_search_margin_hours`).
- Notes: a customer can say "model undercut" in the request, and it appears in the provider's event. A provider's standing note (`note` column in `people.csv`) appears in the customer's event. Texts are in `data/config_additions_cancel.csv`.

## Add another provider

No Python change needed.

1. Add a row to `data/people.csv` (`role` = `provider`, its own `calendar_id`, `aliases` = words people use for it) and run `python load_data.py`.
2. In n8n, duplicate an existing provider agent workflow. Set its webhook path to `inbox-<person_id>`, its tools' `agent_id` to the new `person_id`, and its calendar. Delete the duplicated Chat Trigger and add a new one (see Troubleshooting). Paste `data/provider_agent_prompt.txt` as the System Message, with `{PROVIDER_NAME}` replaced.
3. Publish it.

## Where things are configured

| What | Where |
|---|---|
| Who exists, their calendars, aliases | `data/people.csv` |
| Texts, round limit, retry timing, inbox URL, working hours | `data/config.csv` (then `python load_data.py`) |
| A provider's standing note for customers (`note` column) | `data/people.csv` |
| Private overrides (default calendar) | `data/config.local.csv` |
| Model name, Neo4j password, ports | `.env` |
| What each agent says and when it calls a tool | n8n System Message, from `data/user_agent_prompt.txt` and `data/provider_agent_prompt.txt` |
| An agent's own identity (`usr_001`, `prov_001`) and webhook path `inbox-<person_id>` | n8n workflow |

The only values fixed in n8n are an agent's own identity and its model name.

## Troubleshooting

| Problem | Fix |
|---|---|
| Tool error "Workflow is not active" | Publish the tool workflow. Tool workflows must be published. |
| "Conflicting Webhook Path" | Every agent needs its own webhook path: `inbox-usr_001`, `inbox-prov_001`, ... |
| "Conflicting Chat Path" | A duplicated workflow keeps the old Chat Trigger id. Delete the Chat Trigger and add a new one. |
| HTTP node "Method not allowed" (405) | Set the node's method to POST. |
| "Referenced node doesn't exist" in a Reply or Edit Fields node | The expression still names the old node, for example `$('Confirm')`. Point it to the node that exists. |
| LM Studio loads a huge model and crashes | Turn off JIT loading. Check the model name in `.env` **and in every Chat Model node**. Restart the service after editing `.env`. |
| The agent answers with text, does not call a tool, invents a time | Rare with the 9B model. The watchdog re-sends the message after `notify_retry_after_seconds` (up to `notify_max_retries`). If it happens often, run `model_bench.py` or try another model. |
| Tool error `invalid_grant` / "authorization grant or refresh token is invalid, expired, revoked" | The Google login in n8n expired. A Google Cloud app in **Testing** mode expires logins after 7 days. In n8n open the Google Calendar credential and sign in again (for every Google credential you use). To stop it coming back, set the app to **In production** (Google Auth Platform → Audience → Publish app). |
| The provider agent says a negotiation is "closed", or asks you to confirm a time | The chat's memory still holds an old negotiation. Click **New chat** before each test. Provider agents only start new offers with `start_offer`. |
| An agent books the wrong week | Dates are checked in code: weekday, and "next week" (phrases in `next_week_phrases` in `data/config.csv`). Add the phrase your users write. |
| Neo4j login fails after you changed `NEO4J_PASSWORD` | The password is set only when the database is first created. Run `docker compose down -v` (this wipes Neo4j) and start again. |
| Cancelled in the chat but the event is still in Google Calendar | The agent's `cancel_booking` tool workflow must read the agent's OWN calendar and the Filter must use the `match` value from the Cancel node. Check the tool execution in n8n. |
| Changed `config.csv` or a prompt file, nothing happens | `python load_data.py`, then restart the service. n8n System Messages are edited in n8n. |

## Safety

- The service has **no login**. Keep it on your own machine and do not expose port 5001 to the internet.
- Never commit `.env`, `data/people.csv` or `data/config.local.csv`. Run `n8n/sanitize.py` on workflow exports before committing them.

## Status

Works end to end: user-first and provider-first negotiation logic, two providers at once, auto-decline, round limit, watchdog, transcript page.

Planned: changing a booking ("ubah jadwal", the old event removed only after the new time is confirmed), a duration per provider or service, other kinds of providers and shared meetings.

Known gap: two bookings for the same slot made within the same moment could both be accepted before either is written to the calendar.
