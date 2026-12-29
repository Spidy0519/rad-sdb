# RAD AI Hub --- End-to-End Architecture & Implementation Blueprint

**Document type:** Product architecture and technical implementation
specification\
**Purpose:** Turn an existing RAD AI / database-assistant software into
a privately hosted, multi-project AI backend that can be connected to AI
chat interfaces inside other software projects.\
**Deployment model:** RAD AI Hub runs on one privately controlled
hosting server. Customer applications remain on their own servers and
databases.\
**Core principle:** Integrate once per customer application; manage AI
providers, metadata, catalogs, prompts, and project configuration
centrally without repeatedly changing customer application code.

------------------------------------------------------------------------

## 1. Product definition

RAD AI Hub is a central, multi-tenant AI service. It exposes
authenticated APIs and optional SDKs that customer applications can call
from their existing AI chat interfaces.

A customer may have: - An ERP application with its own database. - A
college/institution application with a different database. - A CRM or
other business application with another database.

Each application is registered as a separate **Project** in RAD AI Hub.
Each project has its own: - Project identity and API credentials. -
Database connection or customer-side connector. - Metadata catalog and
schema snapshot. - Table/column allowlists and relationship map. - AI
provider/model configuration. - Prompt and business rules. - User and
role permissions. - Chat sessions and message history. - Query audit
logs, usage limits, and settings.

The central platform is shared infrastructure, **not a shared customer
data space**. Project A must never read Project B's metadata, chat
history, credentials, query results, or database.

### 1.1 What RAD AI Hub is not

-   It is not a public database hosting service.
-   It does not require every customer's database to be moved into RAD
    AI Hub.
-   It is not a single global catalog shared by all customers.
-   It should not require developers to rewrite their AI chat for every
    model/provider change.
-   An API key alone must not grant unrestricted database access.

------------------------------------------------------------------------

## 2. Goals and non-goals

### Goals

1.  Host RAD AI Hub privately under the platform owner's control.
2.  Register and manage multiple customer software projects.
3.  Connect each project to its own database securely.
4.  Discover and maintain independent metadata catalogs.
5.  Provide a stable chat API that existing applications can call.
6.  Support configurable AI providers such as Ollama, Gemini,
    OpenAI-compatible APIs, or other supported providers.
7.  Keep chat sessions and logs separated by project and end user.
8.  Provide an admin dashboard for projects, catalogs, integrations,
    providers, and usage.
9.  Support one-time integration through a documented API and SDKs.
10. Allow central updates without repeatedly editing customer
    application code.

### Non-goals for the first release

-   Replacing the customer's existing application UI.
-   Hosting every customer's operational database in the RAD AI Hub
    database.
-   Supporting arbitrary write queries or unrestricted SQL.
-   Automatically understanding every database without metadata review.
-   Guaranteeing that every language/framework has an SDK on day one.

------------------------------------------------------------------------

## 3. High-level architecture

``` mermaid
flowchart TB
    subgraph CUSTOMER["Customer environment — remains under customer control"]
        UI["Existing software AI chat UI"]
        APP["Customer application backend"]
        AGENT["RAD Connector Agent (if required)"]
        DB[("Customer's own database")]
        UI --> APP
        APP -->|"Private outbound HTTPS"| AGENT
        AGENT --> DB
    end

    subgraph HUB["Private RAD AI Hub hosting"]
        GW["API Gateway / Authentication"]
        TENANT["Tenant & Project Resolver"]
        CHAT["Chat Orchestrator"]
        META["Metadata & Catalog Service"]
        SQL["SQL Planner / Validator / Executor"]
        LLM["AI Provider Router"]
        STORE[("RAD Hub control database")]
        CACHE[("Optional cache / queue")]
        AUDIT["Audit, usage & monitoring"]

        GW --> TENANT
        TENANT --> CHAT
        CHAT --> META
        CHAT --> LLM
        CHAT --> SQL
        META --> STORE
        CHAT --> STORE
        SQL --> AUDIT
        GW --> AUDIT
        LLM --> AUDIT
    end

    APP -->|"HTTPS API request"| GW
    SQL -->|"Approved query request"| AGENT
    AGENT -->|"Read-only query"| DB
    SQL -->|"Query via supported direct connection, if explicitly enabled"| DB
```

### 3.1 Main components

  ---------------------------------------------------------------------
  Component                          Responsibility
  ---------------------------------- ----------------------------------
  Admin Dashboard                    Create projects, configure
                                     providers, inspect status, manage
                                     catalogs and API keys

  API Gateway                        Validate requests, rate-limit,
                                     normalize errors, apply
                                     request-size limits

  Authentication                     Verify project credentials and
                                     optional user identity

  Tenant Resolver                    Resolve the authenticated project
                                     and enforce project scope

  Project Manager                    Store project settings, limits,
                                     integrations, and lifecycle

  Chat Orchestrator                  Run the end-to-end chat workflow

  Metadata Service                   Discover, normalize, version, and
                                     retrieve project-specific schema
                                     metadata

  Catalog Service                    Store tables, columns,
                                     relationships, descriptions, and
                                     approved access rules

  AI Provider Router                 Route requests to the project's
                                     configured provider/model

  SQL Planner                        Convert a user question and
                                     approved metadata into a candidate
                                     query

  SQL Validator                      Parse and reject unsafe or
                                     unauthorized SQL

  Query Executor                     Execute only validated read-only
                                     queries through an approved
                                     database path

  Summary Service                    Turn query output into a clear
                                     user-facing answer

  Connector Agent                    Optional customer-side service for
                                     private databases not directly
                                     reachable by the hub

  Audit & Usage                      Track authentication, model usage,
                                     query activity, errors, and
                                     latency
  ---------------------------------------------------------------------

------------------------------------------------------------------------

## 4. Deployment and database connectivity models

Choose the connectivity model per project. Do not assume every
customer's database is publicly reachable.

### Model A --- Customer backend calls RAD Hub; RAD Hub connects to customer database

Flow: 1. Customer backend sends a chat request to RAD AI Hub. 2. RAD Hub
authenticates the project and resolves its saved database connection. 3.
RAD Hub connects to the customer's database over a private network, VPN,
or tightly restricted TLS connection. 4. RAD Hub runs approved read-only
queries and returns the result.

Use only when the database can be reached securely. Never expose a
database port to the public internet merely to make integration easy.
Prefer VPN/private networking, IP allowlisting, TLS, a dedicated
read-only database user, and firewall restrictions.

### Model B --- Recommended default: customer-side connector with outbound connection

Flow: 1. Install a small RAD Connector Agent in the customer's
environment. 2. The agent connects outbound to RAD AI Hub using TLS and
a project-specific enrollment credential. 3. The agent maintains a
secure long-polling/WebSocket connection or polls for authorized jobs.
4. RAD Hub sends a signed, scoped query task to that agent. 5. The agent
validates the task and runs it using a local read-only database account.
6. The agent returns only the approved result to RAD Hub.

Advantages: - Customer database does not need a public inbound port. -
Works when the database is on a local server or private network. - Each
customer controls where the agent runs and which database it can
access. - A customer can revoke the agent credential.

Important connector rules: - Use outbound TLS only by default. - Never
accept arbitrary shell commands or arbitrary code from the hub. - The
agent must independently validate the project/database target and SQL
policy. - Restrict query type, tables, execution time, row count, and
response size. - Use a dedicated database account with SELECT-only
permissions. - Keep the agent's local configuration and credentials
protected. - Support agent versioning, heartbeat, revocation, and update
policy. - Do not send database passwords back to the hub in ordinary API
requests.

### Model C --- Customer backend proxies database operations

