# Simple AI Chat — Architecture & RAD-SDB Integration Guide

Complete guide explaining how this website works with your **RAD-SDB** software, how all components connect, and how to build another chat client or software that integrates with the same RAD-SDB external API.

---

## 1. High-Level Architecture

This project (`d:\College\chat`) is an **external chat client + local backend proxy**. It never connects directly to the RAD-SDB target databases (`agent`, etc.) or to AI providers (Ollama, OpenAI, Gemini, FreeLLMAPI). Instead, it forwards chat requests server-side to RAD-SDB's OpenAI-compatible HTTP endpoint using a **RAD Project API Key**.

```mermaid
flowchart LR
    Browser["Browser UI (port 8001)<br/>index.html, app.js<br/>settings.html, settings.js"]
    ChatAPI["Simple AI Chat Backend<br/>FastAPI (backend/app/main.py)<br/>run.py (127.0.0.1:8001)"]
    DB[("XAMPP MariaDB<br/>simple_chat (port 3306)<br/>conversations, messages,<br/>chat_settings")]
    RAD["RAD-SDB Server<br/>(127.0.0.1:8000)<br/>POST /v1/chat/completions"]
    TargetDB[("Target Read-Only DB<br/>e.g. agent (MariaDB)")]
    LLM["AI Provider inside RAD-SDB<br/>(Ollama / OpenAI / Gemini / etc.)"]

    Browser <-->|"HTTP / JSON / SSE"| ChatAPI
    ChatAPI <-->|"PyMySQL"| DB
    ChatAPI <-->|"HTTPS or local HTTP<br/>Bearer RAD_PROJECT_API_KEY"| RAD
    RAD <-->|"AST-validated SQL"| TargetDB
    RAD <-->|"Metadata-only prompt"| LLM
```

### Port Map (Local Setup)

| Service | Default Address | Purpose |
|---|---|---|
| **RAD-SDB API Server** | `http://127.0.0.1:8000` | Exposes `POST /v1/chat/completions` |
| **RAD-SDB Admin / UI** | `http://127.0.0.1:8080` | Project, DB source, and API key management |
| **Simple AI Chat (this app)** | `http://127.0.0.1:8001` | Chat UI, Settings UI, and FastAPI proxy |
| **XAMPP MariaDB** | `127.0.0.1:3306` | Stores `simple_chat` (`conversations`, `messages`, `chat_settings`) |

> Ports `8000` and `8080` are reserved for RAD-SDB. This app uses `APP_PORT=8001` (configurable in `.env`).

---

## 2. Project File Structure

```text
d:\College\chat\
├── run.py                      # Local launcher (reads APP_HOST/APP_PORT from .env)
├── .env                        # Local DB, port, and optional fallback API URL/key (never commit)
├── .env.example                # Safe template for .env
├── requirements.txt            # Python dependencies (FastAPI, Uvicorn, PyMySQL, dotenv, requests)
├── database/
│   └── schema.sql              # XAMPP MariaDB schema (conversations, messages, chat_settings)
├── backend/
│   ├── app/
│   │   └── main.py             # FastAPI routes, settings persistence, validation, SSE proxy
│   └── tests/
│       └── test_chat_api.py    # Unit tests (settings, masking, sessions, streaming, validation)
├── frontend/
│   ├── index.html              # Chat interface shell
│   ├── app.js                  # Chat logic, SSE reader, thinking animation, structured renderer
│   ├── settings.html           # Dynamic integration settings UI
│   ├── settings.js             # Settings load/save/cancel/test-connection logic
│   └── styles.css              # Design system, tables, code cards, collapsible trace, animations
├── README.md                   # Quick-start guide
├── UI.md                       # UI design tokens, wireframes, components & states
└── ARCHITECTURE.md             # This file
```

---

## 3. Database Schema (`simple_chat` in XAMPP MariaDB)

Created by importing [`database/schema.sql`](database/schema.sql).

### `conversations`
| Column | Type | Notes |
|---|---|---|
| `id` | `CHAR(36)` PK | UUID generated in Python (`uuid4()`) |
| `title` | `VARCHAR(200)` | Auto-updated from first user message (first 60 chars) |
| `created_at` | `DATETIME(6)` | Creation timestamp |
| `updated_at` | `DATETIME(6)` | Indexed descending for sidebar ordering |

