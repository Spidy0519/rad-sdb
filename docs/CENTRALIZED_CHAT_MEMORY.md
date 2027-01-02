# Centralized Chat Memory

This document explains how RAD-SDB manages conversation lifecycle, follow-up memory, rolling summaries, streaming persistence, and external chat app integration (`D:\College\chat`).

---

## 1. Storage Backend Selection
RAD-SDB stores **all operational metadata, chat history, follow-ups, and memory inside the connected source database (`UDB_STORAGE_MODE=in_db`, default)**:
- **`_udb_chat_sessions`, `_udb_chat_turns`, `_udb_memory_summaries`, `_udb_memory_context`** live directly inside the connected database (or `udb_meta.*` schema on PostgreSQL/MSSQL).
- **`control.db`** holds only protected control-plane records (projects, hashed API keys, permissions, AI configs, audit/request logs).
- Legacy `UDB_STORAGE_MODE=separate` is disabled by default unless `UDB_ALLOW_LEGACY_SEPARATE=true` is explicitly set for migration (`rad migrate-in-db` copies legacy rows idempotently without deleting source files).
- No separate `metadata.db` or `chat.db` is created automatically. If the connected database lacks privileges for `_udb_*` tables, RAD-SDB fails clearly with exact `GRANT` SQL instead of falling back.

---

## 2. Conversation Lifecycle & Session APIs
All `/v1/sessions*` routes require `Authorization: Bearer <RAD_PROJECT_API_KEY>`. Projects using `trust_mode="signed_hmac"` also require valid `X-RAD-User-*` HMAC-SHA256 headers.

### Create Session — `POST /v1/sessions`
```json
{
  "user": "external-user-123",
  "title": "Employee Database Chat"
}
```
Response (`201`):
```json
{
  "session_id": "ses_abc123...",
  "title": "Employee Database Chat",
  "user": "external-user-123",
  "created_at": "2027-01-02T10:00:00+00:00",
  "updated_at": "2027-01-02T10:00:00+00:00",
  "message_count": 0
}
```

### List Sessions — `GET /v1/sessions?user=<user_id>&limit=50&offset=0`
Returns newest-first paginated sessions with `session_id`, `title`, `created_at`, `updated_at`, `last_message`, and `message_count`.

### Get Messages — `GET /v1/sessions/{session_id}/messages?user=<user_id>&limit=200&offset=0`
Returns ordered messages (`id`, `role`, `content`, `created_at`). Optional fields (`summary`, `sql`, `table_meta`, `structured_output`, `trace`) are strictly filtered by the project's Access Policy (`expose_response`, `expose_sql`, `expose_tables`, `expose_structure`, `expose_trace`).

### Rename Session — `PATCH /v1/sessions/{session_id}`
```json
{
  "user": "external-user-123",
  "title": "Q4 Student Reports"
}
```

### Delete Session — `DELETE /v1/sessions/{session_id}?user=<user_id>`
Deletes the conversation, its turns/messages, its rolling summary, its context snapshot, and clears in-memory `ConnectionMemoryStore` cache. Records a non-secret `session.deleted` audit event.

### Admin Inspection Inside RAD-SDB
- `GET /api/v1/projects/{project_id}/sessions`
- `GET /api/v1/projects/{project_id}/sessions/{session_id}/messages?user=<user_id>`
- Visible in **Projects → `<project>` → Requests & Audit (`?tab=logs`)** under **Centralized External Chat History**.

---

## 3. Automatic Memory in `POST /v1/chat/completions`

### Preferred Request (Latest Message Only)
```json
{
  "model": "rad-project",
  "messages": [{ "role": "user", "content": "Group them by department." }],
  "session_id": "ses_abc123",
  "user": "external-user-123",
  "idempotency_key": "req-003",
  "stream": false
}
```

### Legacy Full-Array Compatibility
Clients that send the entire `messages` array remain supported. RAD-SDB seeds prior turns **only** when the session has zero stored messages; subsequent turns load history strictly from RAD-SDB so previously stored messages are never duplicated.

### Missing `session_id`
If `session_id` is omitted, RAD-SDB generates a new `ses_...` ID and returns it in the response (`session_id`).

---

## 4. Follow-Up Context, Rolling Summaries & Context-Window Management
- Before running the AI pipeline, RAD-SDB hydrates `ConnectionMemoryStore` with the session's recent turns (`seq`-ordered) and attaches the rolling summary from `_udb_memory_summaries` (or `project_session_mappings.rolling_summary`).
- Compact follow-up memory is enabled for centralized project sessions (including local Ollama models, capped at `max_turns=4`) while standalone internal Ollama asks remain independent.
- Whenever a conversation exceeds the sliding window (`6` turns in `in_db` / `12` messages in `separate`), older turns are compacted deterministically into a rolling summary (zero extra LLM calls).
- Live trusted database metadata and historical chat memory remain **separate context sources** — historical AI SQL is never treated as trusted schema definition, and every generated query is revalidated by SQLGlot against current policies.

---

## 5. Streaming, Idempotency & Failure Recovery
- **Streaming SSE (`stream: true`):** exchanges are persisted atomically **after** the discrete pipeline succeeds, and the final SSE chunk includes `session_id`, `user_message_id`, and `assistant_message_id`.
- **Failed requests:** errors (422 policy rejection, 503 AI unavailable, timeout) do **not** save incomplete assistant responses.
- **Idempotency:** sending the same `idempotency_key` (body or `Idempotency-Key` header) returns the already-persisted exchange (`idempotent_replay: true`) without re-running or duplicating rows.
- **External Chat App (`D:\College\chat`):** stores only `chat_settings` locally in MariaDB, proxies all session/message operations through `/v1/sessions*`, sends only the latest message on `/chat`, probes `GET /v1/project/me` on **Test connection**, and enforces `Automatic` session isolation by default.

---

## 6. Runtime Python SDK (`RADClient`) & Retention Controls
External Python applications can integrate using only a project API key (`rad_pk_...`) — zero database credentials or AI provider keys required:

```python
from rad_sdb import RADClient

with RADClient(api_key="YOUR_RAD_API_KEY", base_url="http://127.0.0.1:8000") as rad:
    first = rad.chat(message="Show total sales.", session_id="user_001")
    print(first.answer)

    follow_up = rad.chat(message="Now show only January.", session_id="user_001")
    print(follow_up.answer)

    history = rad.get_messages("user_001")
```

### Configuration & Retention
- `UDB_CHAT_RETENTION_DAYS` (default `0` = retain forever; set globally or per-project via `chat_retention_days` on `POST/PATCH /api/v1/projects`).
- `POST /api/v1/projects/{project_id}/sessions/prune` runs retention cleanup on demand (in `in_db` or `separate` mode).
- `UDB_PERSIST_CHAT_SAMPLE_ROWS` (default `true`; set `false` to omit sample rows from stored `table_meta_json` while keeping columns and row counts).
- `MetadataDatabase.ensure_metadata_tables()` and `MetadataDatabase.ensure_chat_tables()` can be initialized independently.
- `POST /v1/chat/completions` accepts either OpenAI-compatible `messages` or a convenience `message` string and returns a `Server-Timing` header (`context`, `pipeline`, `persist`, `total`).