The customer installs a small adapter in its existing backend. RAD Hub
sends a request to the customer backend's registered connector endpoint,
and that backend performs the database operation locally.

This can be suitable when the customer already has a backend API and
does not want to run a separate agent. Authenticate requests using
mutual TLS or signed short-lived requests. Do not expose a generic
unauthenticated SQL endpoint.

### Recommendation

Support Model B as the preferred general-purpose option, Model A for
controlled private-network deployments, and Model C for customers who
prefer to implement the adapter in their own backend. The chat API
should remain the same regardless of database connectivity model.

------------------------------------------------------------------------

## 5. Multi-tenant data isolation

A **tenant** is the customer organization. A **project** is one
software/database integration belonging to that tenant. A tenant may own
multiple projects.

Example:

``` text
Tenant: ABC Group
  Project: ABC ERP
    Database: abc_erp
    Catalog: abc_erp_catalog_v1
    Chat history: ABC ERP only
  Project: ABC HR
    Database: abc_hr
    Catalog: abc_hr_catalog_v1
    Chat history: ABC HR only

Tenant: XYZ College
  Project: XYZ Campus
    Database: xyz_campus
    Catalog: xyz_campus_catalog_v1
    Chat history: XYZ Campus only
```

### 5.1 Isolation requirements

-   Resolve `tenant_id` and `project_id` from authenticated server-side
    credentials, never trust values supplied by the browser.
-   Every project-owned database row must include `tenant_id` and
    `project_id`, or be stored in a strictly isolated schema/database.
-   Apply tenant/project filters in the service/repository layer and,
    where supported, database row-level security.
-   Use separate secrets per project and encrypt them at rest.
-   Scope cache keys, queues, files, vector indexes, and logs by tenant
    and project.
-   A chat session must belong to exactly one project and one user
    identity.
-   Reject a session ID if it belongs to another project or user.
-   Never use a global metadata cache without project scope.
-   Include automated cross-tenant access tests in CI.
-   Do not log raw database passwords, API keys, or sensitive result
    rows.

### 5.2 Project resolution

Recommended request authentication: - Project API key identifies the
integration/project. - A signed user token or backend-provided user
identity identifies the end user. - Project configuration determines the
permitted database, model, catalog, and policy.

The API key must be treated as a secret. Prefer storing only a
cryptographic hash of the key for verification, displaying the full key
only once at creation, and supporting rotation/revocation. For stronger
protection, use a key ID plus secret, request timestamps, nonces, and
HMAC signatures for server-to-server calls.

Do not put a permanent project secret in browser JavaScript or a mobile
app bundle. The customer's backend should call RAD Hub. If direct
browser access is unavoidable, issue short-lived, narrowly scoped tokens
from the customer's backend.

------------------------------------------------------------------------

## 6. Admin dashboard --- required tabs

Keep the initial dashboard focused. The first release needs three main
tabs plus project detail pages.

### 6.1 Projects

Functions: - Create, edit, suspend, archive, and delete a project. - Set
project name, tenant, environment, description, and allowed origins
where relevant. - Choose database connection mode: direct private
connection, connector agent, or customer backend adapter. - View
connection status, last heartbeat, last catalog sync, and current
integration version. - Enable/disable chat for a project. - Configure
per-project request limits and data-access policy.

Project details should show: - Project ID (immutable). - Tenant ID. -
Project status. - Database connectivity status. - Active catalog
version. - Configured AI provider/model. - Integration/SDK version. -
Last successful request.

### 6.2 Database & Catalog

Functions: - Register a database or connector. - Test connection. -
Discover schemas/tables/columns. - Import metadata. - View and edit
table/column descriptions. - Detect primary keys, foreign keys, and
relationships. - Approve or deny tables and columns. - Configure row
limits and sensitive-column exclusions. - Refresh catalog after schema
changes. - Keep catalog versions and a rollback option.

Catalog states: `not_connected` → `connected` → `discovering` →
`review_required` → `active` → `stale` / `failed`.

Do not automatically expose every discovered table to the AI. Discovery
and permission approval are separate steps.

### 6.3 API & Integration

Functions: - Create/revoke/rotate project API credentials. - Create
connector enrollment credentials. - Show copyable integration
instructions for the selected framework. - Show API endpoint, SDK
version, and request examples. - Test authentication and chat
connectivity. - Show recent API requests, status codes, latency, and
usage. - Provide a health-check endpoint and troubleshooting guide.

Display a one-time secret only when created. After that, show a masked
value and a rotation action.

### 6.4 Project-level settings

Inside each project: - AI provider and model. - Temperature and token
limits where supported. - System prompt and SQL-generation
instructions. - Default schema/catalog version. - Allowed tables and
columns. - Read-only policy and maximum rows. - User-role mapping. -
Chat history retention. - Request and daily usage limits. - Timeouts and
fallback provider, if configured.

------------------------------------------------------------------------

## 7. Core request and response flow

### 7.1 First-time project onboarding

``` mermaid
sequenceDiagram
    participant Admin as RAD Hub Admin
    participant Hub as RAD AI Hub
    participant DB as Hub Control DB
    participant Customer as Customer Backend
    participant Agent as Customer Connector
    participant Data as Customer Database

    Admin->>Hub: Create tenant and project
    Hub->>DB: Save project and default policy
    Admin->>Hub: Register connector / database mode
    Hub->>DB: Save encrypted connection reference
    Admin->>Hub: Create enrollment credential
    Customer->>Agent: Install and configure agent
    Agent->>Hub: Outbound TLS enrollment
    Hub->>Agent: Validate enrollment and issue agent identity
    Agent->>Data: Test read-only database connection
    Agent->>Hub: Report connection status
    Admin->>Hub: Start schema discovery
    Hub->>Agent: Request metadata discovery
    Agent->>Data: Read schema metadata only
    Agent->>Hub: Return normalized metadata
    Hub->>DB: Store project-specific catalog version
    Admin->>Hub: Review and approve tables/columns
    Hub->>DB: Activate catalog
    Admin->>Customer: Provide integration instructions and project key
```

### 7.2 Normal AI chat request

``` mermaid
sequenceDiagram
    participant UI as Existing Customer Chat UI
    participant App as Customer Backend
    participant API as RAD Hub API
    participant Auth as Auth / Tenant Resolver
    participant Chat as Chat Orchestrator
    participant Meta as Project Catalog
    participant LLM as AI Provider
    participant SQL as SQL Validator / Executor
    participant Agent as Connector or DB Adapter

    UI->>App: User asks a question
    App->>API: Authenticated chat request
    API->>Auth: Verify key, user, project, limits
    Auth-->>API: Trusted project context
    API->>Chat: Start or continue session
    Chat->>Meta: Load active project catalog and permissions
    Meta-->>Chat: Allowed schema context
    Chat->>LLM: Generate query plan / candidate SQL
    LLM-->>Chat: Candidate SQL and explanation
    Chat->>SQL: Validate SQL and policy
    SQL->>Agent: Execute approved read-only query
    Agent-->>SQL: Bounded result set
    SQL-->>Chat: Validated result
    Chat->>LLM: Summarize result (if configured)
    LLM-->>Chat: User-friendly answer
    Chat-->>API: Structured response
    API-->>App: JSON response
    App-->>UI: Render answer in existing chat
```

### 7.3 Follow-up question flow

For follow-up questions, the application sends the same `session_id`.
RAD Hub: 1. Confirms the session belongs to the authenticated project
and user. 2. Loads only that session's permitted conversation history.
3. Resolves the follow-up against the current project catalog and
policy. 4. Revalidates every newly generated query. 5. Saves the new
messages and audit record.

