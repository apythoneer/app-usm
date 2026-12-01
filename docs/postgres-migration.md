# ORBITS: move from SQL Server to AWS Postgres

_Plan of record for moving ORBITS off the on-prem SQL Server `usidcvsql0252` / `StorMart` /
schema `USM` and onto the AWS RDS Postgres `stormart01p`. Started 2026-11-30.
Related: SCPSB-1022 (Krunal, repointing scripts to Postgres)._

## 1. Why now
The shared data ORBITS reads is **already maintained in Postgres**, while the SQL Server copies
have gone stale:

| Source (owned by other teams) | SQL Server copy | Postgres copy (`stormart` schema) |
|---|---|---|
| `DimStorageFinance` (array inventory → `managed_arrays`) | 515 rows, newest install 2026-10-26 | 517 rows, newest install 2026-11-24 |
| `CMSHost` (CMDB servers) | last change 2026-11-15 | last change 2026-11-29 |
| `CMSMalApps` (applications) | last change 2026-11-12 | last change 2026-11-25 |
| `SAN_Host_Switch`, `AllArrayHostAppDBData` | loaded | reloaded daily |

ORBITS therefore shows stale inventory and application mappings today.

## 2. Target
- **Server:** `aws-pgsql-storage-mgt-tools-na-p-use2-01.czckywwqu124.us-east-2.rds.amazonaws.com:5432`
  (10.168.203.75), PostgreSQL 17.9, database `stormart01p`, TLS required, timezone UTC.
- **Schemas (decided):** `orbits` for prod and `orbits_dev` for dev. Dev and prod stop sharing
  rows, which also fixes the dev/prod mixing in `chat_log`.
- **Interim layout, until the DBA creates those schemas.** Only `pgadm` can create schemas, but
  our `stormart` login can create tables in the `stormart` schema. So ORBITS starts there with
  a prefix per environment: `stormart."orbits_dev__metrics_current"` for dev and
  `stormart."orbits__…"` for prod.
  - Settings: `DB_SCHEMA=orbits_dev`, `PG_TABLE_SCHEMA=stormart`, `PG_TABLE_PREFIX=orbits_dev__`.
  - The code still writes `orbits_dev.metrics_current`. The translator maps it, and aliases
    the table back to its short name, so `metrics_current.col` keeps working.
  - The prefix avoids the stale `stormart.metrics_history`/`hosts_cache`/… test tables.
  - **Leaving it later is metadata only:** `scripts/pg_move_to_schema.py` runs
    `ALTER … SET SCHEMA` + `RENAME` on tables, indexes, constraints and the collation in one
    transaction. Then clear `PG_TABLE_SCHEMA`/`PG_TABLE_PREFIX` and restart; the app
    recreates the views.
- **Available extensions:** `vector` 0.8.1 (chatbot), `pg_partman` and `pg_cron` (history
  partitioning and cleanup), `pg_trgm`, `tds_fdw` (Postgres can read SQL Server, which could
  serve as a bridge if needed).
- **Reachable from:** the laptop, the sandbox and the AWS EKS pods. AKS pods were proven earlier.
  The `ec2-dev` host's port check succeeds, but a Postgres login from it times out; this
  doesn't block anything, since the pods connect directly.

## 3. What we have to move

### 3.1 Our tables (schema `USM`)
| Table | Rows | Size | Plan |
|---|---|---|---|
| `volumes_history` | 350 M (since 2026-06-19; ~2.1 M/day on average, ~4 M/day now) | 112 GB | **Last 30 days only**: 119.5 M rows, 30.6 GB in Postgres (dev copy, 2026-11-30). Older rows stay readable in SQL Server until they age out (180-day retention). |
| `metrics_history` | 7.2 M (since 2026-06-11) | 1.9 GB | All of it; forecasting needs up to 365 days. |
| `messages` | 103 K | 175 MB | All |
| `volumes_cache`, `hosts_cache`, `host_groups_cache`, `protection_groups_cache` | 65 K | 110 MB | All (also rebuilt by the collectors) |
| `metrics_current`, `hardware_inventory`, `managed_arrays`, `daily_stats`, `app_settings` | < 1 K each | < 10 MB | All |
| `usm_dictionary`, `chat_log`, `chat_intent_examples` | < 100 | — | All (the dictionary reseeds itself) |

