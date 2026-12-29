# rad-sdb: Projects and Integration Plan (v3)

**Status:** Architecture reviewed and improved\
**Purpose:** Manage external software integrations from inside
`rad-sdb`. Each external software keeps its own chat UI and backend. Its
backend calls the RAD API. RAD resolves the project from the API key and
uses that project's database source, active metadata snapshot, allowed
tables, AI configuration, and access policy.

**Target request flow:**

``` text
Their chat UI
    -> Their application backend
        -> RAD API (project API key + trusted user identity)
            -> Resolve project from key
                -> Project database source + active metadata snapshot
                -> Project AI configuration
                -> Project permissions and SQL validator
            -> Answer
        -> Their backend
    -> Their chat UI
```

------------------------------------------------------------------------

## 1. Review summary

The v2 plan has the correct overall architecture. It should be
implemented as an integration layer around the existing RAD-SDB engine,
not as a second Text-to-SQL implementation.

This v3 keeps the original product direction and adds the production
requirements that were missing or underspecified:

-   Project-level tenant and resource isolation.
-   Trusted end-user identity and optional user-level authorization.
-   Explicit binding between a project, source, active metadata
    snapshot, and AI configuration.
-   Server-side allowed-table enforcement in the SQL validator.
-   Safe API key creation, rotation, revocation, and scopes.
-   Clear separation of project API credentials and admin
    authentication.
-   Project-scoped sessions, memory, cache, logs, and usage.
-   Streaming and non-streaming API behavior.
-   Safe project archive/deletion lifecycle.
-   More complete tests and acceptance criteria.
-   A coding-agent workflow that inspects the current repository and
    waits for approval before modifying code.

## 2. Product goal

Manage every external software integration from the RAD-SDB admin
interface:

-   Which external software/project is connected.
-   Which existing database source it uses.
-   Which metadata snapshot/catalog is active.
-   Which tables and columns the AI is allowed to query.
-   Which AI provider/model and provider credential it uses.
-   Which project API key authenticates requests.
-   How requests, errors, usage, and connection status are monitored.

The external software: - Keeps its own chat UI. - Keeps its own
application backend. - Keeps its own operational database. - Stores the
RAD project API key only in its server-side secret configuration. -
Sends chat requests to RAD-SDB through the stable API.

RAD-SDB: - Runs on the RAD owner's hosting server. - Resolves the
project using the authenticated API key. - Uses only that project's
configured source, snapshot, permissions, and AI configuration. -
Returns the answer in a documented response format.

**Important:** RAD-SDB's own control database stores project
configuration and integration metadata. It does not replace or take
ownership of the external software's operational database.

------------------------------------------------------------------------

## 3. Rules for the coding agent

These are mandatory implementation rules.

1.  Read the complete relevant codebase before changing anything.
2.  Identify the existing framework, application structure, database
    schema, routes, authentication, source management, metadata scans,
    snapshots, ask workflow, SQL validator, AI providers, SDK, and MCP
    integration.
3.  Produce a repository audit:
    -   What already exists.
    -   Where it exists (file paths and symbols).
    -   What can be reused directly.
    -   What needs a small extension.
    -   What is genuinely missing.
    -   Any compatibility or migration risks.
4.  Present the proposed implementation plan, affected files, migration
    plan, API contract, test plan, and risks.
5.  **Stop and wait for explicit user approval before editing files,
    creating migrations, or running destructive commands.**
6.  Reuse existing sources, scans, snapshots, ask workflow, read-only
    validator, providers, and authentication. Extend them; do not
    rewrite them.
7.  Do not break existing tabs, routes, SDK, MCP, or current single-user
    workflows.
8.  Keep existing behavior as the default when no project integration is
    being used.
9.  Do not add duplicate source, metadata, provider, or SQL execution
    systems if existing services can be reused.
10. Use migrations and backward-compatible changes. Do not reset,
    truncate, or replace existing user data.
11. Never log API keys, provider secrets, database passwords, or
    unrestricted query results.
12. Run existing tests and new regression tests before reporting
    completion.