Never trust conversation history as authorization. A previous answer or
SQL query does not grant permission to access a table.

------------------------------------------------------------------------

## 8. Stable API contract

Keep the API contract stable so customer applications do not need code
changes when the internal AI engine changes.

Suggested base URL:

``` text
https://api.your-domain.example/v1
```

### 8.1 Main endpoints

  -----------------------------------------------------------------------
  Method                Endpoint                    Purpose
  --------------------- --------------------------- ---------------------
  GET                   `/health`                   Public service health

  GET                   `/v1/project/me`            Return authenticated
                                                    project information

  POST                  `/v1/chat`                  Send a message /
                                                    continue a session

  GET                   `/v1/sessions`              List sessions for the
                                                    authenticated user,
                                                    if enabled

  GET                   `/v1/sessions/{id}`         Read one authorized
                                                    session

  DELETE                `/v1/sessions/{id}`         Delete one authorized
                                                    session, if policy
                                                    allows

  GET                   `/v1/catalog/status`        Get current catalog
                                                    status

  POST                  `/v1/catalog/sync`          Request catalog sync,
                                                    restricted to
                                                    admin/backend
                                                    credentials

  GET                   `/v1/usage`                 Project usage summary

  POST                  `/v1/connector/enroll`      Enroll a connector
                                                    using a one-time
                                                    credential

  POST                  `/v1/connector/heartbeat`   Connector health
                                                    heartbeat

  POST                  `/v1/connector/result`      Return a task result
                                                    using connector
                                                    authentication
  -----------------------------------------------------------------------

Do not expose administrative endpoints to ordinary chat credentials. Use
separate scopes/credentials for project admin, chat runtime, and
connector operations.

### 8.2 Chat request

``` json
{
  "message": "Show total sales this month",
  "session_id": null,
  "user": {
    "id": "user-123",
    "role": "manager"
  },
  "context": {
    "timezone": "Asia/Kolkata",
    "locale": "en-IN"
  }
}
```

The server derives tenant and project from authentication. It must not
accept a client-supplied `project_id` as the authority for data access.

### 8.3 Chat response

``` json
{
  "request_id": "req_01...",
  "session_id": "ses_01...",
  "status": "completed",
  "answer": "Total sales for this month are ...",
  "data": {
    "columns": ["month", "total_sales"],
    "rows": []
  },
  "query": {
    "executed": true,
    "display_sql": null
  },
  "metadata": {
    "catalog_version": 12,
    "provider": "configured-provider",
    "model": "configured-model"
  }
}
```

Only return SQL text when the project explicitly enables it and the
caller is authorized. Avoid returning sensitive database details or
internal prompts.

### 8.4 Error response

``` json
{
  "request_id": "req_01...",
  "error": {
    "code": "CATALOG_NOT_READY",
    "message": "The project catalog is not active yet."
  }
}
```

Use stable error codes such as: - `INVALID_API_KEY` -
`PROJECT_SUSPENDED` - `USER_NOT_AUTHORIZED` - `RATE_LIMITED` -
`CATALOG_NOT_READY` - `CONNECTOR_OFFLINE` - `QUERY_REJECTED` -
`DATABASE_TIMEOUT` - `AI_PROVIDER_ERROR` - `SESSION_NOT_FOUND`

Do not expose stack traces, credentials, raw driver errors, or sensitive
SQL details to customer clients.

------------------------------------------------------------------------

## 9. Chat engine workflow

The chat engine should reuse the existing RAD Text-to-SQL workflow where
possible, but make its inputs project-scoped.

Recommended pipeline:

1.  **Request validation** --- validate JSON, message length, session
    ownership, and request ID.
2.  **Authentication** --- identify project and end user.
3.  **Authorization** --- load user role and project-specific
    table/column permissions.
4.  **Session context** --- load conversation history for that
    project/user/session.
5.  **Question understanding** --- normalize the question and identify
    intent.
6.  **Metadata retrieval** --- retrieve only relevant tables, columns,
    relationships, and descriptions from the active project catalog.
7.  **Query planning** --- generate a query plan and candidate SQL using
    the selected provider.
8.  **SQL validation** --- parse SQL with a proper SQL parser; enforce
    SELECT-only policy and allowlists.
9.  **Execution** --- execute through the project's configured
    connector/connection.
10. **Result limiting** --- enforce row, column, byte, and
    execution-time limits.
11. **Summarization** --- generate a concise answer from the bounded
    result.
12. **Persistence** --- save messages, model usage, catalog version, and
    audit information.
13. **Response** --- return the stable API response.

### 9.1 SQL safety requirements

For the first production version: - Allow only one read-only `SELECT`
statement, or a carefully controlled read-only `WITH ... SELECT` if the
SQL parser and validator can prove it is safe. - Reject INSERT, UPDATE,
DELETE, DROP, ALTER, CREATE, TRUNCATE, GRANT, REVOKE,
transaction-control statements, and multi-statement SQL. - Reject
comments and suspicious constructs if the current validator policy
requires it. - Reject unauthorized tables, schemas, columns, and
functions. - Do not permit `SELECT *` by default; explicitly select
approved columns. - Enforce database-native read-only permissions as the
final safety boundary. - Apply statement timeout, row limit,
memory/resource limits where available, and response-size cap. - Use
parameterized values; never concatenate user text directly into SQL. -
Validate identifiers against catalog metadata and allowlists. - Log
query hash, policy decision, duration, and row count. Restrict storage
of raw SQL and result data. - Treat database contents as untrusted
input; data returned from a database must not be allowed to override
system or security instructions.

A SQL validator is not a replacement for a read-only database account.
Use both.

### 9.2 Role-based access

Do not rely only on a role name generated by the AI. The customer
backend should provide a trusted, signed user identity/role claim, or
RAD Hub should validate a short-lived token issued by the customer
backend.

Example policy: - Admin: approved business tables. - Manager: selected
reporting tables and columns. - Staff: only permitted
department/assigned records. - Student: only the student's own records,
enforced by server-side row filters or safe parameterized predicates.

Row-level access rules must be deterministic server-side policy, not
instructions in an LLM prompt alone.

------------------------------------------------------------------------

## 10. Metadata and catalog design

Each project gets an independent catalog. Catalog records should be
versioned so an active chat can identify exactly which schema snapshot
it used.

### 10.1 Discovery data

Collect, where supported: - Database engine and version. - Schema
names. - Table names and types. - Column names and data types. -
Nullability and defaults. - Primary keys. - Foreign keys. - Index
information where useful. - Relationship edges. - Table/column
descriptions. - Approved/blocked status. - Sensitivity labels. -
Optional business synonyms and sample values approved by the customer.

Avoid importing actual personal data as sample metadata. If sample
values are needed, mask or synthesize them.

### 10.2 Suggested catalog lifecycle

``` text
Project created
   ↓
Database/connector registered
   ↓
Connection tested
   ↓
Schema discovery
   ↓
Metadata normalized
   ↓
Admin reviews tables and columns
   ↓
Relationships and descriptions confirmed
   ↓
Catalog version activated
   ↓
Chat uses active version
   ↓
Schema change detected → new version → review → activate
```

### 10.3 Catalog versioning

Suggested fields: - `catalog_id` - `tenant_id` - `project_id` -
`version` - `status` - `source_database` - `schema_fingerprint` -
`created_at` - `activated_at` - `created_by`

Keep prior catalog versions for rollback and audit. A chat request
should record the catalog version used.

------------------------------------------------------------------------

## 11. AI provider management

AI provider configuration belongs to the project, not to a global
hard-coded constant.