### `messages`
| Column | Type | Notes |
|---|---|---|
| `id` | `CHAR(36)` PK | UUID generated in Python |
| `conversation_id` | `CHAR(36)` FK | References `conversations(id)` with `ON DELETE CASCADE` |
| `role` | `VARCHAR(16)` | `CHECK (role IN ('user', 'assistant'))` |
| `content` | `MEDIUMTEXT` | Up to 20,000 chars (supports large Markdown tables) |
| `created_at` | `DATETIME(6)` | Indexed `(conversation_id, created_at, id)` |

### `chat_settings` (singleton row, `id = 1`)
| Column | Type | Purpose |
|---|---|---|
| `id` | `TINYINT UNSIGNED` PK | Enforced `id = 1` |
| `api_base_url` | `VARCHAR(500)` | RAD-SDB base URL (e.g., `http://127.0.0.1:8000` or `https://...`) |
| `chat_completions_endpoint` | `VARCHAR(255)` | Relative path (default `/v1/chat/completions`) |
| `model` | `VARCHAR(200)` | Sent as `model` (e.g., `rad-project`) |
| `api_key` | `TEXT NULL` | Server-side RAD Project API Key (never returned raw to UI) |
| `session_id_mode` | `VARCHAR(32)` | `auto` (use conversation ID) or `custom` |
| `session_id` | `VARCHAR(200)` | Optional custom ID or `{conversation_id}` template |
| `user_id` | `VARCHAR(200)` | Sent as `user` |
| `stream` | `TINYINT(1)` | `0` = JSON response, `1` = SSE streaming |
| `request_timeout_seconds` | `INT UNSIGNED` | `5`–`300` seconds |
| `extra_params_json` | `MEDIUMTEXT NULL` | Optional JSON object merged under core body fields |
| `updated_at` | `DATETIME(6)` | Last update timestamp |

> **Settings Precedence:** Values saved in `chat_settings` take precedence over `.env`. If `chat_settings` has no row (or `api_key` is `NULL`), the backend falls back to `RAD_PROJECT_API_URL` and `RAD_PROJECT_API_KEY` from `.env`.

---

## 4. End-to-End Request Flow

```mermaid
sequenceDiagram
    participant U as User (Browser)
    participant F as frontend/app.js
    participant B as backend/app/main.py
    participant DB as XAMPP MariaDB
    participant R as RAD-SDB (/v1/chat/completions)

    U->>F: Type message & press Send
    F->>F: Show user bubble + Thinking animation (live timer)
    F->>B: POST /api/conversations/{id}/chat { content }
    B->>DB: Load active settings (chat_settings id=1)
    B->>DB: Verify conversation exists & load message history
    B->>B: Resolve session_id (auto or custom / {conversation_id})
    B->>B: Merge extra_params + core fields (model, messages, session_id, stream, user)
    B->>R: POST {base_url}{endpoint}<br/>Authorization: Bearer {api_key}
    alt stream = true (SSE)
        R-->>B: data: {"choices":[{"delta":{"content":"..."}}]} ... data: [DONE]
        B-->>F: data: {"type":"delta","content":"..."}
        F->>F: Hide Thinking animation on first chunk & stream text
        B->>DB: Save user + assistant messages & update conversation title
        B-->>F: data: {"type":"done","user_message":...,"assistant_message":...}
        F->>F: Render structured cards, table, KPI, collapsible SQL/JSON/Trace
    else stream = false (JSON)
        R-->>B: 200 {"choices":[{"message":{"content":"..."}}]}
        B->>DB: Save user + assistant messages & update conversation title
        B-->>F: 200 {"user_message":...,"assistant_message":...}
        F->>F: Hide Thinking animation & render structured output
    end
```

---

## 5. Internal Backend API Reference (This App — Port `8001`)