13. If a required existing component cannot safely support project
    scoping, explain the gap and propose the smallest compatible
    extension before implementation.

### Required first response from the coding agent

Before coding, the agent must report:

-   Repository architecture and stack.
-   Existing relevant components and their paths.
-   Reusable services and extension points.
-   Proposed database changes.
-   Proposed routes and API contract.
-   UI changes.
-   Security and isolation strategy.
-   Test plan.
-   Risks and unresolved questions.

Then it must ask for approval and wait.

------------------------------------------------------------------------

## 4. Dashboard design

Add two main tabs without removing or renaming existing RAD-SDB tabs:

1.  **Projects**
2.  **Integration**

Keep existing database/source, metadata, AI provider, and other tabs
intact. Reuse existing management screens where possible.

### Tab 1: Projects

The Projects tab is the central place to manage each external software
integration.

#### 4.1 Project list

Show: - Project name. - Project ID (short display form). - Connected
database/source. - Active metadata snapshot/catalog. - AI provider and
model. - API key status (active, revoked, expired, not created). - Last
request time. - Project status (active, paused, archived). - Actions:
open, edit, pause/resume, archive.

Do not display full API keys, provider keys, database passwords, or
sensitive result data in the list.

Provide search and filters by project status, source, AI provider, and
key status.

#### 4.2 Add project wizard

**Step 1 --- Details** - Project name (required). - Description
(optional). - Optional external customer/application reference. -
Project status (active by default after setup is complete).

Generate an immutable project ID on the server. Do not let the browser
choose the authoritative project ID.

**Step 2 --- Database source** - Choose an existing RAD-SDB database
source, or create a new source using the existing source-management
workflow. - Test the connection. - Confirm which source belongs to this
project. - Do not duplicate database connection management if RAD-SDB
already has it.

A source may be reused by multiple projects only if the owner explicitly
chooses that and understands the shared underlying database. Project
permissions and metadata catalogs must still remain independently
scoped.

**Step 3 --- Metadata** - Run or reuse the existing schema scan. -
Associate the scan/snapshot with this project. - Display catalog tables,
columns, keys, and relationships. - Choose allowed tables. - Configure
allowed columns and sensitive-column exclusions where supported. -
Review and activate the project catalog. - Support rescan and catalog
version changes later.

Do not assume that a newly scanned snapshot is active until it is
successfully created and approved. Preserve the previous active snapshot
until the new one is ready.

**Step 4 --- AI model** - Select provider. - Select model. - Configure
provider credential or select an existing securely stored credential. -
Test provider connectivity. - Allow project-specific configuration. - If
project configuration is not set, inherit the global RAD-SDB default
setting.

Define inheritance explicitly: - `inherit_global = true`: use the
current global provider/model configuration. - `inherit_global = false`:
use this project's own provider/model configuration.

If a project inherits global settings, changing the global default may
affect that project. Show this clearly in the UI. Never silently copy a
global secret into every project record.

**Step 5 --- API key** - Generate a project runtime API key. - Show the
full secret only once. - Store only a secure hash/verifier and
non-secret prefix/key ID. - Show copy instructions and server-side
integration examples. - Support rotation, revocation, expiry, and
scopes.

A project should not be marked integration-ready until its required
source, active catalog, AI configuration, and runtime credential are
valid.

#### 4.3 Project detail page

Provide sections or sub-tabs for: - Overview. - Database source. -
Metadata catalog. - AI model. - API keys. - Access policy. - Recent
requests and usage. - Test chat.

Actions: - Edit configuration. - Test database connection. - Refresh
metadata. - Test AI provider. - Test a question using the project's
actual source and active catalog. - Generate/rotate/revoke API key. -
Pause/resume project. - Archive project. - Permanently delete project
through a separate confirmed operation.

The test chat must show safe diagnostic information. Do not expose
provider secrets, database credentials, or unrestricted internal
prompts.

#### 4.4 Project lifecycle

Use explicit states: - `draft` - `active` - `paused` - `archived` -
`deletion_pending` - `deleted`