Each project can select: - Provider: Ollama, Gemini, OpenAI-compatible
API, or another implemented adapter. - Model name. - Endpoint/base URL,
if applicable. - Secret reference. - Generation parameters. - Timeout
and retry policy. - Optional fallback provider.

### Provider architecture

Use a common internal interface:

``` python
class AIProvider:
    def generate(self, messages, settings):
        raise NotImplementedError
```

Implement provider adapters behind this interface. The chat orchestrator
should not contain provider-specific logic.

### Provider security

-   Encrypt provider API keys at rest using a managed
    secret/key-encryption approach.
-   Never return stored secrets to the dashboard after creation.
-   Restrict Ollama/private model endpoints to trusted networks.
-   Validate configured endpoint hosts to reduce SSRF risk.
-   Apply per-project token and cost limits.
-   Record provider/model and usage metadata without exposing secrets.
-   Make provider changes centrally configurable; keep the public chat
    API unchanged.

------------------------------------------------------------------------

## 12. Suggested control database schema

The RAD Hub control database stores platform configuration and
project-specific metadata. It is not the customer's operational
database.

  ---------------------------------------------------------------------
  Table                              Important fields
  ---------------------------------- ----------------------------------
  `tenants`                          `id`, `name`, `status`,
                                     `created_at`

  `projects`                         `id`, `tenant_id`, `name`, `slug`,
                                     `status`, `environment`

  `project_members`                  `id`, `tenant_id`, `project_id`,
                                     `user_id`, `role`

  `api_credentials`                  `id`, `project_id`, `key_hash`,
                                     `key_prefix`, `scopes`,
                                     `expires_at`, `revoked_at`

  `connector_instances`              `id`, `project_id`, `agent_id`,
                                     `status`, `last_seen_at`,
                                     `version`

  `database_connections`             `id`, `project_id`, `mode`,
                                     `engine`, `secret_ref`, `status`

  `catalogs`                         `id`, `project_id`, `version`,
                                     `status`, `fingerprint`

  `catalog_tables`                   `id`, `catalog_id`, `schema_name`,
                                     `table_name`, `description`,
                                     `is_allowed`

  `catalog_columns`                  `id`, `table_id`, `column_name`,
                                     `data_type`, `description`,
                                     `is_allowed`, `sensitivity`

  `catalog_relationships`            `id`, `catalog_id`,
                                     `source_table`, `source_column`,
                                     `target_table`, `target_column`

  `project_ai_settings`              `id`, `project_id`, `provider`,
                                     `model`, `secret_ref`,
                                     `settings_json`

  `project_policies`                 `id`, `project_id`, `policy_json`,
                                     `version`

  `chat_sessions`                    `id`, `tenant_id`, `project_id`,
                                     `external_user_id`, `created_at`,
                                     `updated_at`

  `chat_messages`                    `id`, `session_id`, `role`,
                                     `content`, `created_at`,
                                     `request_id`

  `query_audits`                     `id`, `tenant_id`, `project_id`,
                                     `session_id`, `query_hash`,
                                     `decision`, `duration_ms`,
                                     `row_count`

  `usage_records`                    `id`, `tenant_id`, `project_id`,
                                     `provider`, `model`,
                                     `input_tokens`, `output_tokens`,
                                     `created_at`

  `api_request_logs`                 `id`, `tenant_id`, `project_id`,
                                     `request_id`, `status_code`,
                                     `latency_ms`, `created_at`
  ---------------------------------------------------------------------

Use database migrations, foreign keys, indexes, and retention policies.
Use UUID/ULID identifiers where useful. Add tenant/project indexes to
all frequently queried project-owned tables.

### Data storage strategy

For an initial deployment, one control database with strict
tenant/project scoping can work. For stronger isolation or regulated
customers, offer a separate database/schema per tenant. Do not claim
that a shared database is isolated merely because every row has a
`project_id`; enforce isolation in application code and database policy,
and test it.

------------------------------------------------------------------------

## 13. One-time customer integration

The customer's existing chat UI remains theirs. Their backend calls RAD
Hub through a stable API.

### 13.1 Recommended integration pattern

``` text
Browser / Mobile Chat UI
        |
        v
Customer's existing backend
        |
        | Project credential stored as server secret
        v
RAD AI Hub /v1/chat
        |
        v
Structured response
        |
        v
Customer backend → existing chat UI
```

The project key must stay on the server. Do not embed a permanent secret
in frontend JavaScript, HTML, mobile app code, or a public Git
repository.

### 13.2 Python SDK example

The following is an illustrative SDK API; implement and publish the
package before asking customers to install it.

``` bash
pip install rad-ai
```

``` python
import os
from rad_ai import RADClient

rad = RADClient(
    base_url=os.environ["RAD_AI_BASE_URL"],
    api_key=os.environ["RAD_AI_PROJECT_KEY"],
)

result = rad.chat(
    message="Show total sales this month",
    user_id="user-123",
    user_role="manager",
    session_id=None,
)

print(result.answer)
print(result.session_id)
```

### 13.3 Direct HTTP example

``` python
import os
import requests

response = requests.post(
    f'{os.environ["RAD_AI_BASE_URL"]}/v1/chat',
    headers={
        "Authorization": f'Bearer {os.environ["RAD_AI_PROJECT_KEY"]}',
        "Content-Type": "application/json",
    },
    json={
        "message": "Show total sales this month",
        "session_id": None,
        "user": {
            "id": "user-123",
            "role": "manager"
        }
    },
    timeout=60,
)

response.raise_for_status()
result = response.json()
print(result["answer"])
```

For production, prefer a signed user token or trusted backend-to-backend
user identity. Do not allow a client to claim an arbitrary role. The RAD
Hub must validate user claims according to the configured trust model.

### 13.4 PHP / Laravel integration example

``` php
use Illuminate\Support\Facades\Http;

$response = Http::withToken(config('services.rad_ai.project_key'))
    ->acceptJson()
    ->post(config('services.rad_ai.base_url') . '/v1/chat', [
        'message' => $request->input('message'),
        'session_id' => $request->input('session_id'),
        'user' => [
            'id' => (string) auth()->id(),
            'role' => auth()->user()->role,
        ],
    ]);

$response->throw();

return response()->json($response->json());
```

Store the values in server environment configuration, not in source
code:

``` env
RAD_AI_BASE_URL=https://api.your-domain.example
RAD_AI_PROJECT_KEY=your-server-side-secret
```

### 13.5 What one-time integration actually means

The customer integrates the stable API once. After that, internal
changes to the RAD Hub---such as switching from one AI provider to
another, refreshing metadata, changing prompts, or updating query
planning---should not require customer code changes, provided the public
API contract remains backward-compatible.

A new feature that changes the request/response contract may require a
versioned SDK/API update. Do not promise that no code change will ever
be needed.

------------------------------------------------------------------------

## 14. Connector Agent design

Build a lightweight agent only if the selected database connectivity
model needs it.

Responsibilities: - Enroll to a project using a one-time enrollment
credential. - Receive a scoped agent identity. - Connect to the
local/private database using a read-only account. - Send schema
discovery results. - Receive approved query tasks. - Validate task
signature, project identity, expiry, and allowed operation. - Execute
read-only SQL with strict limits. - Return bounded results. - Send
heartbeat and agent version. - Support credential revocation and safe
upgrades.

Do not make the agent a remote shell, general-purpose tunnel, or
unrestricted SQL proxy.

### Agent task envelope (illustrative)