| Method | Path | Request Body | Response / Notes |
|---|---|---|---|
| `GET` | `/api/health` | — | `status`, `database_connected`, `assistant_available`, `model`, `stream` |
| `GET` | `/api/settings` | — | Saved config merged with `.env` fallback. **API key is masked**, never returned raw |
| `PUT` | `/api/settings` | Settings JSON (`api_key` optional) | Validates & saves to `chat_settings`. Blank `api_key` keeps existing key; `clear_api_key: true` clears DB key |
| `POST` | `/api/settings/test-connection` | Optional candidate settings JSON | Sends real `POST` ping to RAD-SDB; returns `ok`, `status`, `http_status`, `latency_ms`, `message` (secrets redacted) |
| `GET` | `/api/conversations` | — | Lists up to 100 most recently updated conversations |
| `POST` | `/api/conversations` | `{ "title": "New conversation" }` | Creates a new conversation (`201`) |
| `GET` | `/api/conversations/{id}/messages` | — | Ordered messages for that conversation |
| `POST` | `/api/conversations/{id}/messages` | `{ "content": "..." }` | Saves a user message only (does not call RAD-SDB) |
| `POST` | `/api/conversations/{id}/chat` | `{ "content": "..." }` | Forwards history using **saved backend settings** (JSON or SSE stream) |

### Validation & Security Rules
- **API Base URL:** Must be `https://...` for remote hosts, or `http://localhost:<port>` / `http://127.0.0.1:<port>` locally. No embedded credentials, path, query string, or fragment.
- **Endpoint Path:** Must be a relative path starting with `/` (e.g., `/v1/chat/completions`), no `..`, query string, fragment, or whitespace.
- **API Keys:** Stored **only server-side** (MySQL `chat_settings.api_key` or `.env`). Never stored in `localStorage`/`sessionStorage`, never logged, never returned in API responses, and redacted from upstream error messages.
- **Additional Parameters (`extra_params`):** Must be a JSON object under 8 KB. Core fields (`model`, `messages`, `session_id`, `stream`, `user`) cannot be overridden.
- **Identifiers (`model`, `session_id`, `user_id`):** Stripped, max 200 chars, control characters rejected.

---

## 6. RAD-SDB External API Contract (How Any Software Connects)

### Authentication Distinction
Keep these three credential types separate:

1. **RAD Project API Key (`rad_pk_...`)** — **This is what external chat apps use.** Created inside RAD-SDB under your Project's API Keys section. Sent as `Authorization: Bearer <full-secret-key>`.
   - *Important:* The short ~19-character string shown in the API Keys table (e.g., `rad_pk_432985763fe2`) is only a **display prefix**. Copy the **full secret key** (typically ~60+ chars) shown once when creating the key.
2. **RAD-SDB Internal / Admin Credentials** — Used only to log into the RAD-SDB dashboard (port `8080`). Never send these from external chat apps.
3. **AI Provider API Keys (OpenAI, Gemini, Ollama, etc.)** — Configured inside RAD-SDB itself. External chat apps never need these.

### Outbound Request Format

```http
POST {api_base_url}{chat_completions_endpoint}
Authorization: Bearer <FULL_RAD_PROJECT_API_KEY>
Content-Type: application/json
```

```json
{
  "model": "rad-project",
  "messages": [
    { "role": "user", "content": "how many tables" },
    { "role": "assistant", "content": "..." },
    { "role": "user", "content": "show the tables list" }
  ],
  "session_id": "conv-001",
  "stream": false,
  "user": "external-user-123"
}
```

### Non-Streaming Response (`stream: false`)

```json
{
  "id": "chatcmpl_...",
  "object": "chat.completion",
  "model": "rad-project",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Total Tables: 467.\n\n**SQL**\n```sql\n...\n```\n..."
      },
      "finish_reason": "stop"
    }
  ]
}
```

### Streaming Response (`stream: true`, `Content-Type: text/event-stream`)

Each chunk arrives as an SSE frame:

