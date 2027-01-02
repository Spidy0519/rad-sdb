# Simple AI Chat (Local)

A responsive chat interface with a FastAPI backend, local XAMPP MySQL/MariaDB persistence, dynamic server-side integration settings, and connection testing for your external RAD-SDB project API.

## Requirements

- Python 3.10+
- XAMPP with **MySQL** running (default port `3306`)

## 1. Set up the XAMPP database

1. Open **XAMPP Control Panel** and click **Start** next to **MySQL**.
2. Import [`database/schema.sql`](database/schema.sql) once using either:
   - **phpMyAdmin** (`http://localhost/phpmyadmin` → **SQL** tab → paste and run `database/schema.sql`), or
   - Command line:
     ```powershell
     C:\xampp\mysql\bin\mysql.exe -u root < database\schema.sql
     ```

This creates the `simple_chat` database with `conversations`, `messages`, and `chat_settings` tables.

## 2. Configure `.env`

Copy `.env.example` to `.env` for local database/server settings (and optional fallback API URL/key). Chat integration settings saved in **Settings** (`/settings.html`) are stored in MySQL (`chat_settings`) and take precedence over `.env` defaults without restarting the server.

```env
APP_HOST=127.0.0.1
APP_PORT=8001

MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=
MYSQL_DATABASE=simple_chat

RAD_PROJECT_API_URL=http://127.0.0.1:8000/v1/chat/completions
RAD_PROJECT_API_KEY=your-real-api-key
```

## 3. Run locally

```powershell
# First time only (if .venv doesn't exist):
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Start the chat app (defaults to port 8001 from .env, avoiding 8000 and 8080):
.\.venv\Scripts\python.exe run.py
```

Open:
- Chat UI: [http://127.0.0.1:8001](http://127.0.0.1:8001)
- Dynamic Settings: [http://127.0.0.1:8001/settings.html](http://127.0.0.1:8001/settings.html)
- API docs: [http://127.0.0.1:8001/docs](http://127.0.0.1:8001/docs)

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Database connectivity, active model/stream mode, and API readiness |
| `GET` | `/api/settings` | Read saved integration settings (API key masked; never exposed) |
| `PUT` | `/api/settings` | Validate and persist integration settings server-side |
| `POST` | `/api/settings/test-connection` | Verify server URL, endpoint accessibility, and Bearer authentication |
| `GET` | `/api/conversations` | List recent conversations |
| `POST` | `/api/conversations` | Create a conversation |
| `GET` | `/api/conversations/{conversation_id}/messages` | Load ordered messages |
| `POST` | `/api/conversations/{conversation_id}/messages` | Save a user message without calling the AI API |
| `POST` | `/api/conversations/{conversation_id}/chat` | Forward history using saved backend settings (JSON or SSE when `stream: true`) |

## Full Architecture & Integration Guide

See [`ARCHITECTURE.md`](ARCHITECTURE.md) for Mermaid diagrams, database schema details, the exact RAD-SDB external API contract (JSON & SSE streaming), how structured responses are rendered, and copy-paste examples (Python, Node.js, PowerShell) for building another chat client.

See [`UI.md`](UI.md) for the UI design tokens, wireframes, component structure, structured table/card layout, thinking animation, responsive breakpoints, and accessibility patterns.