``` json
{
  "task_id": "task_123",
  "project_id": "project_abc",
  "operation": "execute_readonly_query",
  "catalog_version": 12,
  "sql": "SELECT ...",
  "parameters": [],
  "limits": {
    "max_rows": 200,
    "timeout_seconds": 15,
    "max_response_bytes": 500000
  },
  "expires_at": "2026-12-29T12:00:00Z",
  "signature": "..."
}
```

The agent must independently enforce its local policy. A hub-side policy
error must not be enough to authorize unsafe execution.

------------------------------------------------------------------------

## 15. Security checklist

### Authentication and secrets

-   [ ] Project keys are generated with cryptographically secure
    randomness.
-   [ ] Store key hashes, not reusable plaintext keys.
-   [ ] Show full key only once.
-   [ ] Separate runtime, admin, and connector credentials.
-   [ ] Support expiry, rotation, revocation, and scopes.
-   [ ] Keep secrets in environment/secret manager, not source control.
-   [ ] Use TLS for every network hop.
-   [ ] Consider HMAC request signing, timestamp, and nonce protection
    for server-to-server calls.

### Database

-   [ ] Dedicated read-only account per customer/project.
-   [ ] No public database exposure by default.
-   [ ] Private networking/VPN or outbound connector preferred.
-   [ ] SQL parser and allowlist validation.
-   [ ] Query timeout, row limit, and response-size limit.
-   [ ] No multi-statement execution.
-   [ ] Sensitive columns blocked or masked.
-   [ ] Row-level access enforced by deterministic policy.
-   [ ] Connector cannot execute arbitrary shell commands.

### Tenant isolation

-   [ ] Project identity derived from verified credentials.
-   [ ] All reads and writes scoped by tenant and project.
-   [ ] Session ownership checked on every request.
-   [ ] Cache and queue keys include tenant/project.
-   [ ] Files and metadata are project-scoped.
-   [ ] Automated tests attempt cross-project access.
-   [ ] Admin access is audited and role-limited.

### Application and operations

-   [ ] Request rate limits and abuse protection.
-   [ ] Input validation and output encoding.
-   [ ] CORS allowlist where browser access is supported.
-   [ ] SSRF protection for provider endpoint configuration.
-   [ ] Dependency and container image scanning.
-   [ ] Backups encrypted and restore-tested.
-   [ ] Audit log retention and deletion policy.
-   [ ] Incident response and credential rotation procedure.

------------------------------------------------------------------------

## 16. Deployment architecture

### 16.1 Production topology

``` text
Internet
   |
   v
DNS + TLS
   |
   v
Reverse Proxy (Nginx / Caddy)
   |
   +---- Admin Dashboard
   |
   +---- RAD Hub API
             |
             +---- Chat workers
             +---- Metadata workers
             +---- Connector task service
             +---- AI provider adapters
             |
             +---- PostgreSQL control database
             +---- Redis (optional: queue/cache/rate limits)
```

Recommended production foundations: - Linux VPS or cloud VM with a
supported container runtime. - Reverse proxy with TLS certificates. -
API and worker processes deployed as separate services/containers. -
PostgreSQL for platform configuration, metadata, sessions, and audit
records. - Redis only when needed for queues, distributed rate limiting,
or short-lived cache. - Encrypted backups stored separately from the
server. - Monitoring for CPU, memory, disk, database, API latency,
errors, and connector heartbeat. - Firewall rules allowing only required
inbound ports. - Separate development, staging, and production
environments.

Do not start with a complicated Kubernetes deployment unless scale and
operations justify it. A well-managed Docker Compose deployment can be a
reasonable first production setup, with a documented migration path.

### 16.2 Suggested service layout

``` text
rad-ai-hub/
├── apps/
│   ├── admin-web/
│   └── api/
├── services/
│   ├── chat-orchestrator/
│   ├── metadata-service/
│   ├── provider-router/
│   ├── query-validator/
│   ├── query-executor/
│   └── connector-manager/
├── packages/
│   ├── api-contracts/
│   ├── provider-interface/
│   └── shared-security/
├── sdk/
│   ├── python/
│   └── php/
├── connector/
│   └── agent/
├── migrations/
├── deployment/
│   ├── docker/
│   ├── nginx/
│   └── scripts/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── security/
│   └── tenant-isolation/
└── docs/
```

This is a logical layout, not a requirement to split every module into a
separate microservice immediately. Start as a modular monolith if that
is simpler to build and deploy. Keep clear module boundaries so
components can be separated later.

------------------------------------------------------------------------

## 17. Reliability, performance, and observability

### Reliability

-   Set connection, provider, and query timeouts.
-   Retry only transient failures and avoid duplicate query execution
    where possible.
-   Give every request a unique `request_id`.
-   Use idempotency keys for operations that may be retried.
-   Keep connector heartbeat and offline status.
-   Return clear errors when a catalog is stale or a connector is
    offline.
-   Never silently execute against a different project's database as a
    fallback.

### Performance

-   Retrieve only relevant metadata instead of sending the entire
    catalog to the model.
-   Cache metadata by project and catalog version.
-   Reuse database connection pools safely per project/connector.
-   Set bounded result rows and response sizes.
-   Use asynchronous workers for metadata discovery and long-running
    tasks.
-   Set per-project concurrency limits.
-   Measure provider latency and token usage before optimizing.

### Monitoring

Track: - API request count and error rate. - Median and p95 latency. -
AI provider latency and token usage. - SQL validation rejection count. -
Query duration and row count. - Connector online/offline status. -
Catalog sync failures and age. - Per-project usage and rate-limit
events.

Avoid logging secrets, full personal records, or unrestricted query
result payloads.

------------------------------------------------------------------------

## 18. Admin user journey

1.  Admin signs into the private RAD AI Hub dashboard.
2.  Creates a tenant.
3.  Creates a project under that tenant.
4.  Selects database connectivity mode.
5.  Registers a database connection or enrolls a connector.
6.  Tests the connection.
7.  Starts metadata discovery.
8.  Reviews and approves catalog tables/columns/relationships.
9.  Selects the AI provider/model and project prompt.
10. Sets role-based access, row limits, and query policies.
11. Creates a runtime API credential.
12. Copies the integration guide for the customer's framework.
13. Customer adds the server-side integration once.
14. Customer tests the connection and sends a test chat.
15. Admin monitors project health, usage, and errors.
16. When the customer adds tables, admin refreshes the catalog and
    activates a new version.

------------------------------------------------------------------------

## 19. Customer developer journey

1.  Receives the project integration details from the RAD Hub
    administrator.
2.  Adds the RAD SDK or HTTP client to the existing backend.
3.  Stores the project key in server-side environment configuration.
4.  Maps the authenticated application's user ID and trusted role.
5.  Sends chat messages to the RAD Hub API.
6.  Stores the returned `session_id` in the existing application's chat
    state.
7.  Renders the returned answer and optional bounded data in the
    existing chat UI.
8.  Uses the same integration after provider/model or catalog
    configuration changes.

The customer's existing chat UI does not need to be replaced. It only
needs to call its own backend endpoint, which forwards the request to
RAD AI Hub.

------------------------------------------------------------------------

## 20. Implementation roadmap

Build in stages. Do not try to implement every advanced feature at once.

### Phase 1 --- Multi-project foundation

-   [ ] Tenant and project tables.
-   [ ] Project CRUD in dashboard.
-   [ ] Project-scoped API credentials.
-   [ ] Authentication middleware and project resolver.
-   [ ] Project-scoped settings and audit logs.
-   [ ] Tenant isolation tests.

**Exit condition:** Two projects can be created and authenticated
independently; one cannot access the other's records.

### Phase 2 --- Database and metadata catalog