```text
data: {"id":"chatcmpl_...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}

data: {"id":"chatcmpl_...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hello "},"finish_reason":null}]}

data: {"id":"chatcmpl_...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"world"},"finish_reason":null}]}

data: {"id":"chatcmpl_...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

### Structured Content Sections Returned by RAD-SDB

RAD-SDB formats assistant replies in Markdown with consistent sections that your UI can parse:

1. **Summary paragraph** — Plain natural-language answer (supports `**bold**`, `_italic_`, `` `code` ``).
2. **`**SQL**`** + ```` ```sql ... ``` ```` — Executed read-only SQL statement.
3. **`**Table**`** + Markdown pipe table (`| col1 | col2 |`, `| --- | --- |`, rows...) + optional `_Showing N row(s)._` caption.
4. **`**Structured Output**`** + ```` ```json ... ``` ```` — Deterministic metadata (`kind: "metric"` or `kind: "table"`, `row_count`, `truncated`, `label`, `value`, `category_breakdowns`, etc.).
5. **`**Trace**`** + nested bullet list — Request ID, Snapshot ID, Model/Provider, Latency, Tables Sent, AST Checks, and Pipeline Steps.

---

## 7. How the Frontend Renders Responses (`frontend/app.js`)

All rendering uses **safe DOM APIs** (`document.createElement` + `textContent`)—never `innerHTML`—so untrusted data cannot cause XSS.

| Content Type | Rendered UI |
|---|---|
| Summary text | Formatted paragraph (`**bold**`, `_italic_`, `` `inline code` ``) |
| `Structured Output` (`kind: "metric"`) | KPI metric card right beneath the summary (e.g., `TOTAL TABLES` → `467`) |
| `Table` section | Scrollable HTML `<table>` with sticky header, row numbers, live filter box (>10 rows), and **CSV copy** button |
| `SQL` section | Collapsible **SQL Query** card with dark code block and **Copy** button |
| `Structured Output` section | Collapsible **Structured Output** card showing `kind · row_count` summary and copyable JSON |
| `Trace` section | Collapsible **Execution Trace** card showing `provider / model · latency` summary and nested steps |
| While waiting for reply | Immediate optimistic user bubble + animated **Thinking** bubble (pulsing avatar, 3-dot wave, live `0.0s` timer) |

---

## 8. How to Build Another Chat Client / Software for RAD-SDB

Any backend (Python, Node.js, PHP/Laravel, Java, C#, Go, mobile app backend) can integrate with RAD-SDB in **4 simple steps**:

1. **Create a Project & Read-Only DB Source in RAD-SDB** (port `8080`).
   - Make sure the DB reader user (e.g., `rad_reader`) has `GRANT SELECT` for **both** `'localhost'` and `'127.0.0.1'` on the target database.
2. **Generate a Project API Key** in RAD-SDB and copy the **full one-time secret key** (store it in your app's backend `.env` or server database—never in frontend code).
3. **Send `POST /v1/chat/completions`** from your backend server with:
   - Header `Authorization: Bearer <YOUR_FULL_KEY>`
   - Header `Content-Type: application/json`
   - JSON body: `model`, `messages` (conversation history), `session_id` (unique per conversation for isolation), `stream` (`true` or `false`), and `user` (end-user identifier).
4. **Store conversation history & render the structured Markdown response** (summary, metric card, scrollable table, collapsible SQL/JSON/Trace) in your UI.

### Example 1 — Python (`requests`, Non-Streaming)

```python
import os
import requests

API_URL = os.environ["RAD_PROJECT_API_URL"]  # e.g. http://127.0.0.1:8000/v1/chat/completions
API_KEY = os.environ["RAD_PROJECT_API_KEY"]  # full secret key, never hardcoded

response = requests.post(
    API_URL,
    headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    },
    json={
        "model": "rad-project",
        "messages": [{"role": "user", "content": "how many tables"}],
        "session_id": "my-app-conv-001",
        "stream": False,
        "user": "user-123",
    },
    timeout=60,
)
response.raise_for_status()
reply = response.json()["choices"][0]["message"]["content"]
print(reply)
```

### Example 2 — Python (`requests`, Streaming SSE)

```python
import json
import os
import requests

API_URL = os.environ["RAD_PROJECT_API_URL"]
API_KEY = os.environ["RAD_PROJECT_API_KEY"]