Rules: - Paused projects reject new runtime chat requests. - Archived
projects reject runtime requests and are hidden from normal active
lists. - Archiving does not delete the external database or its
records. - Project deletion must never issue DROP, DELETE, TRUNCATE, or
other destructive operations against the external database. - Permanent
deletion removes or anonymizes RAD-owned records according to the
documented retention policy. - Revoke all project runtime keys and
connector credentials when a project is archived or deleted. - Keep a
minimal audit record of the administrative action where legally and
operationally appropriate.

### Tab 2: Integration

The Integration tab helps the owner and customer developer connect an
existing application to RAD-SDB.

#### 4.5 Project selector and API information

-   Select a project.
-   Show the RAD API base URL.
-   Show API version.
-   Show the project's short ID and credential status.
-   Show whether the project is ready for integration.
-   Show required setup steps if it is not ready.

Example base URL:

``` text
https://your-rad-domain.example
```

Example endpoint:

``` text
POST https://your-rad-domain.example/v1/chat/completions
```

The domain above is a placeholder and must be replaced with the actual
deployed RAD-SDB domain.

#### 4.6 Copyable examples

Provide tested examples for: - cURL. - Python server-side. - JavaScript
server-side (Node.js). - PHP/Laravel server-side.

All examples must: - Read the API key from environment variables or a
secret manager. - Call RAD from the external application's backend. -
Include a trusted end-user identity/token if user-level authorization is
enabled. - Handle non-2xx errors. - Handle timeouts. - Handle streaming
correctly when enabled. - Never put a permanent project key in browser
JavaScript, HTML, or a mobile app bundle.

#### 4.7 Test through the public API

Provide a safe test action that calls the actual deployed chat API using
the selected project's credentials.

Display: - Authentication result. - Project resolution result. - Catalog
readiness. - AI provider readiness. - Connector/source readiness. -
Request duration. - Stable error code if it fails.

Do not display raw database rows, credentials, raw provider errors, or
internal stack traces in this diagnostic view.

#### 4.8 Recent requests

Show: - Time. - Project. - Request ID. - Status. - Duration. -
Streaming/non-streaming mode. - Provider/model identifier
(non-secret). - Token/usage information if available. - Stable error
code if failed.

Do not show: - API key or secret. - Database password or connection
string. - Raw query result rows. - Sensitive user data. - Full prompts
by default.

Detailed diagnostics, if required, must be restricted to authorized
administrators and follow the data-retention policy.

------------------------------------------------------------------------

## 5. Backend data model

First inspect existing database/source/catalog/provider tables. Reuse
them where possible. The following is a logical model, not an
instruction to duplicate existing tables.

### 5.1 `projects`

Suggested fields:

  ---------------------------------------------------------------------------
  Field                               Purpose
  ----------------------------------- ---------------------------------------
  `id`                                Immutable project ID (UUID/ULID or
                                      existing ID convention)

  `name`                              Project display name

  `description`                       Optional description

  `source_id`                         Reference to existing database source

  `active_snapshot_id`                Reference to the project's active
                                      metadata snapshot

  `ai_config_id`                      Reference to project-specific AI
                                      config, nullable when inheriting global

  `inherit_global_ai`                 Whether global provider/model defaults
                                      are used

  `allowed_tables`                    Prefer normalized policy relation or
                                      validated JSON representation

  `status`                            draft/active/paused/archived/deletion
                                      state

  `created_at`                        Creation timestamp

  `updated_at`                        Update timestamp

  `archived_at`                       Optional archive timestamp
  ---------------------------------------------------------------------------

Important: - `source_id` must reference a valid existing source. -
`active_snapshot_id` must belong to the same project's configured
source. - Do not rely on a caller-provided source ID. - If the existing
metadata snapshot model cannot be project-owned, introduce a
project-to-snapshot mapping rather than copying all metadata
unnecessarily. - `allowed_tables` must be validated against the active
snapshot. A normalized project-table permission table is preferable if
the application needs table-level and column-level rules, history, or
approval metadata.

### 5.2 `api_keys`