-   [ ] Database connection abstraction.
-   [ ] Read-only connection testing.
-   [ ] Schema discovery.
-   [ ] Catalog tables, columns, and relationships.
-   [ ] Admin review/allowlist UI.
-   [ ] Catalog versioning and activation.
-   [ ] Separate catalog retrieval by project.

**Exit condition:** Two projects with different schemas maintain
independent active catalogs.

### Phase 3 --- Reusable chat API

-   [ ] Stable `/v1/chat` contract.
-   [ ] Session ownership and user identity.
-   [ ] Project-specific metadata retrieval.
-   [ ] Existing RAD question/metadata/SQL/summary workflow integrated.
-   [ ] SQL parser and read-only validation.
-   [ ] Bounded query execution.
-   [ ] Structured response and stable errors.

**Exit condition:** A chat request for Project A can only use Project
A's catalog and approved database connection.

### Phase 4 --- Customer-side connector

-   [ ] Connector enrollment.
-   [ ] Outbound TLS communication.
-   [ ] Heartbeat and revocation.
-   [ ] Metadata discovery through connector.
-   [ ] Signed, scoped query tasks.
-   [ ] Local read-only query execution.
-   [ ] Offline/error handling.

**Exit condition:** A customer database behind a firewall can be queried
without opening a public inbound database port.

### Phase 5 --- Provider management

-   [ ] Provider interface.
-   [ ] Provider adapters.
-   [ ] Per-project model configuration.
-   [ ] Encrypted provider secrets.
-   [ ] Timeout/retry and usage accounting.
-   [ ] Dashboard provider settings.

**Exit condition:** The admin can change a project's provider/model
without changing the customer's integration code.

### Phase 6 --- SDKs and developer experience

-   [ ] Python SDK.
-   [ ] PHP/Laravel integration package or documented adapter.
-   [ ] Quick-start guide.
-   [ ] Example application.
-   [ ] Integration health test.
-   [ ] API versioning and compatibility tests.

**Exit condition:** A developer can connect a sample application using
the published documentation and one server-side integration.

### Phase 7 --- Production hardening

-   [ ] Security review and penetration testing.
-   [ ] Backup/restore test.
-   [ ] Rate limits and quotas.
-   [ ] Monitoring and alerting.
-   [ ] Data retention/deletion workflows.
-   [ ] Load and concurrency tests.
-   [ ] Incident and credential-rotation runbooks.

**Exit condition:** Production release checklist passes and recovery
procedures are documented.

------------------------------------------------------------------------

## 21. Testing strategy

### Functional tests

-   Create, update, suspend, and delete projects.
-   Create, rotate, and revoke credentials.
-   Connect/disconnect databases.
-   Discover and activate catalog versions.
-   Ask questions and continue sessions.
-   Switch providers without changing API payloads.
-   Refresh metadata after schema changes.

### Tenant-isolation tests

-   Project A key requests Project B project details --- must fail.
-   Project A session ID is submitted by Project B --- must fail.
-   Project A tries to access Project B catalog --- must fail.
-   Project A connector submits a task for Project B --- must fail.
-   Cache entries, logs, and usage are checked for project scope.
-   User with one role tries to access a blocked table/column --- must
    fail.

### SQL safety tests

-   INSERT/UPDATE/DELETE/DDL --- rejected.
-   Multiple statements --- rejected.
-   Unauthorized table --- rejected.
-   Unauthorized column --- rejected.
-   Excessive row request --- capped/rejected.
-   Long-running query --- timed out.
-   Malformed SQL --- rejected safely.
-   Prompt injection inside database text --- must not change policy.
-   Database account itself cannot write.

### Failure tests

-   AI provider unavailable.
-   Connector offline.
-   Database unavailable.
-   Catalog not active.
-   Invalid/revoked key.
-   Rate limit exceeded.
-   Request times out.
-   Customer retries the same request.

------------------------------------------------------------------------

## 22. Decisions to finalize before coding

These are product decisions, not details to leave to guesswork:

1.  **Tenant model:** One tenant can own multiple projects; confirm
    whether a project maps to one database or can have multiple named
    data sources.
2.  **Connectivity:** Use connector agent as the default for private
    customer databases; allow direct private-network connections only
    when safe.
3.  **User identity:** Decide how customer backend proves the end user's
    identity and role. Never trust a role supplied directly by an
    untrusted browser.
4.  **Chat ownership:** Decide whether RAD Hub stores all conversation
    content, stores only session state, or supports customer-managed
    history.
5.  **Data retention:** Define retention periods for messages, query
    audits, and usage records.
6.  **Provider billing:** Decide whether customers use the platform
    owner's provider credentials or bring their own provider key.
7.  **Catalog approval:** Decide whether a newly discovered table is
    blocked until approved. Recommended default: blocked until approved.
8.  **SQL support:** Define supported database engines and SQL dialects
    for the first release.
9.  **SDK scope:** Start with the language/framework used by the first
    customer, then publish additional SDKs.
10. **Availability target:** Define backup, recovery, and service uptime
    expectations before promising an SLA.

------------------------------------------------------------------------

## 23. Recommended first-release scope

For the first usable release, build only:

-   Private RAD AI Hub deployment.
-   Admin login.
-   Tenant and project management.
-   Project API key create/revoke.
-   One supported database engine and one connectivity model.
-   Per-project metadata discovery and catalog approval.
-   Existing RAD Text-to-SQL workflow connected to project context.
-   Read-only SQL validation and execution.
-   Stable chat API.
-   One customer backend integration example.
-   Separate project chat sessions and audit logs.
-   Basic usage/health dashboard.

Then add the connector agent, additional database engines, Python/PHP
SDKs, advanced provider routing, and enterprise isolation options.

------------------------------------------------------------------------

## 24. Definition of done

RAD AI Hub is ready for its first production customer only when all of
the following are true:

-   [ ] The platform is deployed on a private, secured hosting
    environment.
-   [ ] At least two independent projects can be configured.
-   [ ] Each project has its own database connection/connector and
    catalog.
-   [ ] Each project has its own provider/model configuration.
-   [ ] The same stable chat API works for both projects.
-   [ ] Sessions and messages are project- and user-scoped.
-   [ ] Customer applications keep their existing chat UI.
-   [ ] Project credentials are stored and rotated securely.
-   [ ] Customer databases use read-only access for the AI query path.
-   [ ] Unsafe SQL is blocked by parser/policy and database permissions.
-   [ ] Cross-project isolation tests pass.
-   [ ] Provider/model changes do not require customer code changes.
-   [ ] Catalog refresh does not require customer code changes.
-   [ ] Monitoring, backups, restore tests, and incident procedures
    exist.
-   [ ] API documentation and a working integration example are
    available.

------------------------------------------------------------------------

## 25. Final architecture recommendation

Build RAD AI Hub as a **modular multi-tenant platform with a stable
API**, not as a collection of customer-specific code branches.

The core separation should be:

-   **RAD Hub control plane:** tenants, projects, keys, provider
    settings, policies, catalog versions, sessions, and audit.
-   **RAD AI runtime:** question understanding, metadata retrieval, SQL
    planning, validation, execution, and summarization.
-   **Customer data plane:** the customer's own application, database,
    and optionally a local connector agent.
-   **Integration layer:** stable HTTP API first, then SDKs for Python,
    PHP/Laravel, and other frameworks.

The most important design rule is:

> One central RAD AI Hub deployment, many independent projects, one
> stable integration contract, and strict data isolation for every
> project.

This lets the platform owner improve the AI engine centrally while each
customer keeps its own software, database, metadata catalog, AI chat
sessions, and access rules separate.

------------------------------------------------------------------------