Not moved: `sp_cleanup_old_data`. It isn't scheduled (it would keep only 90 days of metrics,
and the history goes back 172 days). The app's own `history_cleanup` job does this work.

Postgres already has stale test copies of `metrics_history`, `metrics_current`, `hosts_cache`,
`messages` and `volumes_cache` in the `stormart` schema (loaded 2026-07-10). We don't use them,
because ours live in `orbits` and `orbits_dev`.

### 3.2 Data we read from other teams
| What | Today (SQL Server) | In Postgres |
|---|---|---|
| Inventory source | `dbo.DimStorageFinance` | `stormart."DimStorageFinance"` (fresh) |
| CMS / CMDB tables | `dbo.CMS*`, `dbo.AllArrayHostAppDBData`, `dbo.SAN_Host_Switch` | `stormart."CMS*"` etc. (fresh; `SAN_Host_Switch` is a view there) |
| 9 bridge views the chatbot uses | `USM.vw_cms_*` | `stormart.vw_cms_*` exist but are a **different design**: renamed or dropped columns (e.g. `server_os` → `os`, no `app_sox_critical`), and `vw_cms_array_to_app_db` / `vw_cms_switch_to_host_app_db` are missing. **ORBITS creates its own `vw_cms_*` in its schema** over the `stormart` base tables, keeping today's columns so the chatbot's schema prompt stays valid. |

Postgres folds unquoted names to lowercase, so the mixed-case `stormart` tables must be quoted
(`stormart."CMSHost"`).

### 3.3 Code
About 40 Python files use SQL Server-specific SQL or `pyodbc`:
- the schema and migrations in `db/session.py` (~280 hits)
- the analytics, arrays, chat and chat-intents queries
- one or two statements in each collector

Constructs in use: `WITH (NOLOCK)` ×94, `GETDATE()` ×71, `TOP` ×36, `ISNULL` ×28,
`DATEADD` ×20, `NVARCHAR`/`DATETIME2`/`IDENTITY`/`OBJECT_ID`/`sys.*` (DDL), `MERGE`, and
`OUTPUT INSERTED`.

**Approach: one codebase that runs on both databases until cutover**, chosen by `DB_ENGINE=mssql|postgres`:
1. **Driver:** `psycopg` 3 next to `pyodbc`, behind the same `get_connection()`, `get_db_cursor()`
   and `get_fast_cursor()` helpers.
2. **Queries:** on Postgres, each distinct SQL string is translated once from T-SQL with
   `sqlglot` and cached. A small patch layer covers what sqlglot gets wrong:
   - `SYSUTCDATETIME()` / `GETUTCDATE()` → `now() AT TIME ZONE 'utc'`
   - `FLOAT` → `DOUBLE PRECISION` (not `REAL`)
   - `OUTPUT INSERTED.x` → `RETURNING x`
   - `+` string concatenation is rewritten in our code as `CONCAT()`, which works on both
3. **Hand-written for Postgres:** the schema (tables, indexes, views), `batch_upsert`
   (`INSERT … ON CONFLICT`), bulk loads (`COPY`), and anything that touches `sys.*`.
4. **Chatbot Text-to-SQL:** the model keeps writing T-SQL, which it does well. It is validated
   as today, then translated. No prompt change is needed at first.
5. **Proof:** a test run executes every query path (collectors' save, every API endpoint,
   chat intents, the Text-to-SQL validator) against a throwaway Postgres 17 loaded with a
   sample of real data. A path isn't done until it returns the same results as SQL Server.

**Differences between the engines found so far** (each one is handled where noted):