Suggested fields:

  Field            Purpose
  ---------------- -----------------------------------------------
  `id`             Credential ID
  `project_id`     Owning project
  `key_hash`       Secure verifier/hash; never store the raw key
  `prefix`         Non-secret display prefix
  `scopes`         Allowed operations, e.g. chat
  `expires_at`     Optional expiry
  `revoked_at`     Revocation timestamp
  `last_used_at`   Last successful use
  `created_at`     Creation timestamp
  `created_by`     Admin who created the key

Generate keys using cryptographically secure randomness. Use a
high-entropy secret. If using a password-hashing algorithm, choose one
appropriate for high-entropy API tokens; alternatively use a keyed
hash/HMAC verifier with a server-side secret stored outside the
database. Compare verifiers safely.

Do not store a reversible plaintext API key. Do not log it. Display it
once at creation.

### 5.3 Optional supporting tables

Use only if the equivalent functionality does not already exist:

-   `project_table_permissions`
-   `project_column_permissions`
-   `project_user_policies`
-   `project_ai_configs`
-   `project_members` or trusted external-user mappings
-   `project_request_logs`
-   `project_usage`
-   `project_audit_logs`
-   `project_session_mappings`

Prefer reusing existing provider configuration, source records, scan
records, snapshot records, chat history, and audit infrastructure.

### 5.4 Foreign-key and ownership constraints

-   A project source must reference an existing source.
-   A project active snapshot must reference a snapshot from that
    project's selected source.
-   A project AI config must belong to that project, unless it
    explicitly inherits global settings.
-   An API key must belong to exactly one project.
-   A session must belong to exactly one project and external user
    identity.
-   All project-scoped queries must enforce project ownership
    server-side.

------------------------------------------------------------------------

## 6. API authentication and project resolution

### 6.1 Core rule

The API key decides the project.

For every request: 1. Read the bearer credential from the Authorization
header. 2. Find and validate the matching active credential. 3. Check
expiry, revocation, scope, and rate limit. 4. Resolve the project from
the credential's database record. 5. Verify that the project is active.
6. Load the source, active snapshot, AI config, and access policy from
that project. 7. Ignore any caller-supplied `project_id`, `source_id`,
`snapshot_id`, provider override, or table allowlist as an authority.

A caller may include a display hint, but it must never override the
project configuration resolved from the credential.

### 6.2 Credential scope

Project runtime keys: - May call the public chat endpoint. - May call
explicitly permitted read-only runtime endpoints such as project health
or catalog status if needed. - Must not access admin routes. - Must not
create projects. - Must not change database connections. - Must not
modify metadata permissions. - Must not change provider/model
settings. - Must not rotate or revoke keys.

Admin routes must continue to use the existing RAD-SDB admin
authentication and authorization.

Connector credentials, if present, must be separate from project chat
API keys.

### 6.3 User identity

The project key identifies the project, not necessarily the end user.

For user-level permissions, the customer's backend must provide a
trusted identity: - A signed short-lived token issued by the customer's
backend and validated by RAD-SDB; or - A server-to-server identity
assertion protected by a signature/HMAC and replay protection; or - A
configured mapping from a trusted external user ID to a RAD project
policy.

Do not trust an arbitrary `role` or `user_id` supplied directly by an
untrusted browser. The customer's backend is responsible for
authenticating its user and passing a trusted identity.

If the customer deliberately chooses project-wide shared access,
document that it is a shared-access mode with the same project-level
permissions for every caller. Do not make this the only supported model.

### 6.4 Rate limiting

Apply rate limits by: - API key. - Project. - Optionally external
user. - Global service capacity.

Return HTTP `429` with a stable error code and `Retry-After` where
appropriate.

------------------------------------------------------------------------

## 7. Chat API

### 7.1 Endpoint

``` http
POST /v1/chat/completions
Authorization: Bearer <PROJECT_API_KEY>
Content-Type: application/json
```

The endpoint should be OpenAI-compatible where practical. Document the
supported subset rather than claiming full OpenAI API compatibility if
features are not implemented.