# Architecture Update --- Owner-Hosted RAD AI Hub and Central Connection Management

This section is a required amendment to the architecture. It clarifies
the deployment ownership and expands the dashboard from three tabs to
four.

## A. Hosting ownership and deployment boundary

RAD AI Hub is hosted and operated by the platform owner on the owner's
private hosting server. The customer does not install or host a separate
copy of the RAD AI Hub application.

``` text
                 PLATFORM OWNER'S PRIVATE SERVER
┌──────────────────────────────────────────────────────────────┐
│                       RAD AI HUB                              │
│                                                              │
│  Admin Dashboard                                             │
│  ├── Projects                                                │
│  ├── Connections & Integrations                              │
│  ├── Database & Metadata                                     │
│  └── AI & Chat Settings                                      │
│                                                              │
│  Central API · Project Manager · Chat Engine                 │
│  Metadata Engine · Provider Router · Audit & Usage           │
│  Hub Control Database · Secret Store                         │
└───────────────────────────┬──────────────────────────────────┘
                            │ HTTPS / authenticated connector
             ┌──────────────┼────────────────┐
             │              │                │
             ▼              ▼                ▼
       CUSTOMER A      CUSTOMER B       CUSTOMER C
       Own software    Own software     Own software
       Own database    Own database     Own database
       Existing chat   Existing chat    Existing chat
       Optional agent  Optional agent   Optional agent
```

The owner operates the central application, its API, control database,
metadata service, AI runtime, and dashboard. Customers retain ownership
and control of their own applications and operational databases.

Do not confuse the RAD Hub control database with customer databases: -
**Hub control database:** tenants, projects, connection references,
encrypted secret references, API credential hashes, catalogs, settings,
chat sessions, usage, and audit records. - **Customer database:** the
customer's actual ERP, college, CRM, or business records. It remains in
the customer's environment unless a separate, explicit hosting agreement
says otherwise.

The owner-hosted Hub must not imply that every customer database is
automatically reachable. Each project must have an explicitly
configured, tested connection route.

## B. Final dashboard navigation --- four main tabs

The admin dashboard must have these four main tabs:

### 1. Projects

Purpose: create and manage the software integrations that use RAD AI
Hub.

Functions: - Create a tenant/customer and one or more projects. - Set
project name, project ID, environment, description, and status. - Map a
project to its database connection, connector, catalog, AI settings, and
integration credential. - Enable, suspend, archive, or delete a
project. - View project health, last request, last catalog sync, and
usage. - Open a project detail page showing its complete configuration.

A project is the main boundary for configuration and data access. A
tenant can have multiple projects. A project may have one or more named
data sources only if the product explicitly supports multi-source
querying; for the first release, prefer one primary data source per
project.

### 2. Connections & Integrations

Purpose: centrally manage how every customer project connects to its
database and how its existing software connects to RAD AI Hub.

This tab is the central connection-management workspace. It must not be
merely a page that displays API documentation.

#### 2.1 Connection overview

Display a table with: - Connection name. - Customer/tenant. - Project. -
Database engine or integration type. - Connectivity mode. - Connection
status. - Last successful test. - Last activity. - Actions.

Statuses should include: `Not configured`, `Pending setup`, `Connected`,
`Disconnected`, `Connector offline`, `Authentication failed`, `Error`,
and `Disabled`.

Provide filters by tenant, project, connection type, and status.

#### 2.2 Database connection manager

Provide an **Add Database Connection** workflow.

Fields: - Connection display name. - Tenant and project mapping. -
Database engine (only show engines implemented and tested). -
Connectivity mode: direct private connection, customer-side connector
agent, or customer backend adapter. - Hostname and port, only for direct
connections. - Database/schema name. - Username. - Password or
credential reference. - TLS configuration and certificate options where
supported. - Read-only account confirmation. - Connection timeout. -
Optional connection notes.

Actions: - Test Connection. - Save Connection. - Edit Configuration. -
Enable / Disable. - Rotate Credentials. - Re-test. - View Connection
Diagnostics. - Revoke / Delete.

Security requirements: - Encrypt database credentials at rest using
envelope encryption or a suitable managed secret store. - Never show the
stored password again after saving. - Never send database credentials to
the browser after submission. - Do not log passwords, connection
strings, or secrets. - Use a dedicated read-only database account. -
Prefer private networking, VPN, or the connector agent over a public
database port. - Direct connection must be disabled unless the network
route, firewall, TLS, and access policy are verified. - A connection
test must perform a minimal safe connectivity/permission check, not run
arbitrary SQL.

#### 2.3 Connector manager

For customer databases that are private or behind a firewall, manage the
customer-side RAD Connector Agent from this tab.

Display: - Connector name and ID. - Tenant and project. - Agent
version. - Online/offline state. - Last heartbeat. - Registered database
connection. - Enrollment date. - Last metadata discovery. - Last task
result. - Current status and error message.

Actions: - Generate one-time enrollment token. - Copy installation
instructions. - Revoke enrollment token. - Revoke connector identity. -
Disable / Enable connector. - Request heartbeat/diagnostics. - Request
schema discovery. - Update agent version using a signed, controlled
update process.

Enrollment tokens must be short-lived and single-use. Once enrolled, the
connector receives its own revocable identity. Do not reuse the project
chat API key as the connector credential.

The agent initiates outbound TLS communication to the owner-hosted RAD
Hub. Do not require an inbound public port on the customer's database
server by default.

#### 2.4 Project API management

Provide a separate API integration section for each project.

Display: - API base URL. - API version. - Project ID. - Credential/key
ID and masked prefix. - Credential status and scopes. - Creation and
last-used timestamps. - Integration/SDK version. - Allowed backend
origins, if applicable. - Request quota and rate limits.

Actions: - Generate runtime API key. - Rotate key. - Revoke key. - Copy
base URL. - Copy integration example. - Test API authentication. - View
API request logs. - Download or open integration documentation.

Generate a credential only after the project is created. Display the
full secret once. Store only a secure verifier/hash for API key
authentication. For stronger request integrity, support key ID + HMAC
signature, timestamp, and nonce. Separate runtime credentials from admin
credentials and connector enrollment credentials.

#### 2.5 API endpoint directory

Show the stable endpoints supported by the current API version, with
method, purpose, required scope, and example request/response.

At minimum: - `GET /health` - `GET /v1/project/me` - `POST /v1/chat` -
`GET /v1/catalog/status` - `GET /v1/usage` - Session endpoints if
enabled. - Restricted connector enrollment, heartbeat, task, and result
endpoints.

Do not show internal administrative endpoints as customer runtime
endpoints. Keep API docs generated from the actual API schema/OpenAPI
definition so the documentation cannot drift from implementation.

#### 2.6 Integration setup wizard

For each project, provide a guided checklist:

1.  Project created.
2.  Database connection mode selected.
3.  Database connection saved or connector enrolled.
4.  Connection test passed.
5.  Metadata discovery completed.
6.  Catalog reviewed and activated.
7.  AI provider configured.
8.  Runtime API key created.
9.  Customer backend integration completed.
10. Test chat succeeded.

Show progress and a clear next action. Do not mark a step complete
merely because a form was saved; use actual successful test results.

### 3. Database & Metadata

Purpose: manage the catalog for each project's connected database.

Functions: - Select tenant, project, and registered connection. - Start
schema discovery. - View schemas, tables, columns, keys, and
relationships. - Edit descriptions and business synonyms. -
Approve/block tables and columns. - Mark sensitive columns and configure
masking. - Configure role-based access rules. - View catalog version and
fingerprint. - Compare new schema discovery with the active catalog. -
Review changes before activation. - Activate or roll back a catalog
version.