| Difference | Handling |
|---|---|
| Postgres text can't contain NUL (`\x00`); SQL Server text can, and `AllArrayHostAppDBData` does | Stripped in the copy tool and in every parameter the runtime cursor sends |
| Sort order: SQL Server's `SQL_Latin1_General_CP1_CI_AS` (word sort) ignores hyphens; Postgres' default `en_US.utf8` ignores **all** punctuation, so paged lists showed different rows (`.mgmtdata` vs `admin`) | Our text columns use an ICU collation `orbits_sqlserver` (root, `-` ignorable). Arrays and host groups sort identically; hosts differ in 22 of 2,693 positions and volumes in 144 of 29,408, all names with `&`, `/` or `'`. Check: `scripts/pg_collation_check.py`. |
| `= 'abc'` is case-insensitive on SQL Server, case-sensitive in Postgres | Not changed: a case-insensitive collation would break `LIKE` on Postgres 17. The app compares names in the case the collectors wrote. Watch for it during the dev soak. |
| T-SQL date `0` (= 1900-01-01) in the bucketing idiom `DATEADD(MINUTE, DATEDIFF(MINUTE, 0, x)/N*N, 0)` | Translator makes the epoch explicit |
| `DATEFROMPARTS(YEAR(x), 1, 1)`: `EXTRACT` returns numeric | Translator casts to int |
| 5 BIT columns compared as `= 1` / assigned ints | Boolean columns; translator rewrites literals, parameters and `CASE … THEN 1 ELSE 0 END` results |
| A parameter used only in `? IS [NOT] NULL` has no inferable type (psycopg sends `str` as *unknown*): `IndeterminateDatatype` | Translator casts it to text |
| Timestamps rendered as text: 7 fraction digits vs 6 | Cosmetic (`/settings/database`) |
| Mixed MST/UTC writers on SQL Server | Postgres is UTC everywhere. History copied from SQL Server keeps its mixed stamps; new rows are UTC. |

**Test results (throwaway Postgres 17 on the sandbox, real data sample):**
- All 65 GET endpoints answer in Postgres mode; the only non-200s are the expected
  configuration 503s.
- Writes work: settings save, vetted chat answers, chat log, 👍/👎 feedback, learned examples.
- Field-level comparison against SQL Server at nearly the same moment: no type, key or
  order differences. The value differences are live drift, plus the date-as-text format above.
- SQL Server times out (60 s) on `top-volume-growers` and `volume-history-coverage`,
  both scanning the 112 GB `volumes_history`. On Postgres they answer against the test
  slice (1 day); re-check with the full 30 days in dev.

**AI features on Postgres** (audited on dev, 2026-11-30). Every AI module reaches the
database only through `get_db_cursor`, so they all follow `DB_ENGINE`: chat, intents,
feedback, answer cache, dictionary, forecasting and capacity alerts. Embeddings and the LLM
don't touch the database.