### 7.2 Non-streaming request example

``` json
{
  "model": "rad-project",
  "messages": [
    {
      "role": "user",
      "content": "Show total sales this month"
    }
  ],
  "stream": false,
  "user": "external-user-123"
}
```

Notes: - The `model` field may be accepted as a compatibility alias, but
it must not override the project's configured AI provider/model. - The
`user` field must only be trusted if the configured authentication
method verifies it. Otherwise ignore it or reject it according to the
API contract. - Do not accept caller-provided SQL, source IDs, snapshot
IDs, or permission overrides.

### 7.3 Non-streaming response example

``` json
{
  "id": "chatcmpl_rad_123",
  "object": "chat.completion",
  "created": 1798560000,
  "model": "rad-project",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Total sales this month are ..."
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0
  }
}
```

Only report token counts when the provider or RAD runtime can measure
them. Do not invent usage numbers.

### 7.4 Streaming

When `stream: true`: - Return `Content-Type: text/event-stream`. - Send
OpenAI-style `data: {...}` chunks. - Send a final finish chunk. - End
with `data: [DONE]`. - Handle disconnect/cancellation. - Apply a maximum
stream duration. - Do not leak SQL, internal prompts, provider secrets,
or sensitive intermediate reasoning. - Ensure errors occurring before
stream headers use normal HTTP error responses. Errors after streaming
begins must use the documented safe stream error format. - Do not claim
true token-by-token streaming if the existing ask workflow only produces
a complete answer at the end. In that case, either implement genuine
streaming through compatible stages or document the supported behavior
accurately.

### 7.5 API versioning

Keep the endpoint contract stable. If a breaking request or response
change is needed, create a new version rather than silently changing
existing customer integrations.

### 7.6 Stable error format

Use predictable HTTP statuses and machine-readable error codes, for
example:

  HTTP   Code                        Meaning
  ------ --------------------------- -----------------------------------------
  401    `INVALID_API_KEY`           Invalid, expired, or revoked credential
  403    `PROJECT_PAUSED`            Project does not accept requests
  403    `USER_NOT_AUTHORIZED`       User policy denies the request
  404    `SESSION_NOT_FOUND`         Session missing or inaccessible
  409    `CATALOG_NOT_READY`         No active usable catalog
  429    `RATE_LIMITED`              Key/project limit exceeded
  422    `QUERY_REJECTED`            Query failed safety policy
  503    `SOURCE_UNAVAILABLE`        Database/connector unavailable
  503    `AI_PROVIDER_UNAVAILABLE`   Provider unavailable
  500    `INTERNAL_ERROR`            Unexpected safe generic failure

Never return stack traces, credentials, raw database errors, or internal
secret configuration.

------------------------------------------------------------------------

## 8. Existing ask workflow integration

The API endpoint must call the existing RAD-SDB ask workflow.

Do not build a second independent Text-to-SQL pipeline.

The request should provide a trusted project context to the existing
workflow:

``` text
Authenticated API key
    -> Resolved project
        -> Project source
        -> Project active snapshot
        -> Project allowed tables/columns
        -> Project AI provider/model
        -> Project user policy
        -> Project session context
            -> Existing ask workflow
                -> Existing question understanding
                -> Existing metadata retrieval
                -> Existing SQL generation
                -> Existing SQL validator
                -> Existing read-only execution
                -> Existing summary
```

Extend existing services to accept a project context where needed. Avoid
global mutable state for the current project. Project context must be
passed explicitly through the request lifecycle.

### 8.1 Source and snapshot binding

Before running the ask workflow: - Resolve source from the project
record. - Resolve the project's active snapshot. - Confirm the snapshot
belongs to the configured source. - Confirm snapshot status is
active/usable. - Retrieve metadata only from that snapshot. - Reject the
request if the project has no valid source or active snapshot.

Do not let the request body choose another source or snapshot.

### 8.2 AI configuration binding

-   Load project AI config when project-specific mode is active.
-   Otherwise resolve the current global default through the existing
    provider settings.