with requests.post(
    API_URL,
    headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    },
    json={
        "model": "rad-project",
        "messages": [{"role": "user", "content": "show the tables list"}],
        "session_id": "my-app-conv-001",
        "stream": True,
        "user": "user-123",
    },
    stream=True,
    timeout=60,
) as response:
    response.raise_for_status()
    for line in response.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        delta = chunk["choices"][0].get("delta", {}).get("content", "")
        if delta:
            print(delta, end="", flush=True)
```

### Example 3 — Node.js (`fetch`)

```js
const response = await fetch(`${process.env.RAD_PROJECT_API_BASE_URL}/v1/chat/completions`, {
  method: "POST",
  headers: {
    "Authorization": `Bearer ${process.env.RAD_PROJECT_API_KEY}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "rad-project",
    messages: [{ role: "user", content: "how many tables" }],
    session_id: "node-conv-001",
    stream: false,
    user: "user-123",
  }),
});

if (!response.ok) {
  throw new Error(`RAD-SDB returned HTTP ${response.status}: ${await response.text()}`);
}
const data = await response.json();
console.log(data.choices[0].message.content);
```

### Example 4 — PowerShell / `curl.exe`

```powershell
curl.exe -X POST "http://127.0.0.1:8000/v1/chat/completions" `
  -H "Authorization: Bearer $env:RAD_PROJECT_API_KEY" `
  -H "Content-Type: application/json" `
  -d '{"model":"rad-project","messages":[{"role":"user","content":"how many tables"}],"session_id":"cli-001","stream":false,"user":"user-123"}'
```

### Connecting From a Cloud / Remote App (e.g., Vercel)
If another chat app is hosted on the internet while RAD-SDB runs on your PC:
- Cloud servers **cannot** reach `http://127.0.0.1:8000` on your computer.
- Expose port `8000` over HTTPS using Cloudflare Tunnel (already installed locally):
  ```powershell
  cloudflared tunnel --url http://127.0.0.1:8000
  ```
- Configure your remote app's API Base URL to the printed `https://<name>.trycloudflare.com` URL (with endpoint `/v1/chat/completions`).
- Keep your RAD-SDB server and `cloudflared` running while testing.

---

## 9. Common Errors & Fixes

| Error | Cause | Fix |
|---|---|---|
| `401 Invalid project API key format.` | Using the short display prefix (e.g., `rad_pk_432985763fe2`) or Key ID (`key_...`) instead of the full secret | Generate a new key in RAD-SDB and paste the **entire** secret shown once |
| `1044 Access denied for user 'rad_reader'@'localhost' to database '...'` | Missing MySQL `SELECT` grant on either `localhost` or `127.0.0.1` | Run `GRANT SELECT ON <db>.* TO 'rad_reader'@'localhost'; GRANT SELECT ON <db>.* TO 'rad_reader'@'127.0.0.1'; FLUSH PRIVILEGES;` |
| `Could not connect to XAMPP MySQL` | XAMPP MariaDB not started or wrong port/password in `.env` | Start MySQL in XAMPP Control Panel and check `MYSQL_*` in `.env` |
| `Could not reach http://127.0.0.1:8000/...` | RAD-SDB API server is not running | Start RAD-SDB on port `8000` or update API Base URL in `/settings.html` |
| `API Base URL must use HTTPS, or HTTP on localhost/127.0.0.1 with an explicit port` | Plain `http://` used for a non-local domain, or missing port on localhost | Use `https://` for remote servers or include the port for local HTTP |
| `.env` change didn't update `/api/health` | Uvicorn `--reload` watches `.py` files, not `.env` | Restart `.\.venv\Scripts\python.exe run.py` (or save settings via `/settings.html`) |

---

## 10. Checklist for Production / New Chat Apps

- Keep `RAD_PROJECT_API_KEY` **server-side only** (never in browser JS, `localStorage`, Git, or logs).
- Always use **unique `session_id` per conversation** (or `{conversation_id}` mapping) to prevent context leakage between chats.
- Enforce **HTTPS** for remote RAD-SDB URLs.
- Render Markdown/tables with **safe DOM nodes** (no raw `innerHTML`).
- Handle **both** `application/json` and `text/event-stream` (SSE) responses gracefully.
- Never allow untrusted client input to override `api_base_url` or `api_key` on a shared multi-user backend.
- Add user authentication on your own chat app before deploying publicly.