Only the selected project's connection may be used for discovery. A
catalog must never be reused across projects merely because two
databases have similarly named tables.

### 4. AI & Chat Settings

Purpose: centrally configure the AI behavior for each project.

Functions: - Select project and its active catalog. - Configure provider
and model. - Store provider secrets securely. - Configure system
instructions and SQL-generation prompts. - Configure query limits,
timeouts, and result limits. - Configure chat history retention and
session behavior. - Configure user identity and role mapping. -
Configure approved fallback provider if supported. - View chat sessions,
errors, usage, and audit information subject to privacy policy. -
Enable/disable AI chat for the project.

Provider/model changes must not require changes to the customer's
application as long as the stable API request and response contract is
maintained.

------------------------------------------------------------------------

## C. Central management data model additions

Add or confirm these entities in the Hub control database:

  -----------------------------------------------------------------------
  Table                               Purpose / important fields
  ----------------------------------- -----------------------------------
  `tenants`                           Customer organization

  `projects`                          Software project, tenant mapping,
                                      status

  `project_connections`               Project-to-connection mapping and
                                      primary connection

  `database_connections`              Engine, mode, host reference,
                                      database name, encrypted secret
                                      reference, status

  `connector_instances`               Agent identity, project, version,
                                      heartbeat, status

  `connector_enrollment_tokens`       Hashed one-time token, expiry,
                                      consumed/revoked status

  `api_credentials`                   Key ID, key hash, scopes, expiry,
                                      last-used, revocation

  `integration_configs`               API version, SDK compatibility,
                                      limits, allowed origins

  `catalogs`                          Project-specific versioned metadata
                                      catalog

  `catalog_tables`                    Table metadata and approval state

  `catalog_columns`                   Column metadata, access and
                                      sensitivity state

  `catalog_relationships`             Foreign-key and approved
                                      relationship graph

  `project_ai_settings`               Provider, model, encrypted secret
                                      reference, model settings

  `project_policies`                  Read-only rules, roles,
                                      table/column allowlists, limits

  `chat_sessions`                     Project/user-scoped conversations

  `chat_messages`                     Session messages

  `connection_test_logs`              Connection test outcome, safe
                                      diagnostic code, time

  `connector_task_logs`               Task ID, status, duration, bounded
                                      diagnostic

  `api_request_logs`                  Request ID, project, status,
                                      latency, time

  `usage_records`                     Provider/model and usage
                                      measurements

  `audit_logs`                        Admin and security-sensitive
                                      configuration changes
  -----------------------------------------------------------------------

Every project-owned row must be scoped to the authenticated tenant and
project. Use foreign keys and indexes. Enforce isolation in
service/repository code and database row-level security where supported.

## D. Central connection setup flow

``` mermaid
flowchart TD
    A["Admin signs into RAD AI Hub"] --> B["Create tenant and project"]
    B --> C["Open Connections & Integrations"]
    C --> D{"Choose database route"}
    D -->|"Private network available"| E["Configure direct private DB connection"]
    D -->|"DB behind firewall / local server"| F["Enroll customer-side connector"]
    D -->|"Customer backend adapter"| G["Register secure adapter"]
    E --> H["Run safe connection test"]
    F --> H
    G --> H
    H --> I{"Test passed?"}
    I -->|"No"| J["Show safe diagnostic and fix configuration"]
    J --> H
    I -->|"Yes"| K["Open Database & Metadata"]
    K --> L["Discover and review schema"]
    L --> M["Activate project catalog"]
    M --> N["Open AI & Chat Settings"]
    N --> O["Configure provider, model and policy"]
    O --> P["Generate project runtime API credential"]
    P --> Q["Customer integrates backend once"]
    Q --> R["Run test chat"]
    R --> S["Monitor status and usage centrally"]
```

## E. Runtime flow after setup

``` mermaid
sequenceDiagram
    participant User as Customer's end user
    participant App as Customer application backend
    participant Hub as Owner-hosted RAD AI Hub
    participant Catalog as Project catalog
    participant Model as Configured AI provider
    participant Route as Configured DB route
    participant DB as Customer database

    User->>App: Ask question in existing chat
    App->>Hub: POST /v1/chat with project credential and trusted user identity
    Hub->>Hub: Authenticate and resolve project
    Hub->>Hub: Check user, role, quota and session
    Hub->>Catalog: Load this project's active catalog and permissions
    Catalog-->>Hub: Approved metadata only
    Hub->>Model: Generate query plan / candidate SQL
    Model-->>Hub: Candidate SQL
    Hub->>Hub: Parse and validate read-only SQL
    Hub->>Route: Send approved, bounded query task
    Route->>DB: Execute using read-only account
    DB-->>Route: Bounded result
    Route-->>Hub: Return result
    Hub->>Model: Summarize bounded result if configured
    Model-->>Hub: Answer
    Hub->>Hub: Save scoped session and audit data
    Hub-->>App: Stable structured API response
    App-->>User: Render in existing chat UI
```

## F. Important operational distinction

The Connections & Integrations tab is where the owner configures and
monitors the integration, but it does not bypass customer-side network
boundaries.

-   If the customer database is reachable over an approved private
    route, RAD Hub can connect using the saved encrypted connection
    reference.
-   If it is on a private LAN or behind a firewall, the customer must
    run the connector agent or provide a secure backend adapter.
-   If the customer changes its database password, host, or network
    policy, the owner updates the connection configuration or connector
    setup in the RAD Hub dashboard. The customer may need to update its
    local agent configuration if the change is local to its environment.
-   The customer application's chat integration remains unchanged for
    normal provider/model changes, catalog refreshes, and supported
    connection changes.
-   A changed API contract, new authentication requirement, or new
    customer-side connector capability may require an SDK/agent update.
    Keep those changes versioned and backward-compatible where possible.

## G. Revised first-release acceptance criteria

The first release must demonstrate the following:

1.  RAD AI Hub is deployed only on the platform owner's private hosting
    server.
2.  The owner can create at least two separate customer projects.
3.  Each project can be mapped to its own database connection or
    connector.
4.  The owner can create, test, edit, disable, and revoke connections
    from the Connections & Integrations tab.
5.  The owner can create, rotate, and revoke project API credentials
    from the same tab.
6.  The owner can view connector heartbeat and connection diagnostics.
7.  Each project has a separate catalog and catalog version.
8.  Each project has separate AI provider/model settings and chat
    sessions.
9.  Two existing customer applications can call the same stable chat
    API.
10. A request authenticated for one project cannot access another
    project's catalog, connection, session, or query result.
11. Customer database access is read-only and bounded.
12. Provider/model configuration and metadata refresh can be changed
    centrally without modifying customer application code.
13. The dashboard shows actual connection and integration test results,
    not just saved configuration.
14. Backup, restore, credential rotation, audit, and tenant-isolation
    tests pass.

## H. Final navigation and product definition

The final product is:

**RAD AI Hub --- Owner-Hosted Multi-Project AI Management Platform**

Its four primary dashboard tabs are:

1.  **Projects** --- create and manage customer software projects.
2.  **Connections & Integrations** --- centrally manage database
    connections, connector agents, API credentials, endpoints, and
    integration status.
3.  **Database & Metadata** --- discover, review, version, and control
    each project's independent catalog.
4.  **AI & Chat Settings** --- manage AI providers, models, prompts,
    chat policies, sessions, and usage.

The owner operates one central RAD AI Hub deployment on their own
private hosting server. Each customer keeps its own software and
operational database. The customer integrates the stable RAD API once,
while the owner manages supported connections and AI configuration from
the central dashboard.
