# n8n workflows

Services are reached from the n8n container at `http://host.docker.internal:5001` (the Python service) and `http://host.docker.internal:1234/v1` (LM Studio).

## 1. Credentials

**Google Calendar OAuth2**: in Google Cloud Console create a project, enable the *Google Calendar API*, create an OAuth client of type *Web application* and add this redirect URI:
`http://localhost:5678/rest/oauth2-credential/callback`
Add your Google account as a test user. In n8n: *Credentials → New → Google Calendar OAuth2 API*, paste client id and secret, sign in.

Keep the Google Cloud app in *Testing* only while you set it up. In Testing mode Google expires the login after **7 days** and every calendar tool fails with `invalid_grant`. Either sign in again in the credential when that happens, or publish the app (*Google Auth Platform → Audience → Publish app*). It stays "unverified", which is fine for your own account.

**LM Studio**: *Credentials → New → OpenAI API*. Base URL `http://host.docker.internal:1234/v1`, API key anything (for example `lm-studio`). If n8n cannot reach it, switch on "Serve on Local Network" in LM Studio.

## 2. Workflows

Each agent is one workflow: a **Chat Trigger** (to talk to it by hand) and a **Webhook** `inbox-<person_id>` (where the Python service delivers the other side's messages). Both go into an **Edit Fields** node and then the **AI Agent**:

- `chatInput` = `{{ $json.body.text }}` and `sessionId` = `{{ $json.body.negotiation_id }}` (for the webhook path). The negotiation id is the memory session, so every negotiation has its own memory.
- Chat Model: OpenAI Chat Model with the LM Studio credential, model name = `TEXT_MODEL` from `.env`.
- Memory: Simple Memory (session id from the previous node).
- System Message: from `data/user_agent_prompt.txt` or `data/provider_agent_prompt.txt`, with `{USER_NAME}` / `{PROVIDER_NAME}` replaced.

| Workflow | Role | Webhook path | Tools |
|---|---|---|---|
| user agent | the person | `inbox-usr_001` | `start_requests`, `answer_offer`, `finalize_booking` |
| salon agent | provider | `inbox-prov_001` | `offer`, `confirm`, `start_offer` |
| doctor agent | provider | `inbox-doc_001` | `offer`, `confirm`, `start_offer` |

Each tool is its own small workflow (**Execute Workflow Trigger** then an **HTTP Request** to the service, POST). A tool workflow **must be published**.

| Tool workflow | Calls | Notes |
|---|---|---|
| start_requests | `POST /api/neg/begin` | body `{ text }` |
| answer_offer | `POST /api/neg/respond` | first reads the user's own calendar (Google Calendar node), so the decision is made from real events |
| finalize_booking | `POST /api/neg/finalize` | then creates the event in the user's calendar |
| offer | `POST /api/neg/offer` | provider proposes a slot |
| confirm | `POST /api/neg/confirm` | then creates the event in the provider's calendar |
| start_offer | `POST /api/neg/begin` | body `{ text, provider_id }` with `provider_id` = the tool's fixed `agent_id`. Lets a provider start the negotiation. |

Values you set per agent: its calendar (Google Calendar nodes), its fixed `agent_id` in the tool nodes, its webhook path. Everything else comes from the service.

## 3. Importing the files in this folder

*Workflows → ⋯ → Import from file*, one by one, **tool workflows first**. For each imported workflow:

1. Select your credentials on the Google Calendar and Chat Model nodes.
2. Replace the placeholder calendar ids (`your-calendar-1@example.com`, ...) with the calendar ids from your `data/people.csv`.
3. Set the model name on every Chat Model node.
4. If the Chat Trigger shows "Conflicting Chat Path", delete it and add a new one.
5. Publish (tools first, agents last).

## 4. Exporting your own workflows to share

1. In n8n: *⋯ → Download* for each workflow into this folder.
2. Run `python n8n/sanitize.py`. It removes pinned test data and credential ids, replaces calendar ids and e-mail addresses with placeholders, replaces private IP addresses, and lists any other URLs it found.
3. Open one cleaned file and search for your name, phone number and the word `password`. Then commit.