-   Keep provider credentials encrypted at rest.
-   Never return credentials in API responses.
-   Do not allow the caller to select a provider/model by sending a
    different model string.

### 8.3 Allowed tables and columns

Allowed tables must be enforced in the SQL validator, not only in the
prompt.

The validator must: - Parse SQL using the correct database dialect. -
Identify every referenced table, including aliases, joins, CTEs, and
nested queries. - Resolve identifiers against the project's active
snapshot. - Reject tables outside the project's allowlist. - Enforce
column permissions and sensitive-column rules where configured. - Reject
unauthorized schemas and functions. - Reject multiple statements and
write/DDL operations. - Apply the existing read-only policy. - Avoid
treating string literals or aliases as table identifiers. - Fail closed
if parsing or authorization is uncertain.

The database account must also be read-only. Application validation and
database permissions are complementary safeguards.

### 8.4 Prompt injection and untrusted data

Database content, user messages, metadata descriptions, and retrieved
values are untrusted input. They must not override the system policy,
table permissions, or SQL validator. Authorization must remain
deterministic and outside the model's control.

------------------------------------------------------------------------

## 9. Isolation requirements

Project isolation must cover more than database connections.

### 9.1 Required project-scoped resources

-   Source selection.
-   Active metadata snapshot.
-   Table and column allowlists.
-   AI provider/model configuration.
-   Provider secret references.
-   Chat sessions.
-   Chat messages.
-   Conversation memory.
-   Metadata retrieval cache.
-   Query/result cache.
-   Rate-limit counters.
-   Usage records.
-   Request and audit logs.
-   Temporary files and exports, if any.

### 9.2 Session isolation

A session must be bound to: - Project ID. - External user identity,
where user-level isolation is enabled. - Session ID. - Applicable
catalog/policy context.

Every follow-up must validate that the session belongs to the current
authenticated project and user policy. A session ID is not an
authorization token.

### 9.3 Cache isolation

Include project ID and relevant catalog/config version in cache keys.
For user-sensitive data, also include user identity and authorization
context. Never share a result cache between projects just because the
natural-language question is identical.

### 9.4 Memory isolation

Conversation memory must be project-scoped and user-scoped where
applicable. Never retrieve one project's messages or memory for another
project. Never let a shared global conversation memory contain
customer-specific query results.

### 9.5 Logs

Every request must have a request ID. Logs must be project-scoped and
must avoid secrets and sensitive result payloads. Access to detailed
diagnostics must be admin-authorized and audited.

------------------------------------------------------------------------

## 10. Security

### 10.1 API keys

-   Generate cryptographically secure high-entropy keys.
-   Show the raw key only once.
-   Store only a secure hash/verifier and non-secret prefix.
-   Support expiry, revocation, rotation, and scopes.
-   Rate-limit per key and project.
-   Never expose a project key in frontend code.
-   Never log the Authorization header.
-   Use HTTPS for non-localhost deployments.

### 10.2 Database and AI secrets

-   Encrypt database passwords and AI provider keys at rest.
-   Prefer a secret manager or envelope encryption with a key-encryption
    key kept outside the application database.
-   Never return secret values after saving.
-   Mask secrets in the dashboard.
-   Restrict secret access to the minimum service that needs it.
-   Audit secret creation, replacement, and deletion.
-   Avoid storing raw connection strings containing passwords.

### 10.3 Admin security

-   Keep existing RAD admin authentication.
-   Require authenticated admin access for project, source, provider,
    key, and policy management.
-   Enforce admin roles/permissions for sensitive actions.
-   Protect state-changing admin operations against CSRF where
    cookie-based sessions are used.
-   Require HTTPS outside localhost.
-   Do not expose admin routes through project runtime keys.

### 10.4 External database

-   Use a dedicated read-only database user.
-   Prefer private networking/VPN or a customer-side outbound connector
    when the database is not safely reachable.
-   Do not expose database ports publicly just to simplify integration.
-   Enforce query timeout, row limits, response-size limits, and
    concurrency limits.
-   Never execute write queries through the AI chat endpoint.