| Feature | On Postgres |
|---|---|
| Vetted question types (20 intents) | 42/59 routed, 0 wrong, same as SQL Server; every routed intent's query runs on dev data |
| Forecasting ("when will 09rw fill up?") | ✅ answered from `metrics_history` on Postgres |
| Chat log, 👍/👎, learned examples, answer cache | ✅ written to and read from `orbits_dev__chat_*` |
| Text-to-SQL | The model keeps writing T-SQL (its strongest dialect), which is translated |
| Text-to-SQL timeout (`CHAT_QUERY_TIMEOUT`, 10 s) | **Fixed:** it relied on `pyodbc`'s `connection.timeout` and was silently ignored. It's now `SET LOCAL statement_timeout` for that transaction only. |
| Text-to-SQL safety filter | **Fixed:** it only allowed schema `USM`, so it rejected every `orbits_dev` query. It also only checked table names when a schema was given; an unqualified name resolves to the `stormart` schema on Postgres (other teams' data). Now every table must be on the allow-list, and the translator maps unqualified ORBITS names to our tables. |
| Credentials | The collector prefetches the Postgres login; the SQL Server secret isn't read on Postgres |

### 3.4 Infrastructure
- **Docker image:** add `psycopg[binary]` and `sqlglot`. Keep the ODBC driver until SQL Server is retired.
- **Credentials:** a new KeePass entry for the ORBITS Postgres role. Today's `postgres_db_creds`
  (`stormart`, in `stormart_upd_role`) can't create schemas.
- **Config:** `DB_ENGINE`, `PG_HOST`, `PG_DATABASE`, `PG_SCHEMA`, `PG_CRED_KEY`, `sslmode=require`,
  in `deploy/overlays/{dev,prod}` and the AKS collector overlay.
- **Collectors that write the DB:**
  - dev EKS
  - prod EKS
  - AKS azure-collector: **still on its Oct 14 image because the `azure-prod` runner is
    offline; this has to be fixed before the prod cutover**
  - the sandbox `usm-collector` (old code, writes SQL Server): stopped at the prod cutover

## 4. Needs from other teams
1. **DBA (blocking for dev):** only `pgadm`, the database owner, can create schemas:
   - `CREATE SCHEMA orbits AUTHORIZATION stormart;` and the same for `orbits_dev`
   - ORBITS logs in as the team's existing `stormart` login (KeePass `postgres_db_creds`,
     shared with Krunal), which already reads the shared `stormart` tables. No new
     role or grants are needed.
   - `CREATE EXTENSION vector` (later, for the chatbot)
   - storage, **measured** after the dev copy on 2026-11-30: 32 GB in total. 30 days of
     volume history is 119.5 M rows / 30.6 GB, about 260 bytes per row with indexes. The
     collectors now write **~4 M volume rows a day**; the 2.1 M/day figure was the
     average since June. The steady state depends on `VOLUME_HISTORY_RETENTION_DAYS`:
     about **185 GB at 180 days**, 95 GB at 90 days, 31 GB at 30 days. Each environment
     that writes Postgres (dev, and later prod) pays this separately. Decide before the
     prod cutover. Partitioning by day with `pg_partman` makes cleanup a cheap partition
     drop rather than a large `DELETE`.
2. **Confirm nothing else reads `USM.*` on SQL Server** (reports, Power BI). The shared
   `stormart` SQL login hides who connects.

## 5. Phases
| # | Phase | Done when |
|---|---|---|
| 0 | Inventory + plan (this doc), DBA request | schemas + role exist |
| 1 | Dual-engine DB layer + Postgres schema, default `mssql` (no behaviour change) | full query test run passes on the throwaway PG 17 |
| 2 | Data copy tool (all small tables, `metrics_history` in full, `volumes_history` for 30 days) with row-count + checksum verify | dry run into `orbits_dev` verified |
| 3 | **Dev cutover:** dev overlay → `DB_ENGINE=postgres`, schema `orbits_dev`; soak 3–5 days | dashboards, analytics, forecasting and chat match SQL Server |
| 4 | **Prod cutover:** fix the `azure-prod` runner first; freeze, final copy, switch prod EKS + AKS to `orbits`, stop the sandbox collector | prod verified; SQL Server read-only |
| 5 | Retire SQL Server: remove `pyodbc`, the ODBC driver and the translation layer; write native Postgres SQL | no SQL Server connections for 2 weeks |

**Phase 4 status (2026-12-01):** prod EKS and the AKS collector switch to `stormart."orbits__*"`
(`deploy/overlays/{prod,azure-collector}/patch-postgres.yaml`). The AKS collector is still
updated by hand (the `azure-prod` runner is offline), so its ConfigMap gets the same keys via
`kubectl patch`. Volume-history retention stays at 180 days for now; only 30 days are copied, so
the decision isn't needed until the window fills (~2027-05).

Rollback until phase 5: set `DB_ENGINE=mssql` and redeploy. SQL Server keeps its data
until it's retired.
