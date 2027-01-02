# RAD-SDB Database Connection Guide

RAD-SDB supports **strictly 7 database providers** in **read-only mode** with **separate local metadata storage** (`UDB_STORAGE_MODE=separate`).

> **Zero writes to customer source databases:** RAD-SDB stores all internal metadata (`workspaces`, `sources`, `snapshots`, `columns`, `constraints`, `indexes`, `projects`, `API keys`, `audit logs`) inside its own local metadata database (default: `.udb/metadata.db` and `.udb/control.db`). No `_udb_*` tables are ever created in your connected database.

---

## 1. Supported Database Providers (Allowlist)

| Provider ID | Name | Category | Driver | Install Extra | Metadata Storage | Read-Only Enforcement |
|---|---|---|---|---|---|---|
| `mysql` | MySQL | Relational SQL | `pymysql` | Included | Local `.udb/metadata.db` | `SET SESSION TRANSACTION READ ONLY` + SQLGlot AST guard |
| `mariadb` | MariaDB (10.4–11.x) | Relational SQL | `pymysql` | Included | Local `.udb/metadata.db` | `SET SESSION TRANSACTION READ ONLY` + `max_statement_time` + AST guard |
| `mongodb` | MongoDB (5.0–8.x) | Document DB | `pymongo` (native, NOT SQLAlchemy) | `rad-sdb[mongodb]` | Local `.udb/metadata.db` | Read-only Mongo guard (`find`, `count_documents`, `distinct`, safe `aggregate`) |
| `mssql` | Microsoft SQL Server | Relational SQL | `pyodbc` + OS ODBC Driver 17/18 | `rad-sdb[mssql]` | Local `.udb/metadata.db` | SQLGlot T-SQL AST guard + `db_datareader` recommended |
| `databricks` | Databricks SQL | Cloud Warehouse | `databricks-sql-connector` | `rad-sdb[databricks]` | Local `.udb/metadata.db` | SQLGlot Databricks AST guard + Unity Catalog `SELECT` grant |
| `snowflake` | Snowflake | Cloud Warehouse | `snowflake-connector-python` | `rad-sdb[snowflake]` | Local `.udb/metadata.db` | SQLGlot Snowflake AST guard + read-only role |
| `custom` | Custom DB | Custom DB | Installed SQLAlchemy dialect driver | Varies by dialect | Local `.udb/metadata.db` | SQLGlot AST guard + session read-only where supported |

---

## 2. Environment Configuration

Copy `.env.example` to `.env`:

```env
UDB_STORAGE_MODE=separate
UDB_METADATA_DB_URL=sqlite:///./.udb/metadata.db
UDB_CONTROL_DB_URL=sqlite:///./.udb/control.db
```

- RAD-SDB **refuses to silently fall back** to in-database metadata tables if local metadata storage fails to initialize.
- Passwords and tokens are encrypted in `SecretVault` (`vault://db_src:<id>`) or referenced via `env://VAR` / `file://...`. They are never logged or returned by the API.

---

## 3. Connecting MariaDB 10.4.x (`simple_chat` with SELECT-only user)

1. Start MariaDB in XAMPP (port `3306`).
2. Create a `SELECT`-only account (never grant `CREATE`, `INSERT`, `UPDATE`, `DELETE`, `ALTER`, or `DROP`):
   ```sql
   CREATE USER 'rad_reader'@'localhost' IDENTIFIED BY 'STRONG_PASSWORD';
   GRANT SELECT ON simple_chat.* TO 'rad_reader'@'localhost';
   FLUSH PRIVILEGES;
   ```
3. Open `http://127.0.0.1:8080/connections/` → select **MariaDB** → **Continue**:
   - **Connection Name:** `simple_chat`
   - **Database Name:** `simple_chat`
   - **Host:** `127.0.0.1`
   - **Port:** `3306`
   - **Username:** `rad_reader`
   - **Password:** your password (encrypted in SecretVault)
   - **SSL / TLS Mode:** `disabled` (for local XAMPP)
4. Click **Test Connection** — verifies connectivity, MariaDB version, and `SELECT`-only grants without creating any tables.
5. Click **Save Connection**, then **Refresh Metadata** to extract `conversations` and `messages` into `.udb/metadata.db`.

---

## 4. Connecting MongoDB (Native PyMongo)

Install the optional driver:
```powershell
pip install "rad-sdb[mongodb]"
```

Open `/connections/` → select **MongoDB** → choose either:
- **Manual Configuration:** Host (`127.0.0.1`), Port (`27017`), Database Name, Auth Source (`admin`), Username, Password, TLS mode, Sample Size (`100`).
- **MongoDB URI:** `mongodb://user:pass@127.0.0.1:27017/app_db?authSource=admin` (or `mongodb+srv://...`).

Schema inference uses bounded document sampling (`sample_size`, default 100 docs, max 1000) to detect top-level and nested JSON fields (`user.email`, `items[].sku`). Write/admin operations (`insert`, `update`, `delete`, `drop`, `$out`, `$merge`, `$where`, `$function`) are strictly blocked.

---

## 5. Connecting MSSQL, Databricks & Snowflake

- **SQL Server:** `pip install "rad-sdb[mssql]"` + install OS **Microsoft ODBC Driver 17 or 18 for SQL Server**.
- **Databricks:** `pip install "rad-sdb[databricks]"`. Provide Server Hostname, HTTP Path, Catalog Name, and PAT or OAuth.
- **Snowflake:** `pip install "rad-sdb[snowflake]"`. Provide Account Identifier, Database, Warehouse, Read-Only Role, and Key-Pair or OAuth.

---

## 6. Troubleshooting

| Error | Cause & Fix |
|---|---|
| `1045 Access denied` | Wrong username/password or missing host grant (`'user'@'localhost'` vs `'user'@'127.0.0.1'`). |
| `1049 Unknown database` | Database name does not exist or typo. |
| `1142 / 1143 Command denied` | Missing `SELECT` grant on the target database/table. **Do not grant `CREATE`** — ensure `UDB_STORAGE_MODE=separate`. |
| `2002 / 2003 Can't connect` | Database service is stopped or wrong host/port. |
| `Driver not installed` | Install the optional extra (`pip install "rad-sdb[mongodb]"`, `[mssql]`, `[databricks]`, or `[snowflake]`). |
| `Failed to initialize local metadata storage` | Fix `UDB_METADATA_DB_URL` path/permissions; RAD-SDB intentionally refuses to fall back into your source database. |