### 10.5 Browser and CORS

The supported integration is backend-to-backend. CORS is not a
substitute for API authentication. Do not put permanent project keys in
browser code. If a future browser-facing flow is required, issue
short-lived restricted tokens from the customer's backend.

------------------------------------------------------------------------

## 11. Project deletion and external data safety

Deleting a RAD project must never delete or modify the external
operational database.

Recommended behavior: 1. Admin chooses Archive or Delete. 2. Show the
project name and linked source. 3. Explain that the external database
will not be touched. 4. Revoke project runtime keys and connector
identities. 5. Disable new chat requests. 6. Preserve the audit record.
7. Apply configured retention/deletion rules to RAD-owned sessions,
messages, metadata copies, logs, and cached data. 8. Allow permanent
removal only after confirmation and any required retention period.

Deleting a project must not automatically delete a source if that source
is shared by another project. Check source references before any
source-management operation.

------------------------------------------------------------------------

## 12. Build order

The v2 order is reasonable, but a few prerequisites should be added to
reduce rework.

### Phase 0 --- Repository audit and approval

1.  Inspect current codebase.
2.  Map existing source, metadata, snapshot, ask, validator, provider,
    authentication, SDK, and MCP implementations.
3.  Identify minimal extension points.
4.  Present affected files, migrations, API contract, security plan, and
    tests.
5.  Wait for approval.

### Phase 1 --- Project foundation

1.  Add project migration using existing schema conventions.
2.  Add project model/repository/service.
3.  Add source and active snapshot binding.
4.  Add project lifecycle states.
5.  Add project-scoped configuration resolution.
6.  Add unit tests and migration rollback tests.

### Phase 2 --- Projects UI

1.  Add Projects tab without breaking existing tabs.
2.  Add project list and detail page.
3.  Add project wizard: details, source, metadata, AI model, API key.
4.  Reuse existing database source and metadata screens/services.
5.  Add test connection, scan, provider test, and test question.
6.  Add pause/archive lifecycle actions.

### Phase 3 --- API keys and authentication

1.  Add key generation and one-time display.
2.  Store only a secure verifier/hash and prefix.
3.  Add expiry, rotation, revocation, and scopes.
4.  Add runtime-key authentication middleware.
5.  Resolve project only from the authenticated key.
6.  Add per-key and per-project rate limits.
7.  Verify project keys cannot access admin routes.

### Phase 4 --- Project-aware ask workflow and API

1.  Add stable project context to the existing ask workflow.
2.  Bind source, active snapshot, AI config, allowed tables, and user
    policy.
3.  Enforce allowed tables/columns in the SQL validator.
4.  Add `POST /v1/chat/completions`.
5.  Add non-streaming response.
6.  Add SSE streaming if supported by the existing workflow
    architecture.
7.  Add stable errors and request IDs.
8.  Add session ownership and project-scoped history/memory/cache.

### Phase 5 --- Integration UI

1.  Add Integration tab.
2.  Add project selector and base URL.
3.  Add tested cURL, Python, server-side JavaScript, and PHP examples.
4.  Add public API test.
5.  Add safe recent request logs.
6.  Add copy buttons and documentation links.
7.  Verify examples against the actual running API.

### Phase 6 --- Security and regression tests

1.  Test two projects with different sources and AI configurations.
2.  Test cross-project isolation.
3.  Test blocked tables and columns.
4.  Test revoked/expired keys.
5.  Test read-only SQL policy.
6.  Test session, memory, cache, and log isolation.
7.  Test streaming disconnects and timeouts.
8.  Run all old tests, SDK tests, and MCP tests.
9.  Verify old single-project RAD-SDB behavior remains unchanged.

### Phase 7 --- Documentation and release

1.  Document admin setup.
2.  Document project onboarding.
3.  Document API contract and error codes.
4.  Document key rotation and revocation.
5.  Document customer backend integration.
6.  Document security and data-retention behavior.
7.  Provide a sample customer application.
8.  Provide migration and rollback instructions.

------------------------------------------------------------------------

## 13. Testing requirements

### 13.1 Multi-project tests

-   Two projects can use different database sources.
-   Two projects can use different AI providers/models.
-   Each project retrieves its own metadata snapshot.
-   Each project can have a different allowed-table policy.
-   A global provider change affects only projects configured to inherit
    the global default.
-   Project-specific provider settings remain independent.

### 13.2 Authentication tests

-   Valid project key succeeds.
-   Invalid key is rejected.
-   Expired key is rejected.
-   Revoked key is rejected immediately after revocation takes effect.
-   Paused project key cannot run chat.
-   Project key cannot call admin routes.
-   Key scope is enforced.
-   Rate limits are enforced per key/project.
-   Caller-supplied project/source/snapshot values cannot override the
    authenticated project context.

### 13.3 Isolation tests

-   Project A cannot load Project B's source.
-   Project A cannot load Project B's snapshot.
-   Project A cannot query Project B's allowed tables.
-   Project A cannot load Project B's session.
-   Project A cannot access Project B's memory.
-   Project A cannot hit Project B's cached result.
-   Project A cannot read Project B's request logs or usage.
-   A user cannot reuse another user's session where user-level
    isolation is enabled.

### 13.4 SQL safety tests

-   Write statements are rejected.
-   DDL statements are rejected.
-   Multi-statement SQL is rejected.
-   Blocked tables are rejected.
-   Blocked columns are rejected.
-   Unauthorized schemas are rejected.
-   CTEs, joins, aliases, and nested queries are correctly inspected.
-   Parser errors fail closed.
-   Query timeout and row limits work.
-   Database credentials cannot write even if validator behavior
    regresses.

### 13.5 Compatibility tests

-   Existing tabs and routes still work.
-   Existing database source management still works.
-   Existing metadata scans and snapshots still work.
-   Existing ask workflow still works.
-   Existing SQL validator tests pass.
-   Existing provider tests pass.
-   Existing SDK behavior remains compatible.
-   Existing MCP integration remains compatible.
-   Existing single-project workflows remain unchanged.

------------------------------------------------------------------------

## 14. Definition of done

-   [ ] Coding agent completed repository audit and waited for approval
    before implementation.
-   [ ] Two projects with different database sources work
    simultaneously.
-   [ ] Each project uses its own active metadata snapshot.
-   [ ] Each project can use a different AI model/provider.
-   [ ] Global AI defaults are inherited only when explicitly
    configured.
-   [ ] Project API key resolves the project; caller-supplied
    project/source IDs cannot override it.
-   [ ] Project A cannot read Project B's source, catalog, chat, memory,
    cache, logs, or usage.
-   [ ] Blocked tables and columns cannot be queried.
-   [ ] Revoked and expired keys are rejected.
-   [ ] Project keys cannot access admin routes.
-   [ ] User identity and role are trusted and enforced when user-level
    access is enabled.
-   [ ] Write and DDL queries are blocked by validator and database
    permissions.
-   [ ] Project deletion never modifies the external database.
-   [ ] Changing a project's source configuration, active catalog, or AI
    model does not require customer application code changes when the
    public API contract remains unchanged.
-   [ ] Streaming and non-streaming behavior are tested and documented
    accurately.
-   [ ] Existing RAD-SDB tests pass.
-   [ ] SDK and MCP compatibility tests pass.
-   [ ] API documentation and working examples are available.

------------------------------------------------------------------------

## 15. Final recommendation

Proceed with this architecture, subject to the repository audit.

The strongest part of the v2 plan is its reuse strategy: existing
RAD-SDB sources, scans, snapshots, ask workflow, SQL validator,
providers, and authentication should remain the core engine. Projects
and Integration should act as a controlled configuration and API layer
around those existing capabilities.

The most important correction is that an API key identifies a project,
but user-level permissions must still be enforced when the customer
requires different access for admins, managers, staff, or other users.

**Final principle:**

> One RAD-SDB deployment, multiple independently configured projects,
> one stable chat API, existing RAD engine reused, and strict
> project/user isolation.
