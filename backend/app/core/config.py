"""
Application Settings - Pydantic v2 Settings Management
All config comes from environment variables / .env file
"""

from functools import lru_cache
from typing import List
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ExternalApiKey(BaseModel):
    """A partner/consumer API key for the read-only external API surface.

    Only the SHA-256 hash of the key is stored (never the plaintext), so the
    .env / config on disk can't be used to call the API. Each key is scoped so a
    consumer gets only what it needs, and can be revoked independently by
    removing its entry.
    """
    name: str                       # human label for logs/audit, e.g. "capacity-portal"
    key_sha256: str                 # lowercase hex sha256 of the plaintext key
    scopes: List[str] = []          # e.g. ["hosts:read", "volumes:read"]; "*" = all


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # App
    app_name: str = "Unified Storage Monitoring"
    app_version: str = "3.5.0"
    debug: bool = False
    log_dir: str = "/app/logs"

    # Process role. The scheduler + collectors currently run INSIDE the API
    # process, which forces a single uvicorn worker (multiple workers would each
    # run the scheduler -> duplicate collection). This flag lets the same image
    # run in two roles:
    #   RUN_SCHEDULER=true  (default) — hosts the scheduler/collectors. Run ONE.
    #   RUN_SCHEDULER=false           — API only; safe to run with N uvicorn workers.
    # Default true so existing single-container deployments are unchanged. The
    # split into an api-only + collector container is opt-in via compose.
    run_scheduler: bool = Field(default=True, alias="RUN_SCHEDULER")

    # Collector routing. Each array belongs to one network zone (managed_arrays.collector_zone;
    # empty = COLLECTOR_HOME_ZONE). A collector with COLLECTOR_ZONE set polls only that zone's
    # arrays; only the home-zone collector runs the fleet-wide jobs (daily stats, cleanups,
    # inventory sync, capacity alerts). Empty COLLECTOR_ZONE = poll everything (legacy).
    collector_zone: str = Field(default="", alias="COLLECTOR_ZONE")
    collector_home_zone: str = Field(default="aws", alias="COLLECTOR_HOME_ZONE")

    # API
    api_v1_prefix: str = "/api/v1"
    cors_origins: List[str] = ["http://localhost:5173", "http://localhost:3000"]

    # Security / JWT  (auth not enforced yet — populated but unused until Phase 3)
    secret_key: str = Field(default="CHANGE_ME_BEFORE_PRODUCTION_USE", alias="SECRET_KEY")
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 480  # 8 hours

    # Admin token for state-changing requests (POST/PUT/PATCH/DELETE under /api/v1),
    # the interim guard until SSO lands — see app/core/auth.py and docs/admin-token.md.
    # Resolution order: ADMIN_TOKEN (env; on k8s from the optional Secret usm-secrets),
    # else the Password of the KeePass entry named by ADMIN_TOKEN_KEY. Neither set =
    # writes are refused with 503 (fail closed); reads are never affected.
    # SecretStr so the value never shows up in a repr/log of the settings object.
    admin_token: SecretStr = Field(default=SecretStr(""), alias="ADMIN_TOKEN")
    admin_token_key: str = Field(default="", alias="ADMIN_TOKEN_KEY")

    # External (partner) read-only API — /api/ext/v1. Disabled until at least one
    # key is configured. Provide as a JSON list of {name, key_sha256, scopes} via
    # the EXTERNAL_API_KEYS env var; mint entries with backend/scripts/gen_external_key.py.
    external_api_keys: List[ExternalApiKey] = Field(default_factory=list, alias="EXTERNAL_API_KEYS")
    external_api_rate_limit: int = Field(default=120, alias="EXTERNAL_API_RATE_LIMIT")  # req/min per key

    # SQL Server
    sql_server: str = Field(default="usidcvsql0252.ctl.intranet", alias="SQL_SERVER")
    sql_database: str = Field(default="StorMart", alias="SQL_DATABASE")
    db_schema: str = Field(default="USM", alias="DB_SCHEMA")
    sql_driver: str = Field(default="ODBC Driver 17 for SQL Server", alias="SQL_DRIVER")

    # Database engine. "mssql" (default) = the on-prem SQL Server above. "postgres" =
    # AWS RDS stormart01p (docs/postgres-migration.md). On postgres, DB_SCHEMA names
    # our schema there (orbits / orbits_dev) and queries written in T-SQL are
    # translated at runtime (app/db/pg_compat.py) until SQL Server is retired.
    db_engine: str = Field(default="mssql", alias="DB_ENGINE")
    pg_host: str = Field(
        default="aws-pgsql-storage-mgt-tools-na-p-use2-01.czckywwqu124.us-east-2.rds.amazonaws.com",
        alias="PG_HOST",
    )
    pg_port: int = Field(default=5432, alias="PG_PORT")
    pg_database: str = Field(default="stormart01p", alias="PG_DATABASE")
    pg_sslmode: str = Field(default="require", alias="PG_SSLMODE")
    # KeePass entry with the Postgres login (Username / Password).
    pg_cred_key: str = Field(default="", alias="PG_CRED_KEY")
    # Schema that holds the other teams' shared tables (DimStorageFinance, CMS*):
    # T-SQL `dbo.X` is read from `<pg_source_schema>."X"`.
    pg_source_schema: str = Field(default="stormart", alias="PG_SOURCE_SCHEMA")
    # Above the collector's 16 worker threads (scheduler._executor), so a full
    # collection round doesn't queue on the pool behind API requests.
    pg_pool_max: int = Field(default=20, alias="PG_POOL_MAX")
    # Where ORBITS' own objects physically live in Postgres. Default: the schema named
    # DB_SCHEMA with no prefix. Interim layout until the DBA creates orbits/orbits_dev
    # (only pgadm can): PG_TABLE_SCHEMA=stormart + PG_TABLE_PREFIX=orbits_dev__, i.e.
    # tables stormart."orbits_dev__metrics_current". The code keeps writing
    # {DB_SCHEMA}.table; the translator maps it. Moving to real schemas later is
    # ALTER ... SET SCHEMA + RENAME (scripts/pg_move_to_schema.py), no data copy.
    pg_table_schema: str = Field(default="", alias="PG_TABLE_SCHEMA")
    pg_table_prefix: str = Field(default="", alias="PG_TABLE_PREFIX")

    # KeePass
    keepass_url: str = Field(
        default="http://usodclpsandadm1.corp.intranet:2000/keepass",
        alias="KEEPASS_URL",
    )
    sql_cred_key: str = Field(default="SQLServerDB", alias="SQL_CRED_KEY")
    pure_cred_key: str = Field(default="PureStorage", alias="PURE_CRED_KEY")

    # DB connection health. pyodbc's built-in pool can hand back a connection that
    # died while SQL Server was down/restarting; the first real query on it then
    # hangs, which is what turned a brief DB blip into app-wide thrash needing a
    # manual restart. Pre-ping (cheap SELECT 1) detects a dead pooled connection
    # and replaces it with a fresh one, so a DB bounce self-heals.
    db_preping: bool = Field(default=True, alias="DB_PREPING")
    db_conn_max_retries: int = Field(default=3, alias="DB_CONN_MAX_RETRIES")
    # Per-query statement timeout (seconds). A slow query is cancelled after this
    # instead of holding an API worker for up to a minute — so one heavy endpoint
    # can't saturate the worker and wedge the app. The API container runs a short
    # fail-fast value; the collector (heavy batch writes) gets more headroom.
    db_query_timeout: int = Field(default=60, alias="DB_QUERY_TIMEOUT")

    # Notifications
    teams_webhook_url: str = Field(default="", alias="TEAMS_WEBHOOK_URL")
    # Comma-separated severities that trigger a Teams alert (critical,warning,info)
    teams_severities: str = Field(default="critical,warning", alias="TEAMS_SEVERITIES")
    snow_enabled: bool = Field(default=False, alias="SNOW_ENABLED")

    # ── Datadog Event Management (replaces the legacy ServiceNow/Zabbix path) ──
    # Storage alerts are pushed to Datadog's Event intake as custom events. Lumen's
    # monitoring team ingests these and maps them onto ServiceNow (title→short desc,
    # message→description, host→CMDB). Left disabled by default so it is opt-in.
    #
    # The API key comes from KeePass (entry named by DATADOG_CRED_KEY, read from the
    # Password field) so it never lives in .env / git. DATADOG_API_KEY is an optional
    # direct override for local testing; if set it wins over KeePass.
    datadog_enabled: bool = Field(default=False, alias="DATADOG_ENABLED")
    datadog_events_url: str = Field(
        default="https://event-management-intake.us5.datadoghq.com/api/v2/events",
        alias="DATADOG_EVENTS_URL",
    )
    datadog_cred_key: str = Field(default="DataDog_API_Key", alias="DATADOG_CRED_KEY")
    datadog_api_key: str = Field(default="", alias="DATADOG_API_KEY")
    # Severities pushed to Datadog (same vocabulary as teams_severities).
    datadog_severities: str = Field(default="critical,warning", alias="DATADOG_SEVERITIES")
    # Restrict Datadog paging to arrays whose group_label starts with one of these
    # comma-separated prefixes (case-insensitive). Empty = all groups (no restriction).
    # Set to "Cloud-AZU" to page Datadog ONLY for the Azure cloud arrays; every other
    # array still notifies via Teams as usual (Teams is not affected by this).
    datadog_notify_groups: str = Field(default="", alias="DATADOG_NOTIFY_GROUPS")
    # Additionally restrict Datadog paging to these vendors (comma-separated,
    # case-insensitive). Empty = all vendors. Combined with datadog_notify_groups as
    # AND — e.g. groups="Cloud-AZU" + vendors="pure" pages Azure Pure arrays only
    # (NetApp CVO in Azure is excluded). Teams is unaffected.
    datadog_notify_vendors: str = Field(default="", alias="DATADOG_NOTIFY_VENDORS")
    # env: tag applied to every event (helps Datadog/CMDB routing).
    datadog_env: str = Field(default="production", alias="DATADOG_ENV")
    datadog_source: str = Field(default="usm", alias="DATADOG_SOURCE")

    # Capacity alerting — per-array threshold crossings + fleet projected-full
    capacity_alerts_enabled: bool = Field(default=True, alias="CAPACITY_ALERTS_ENABLED")
    # Comma-separated utilization % thresholds that trigger a per-array Teams alert
    capacity_alert_thresholds: str = Field(default="80,90,95", alias="CAPACITY_ALERT_THRESHOLDS")
    # Minimum days between re-sending the same threshold/projection alert
    capacity_alert_resend_days: int = Field(default=7, alias="CAPACITY_ALERT_RESEND_DAYS")
    # Alert when the fleet is projected to fill within this many days
    capacity_projected_full_days: int = Field(default=30, alias="CAPACITY_PROJECTED_FULL_DAYS")
    # Trailing window (days of daily_stats) used to compute the growth projection
    capacity_alert_trend_days: int = Field(default=90, alias="CAPACITY_ALERT_TREND_DAYS")
    # How often the scheduler runs the capacity alert check (hours)
    capacity_alert_check_interval_hours: int = Field(default=12, alias="CAPACITY_ALERT_CHECK_INTERVAL_HOURS")



    # Unified array health — an array with no fresh metrics_current row for this
    # many seconds is reported as "offline" (replaces the old "unknown"). Default
    # 1800s (30 min) tolerates a few missed collection cycles without flapping.
    health_offline_after_seconds: int = Field(default=1800, alias="HEALTH_OFFLINE_AFTER_SECONDS")

    # Fleet freshness — a metrics_current row older than this many hours is
    # "stale": it is still listed (flagged stale) but no longer counted in fleet
    # capacity / utilisation / performance totals (app/services/fleet_scope.py).
    # Wider than health_offline_after_seconds on purpose: a short outage marks the
    # array offline without making the fleet totals jump.
    fleet_freshness_hours: float = Field(default=24, alias="FLEET_FRESHNESS_HOURS")

    # Capacity policy (app/services/capacity_policy.py). A share of every array's
    # vendor-reported usable capacity is held back as operating overhead: with the
    # default 25%, 1 PB usable counts as 750 TB "effective usable". Utilisation %,
    # its colours and headroom / time-to-full are measured against effective usable;
    # the vendor's usable figure is still reported alongside.
    capacity_reserve_pct: int = Field(default=25, ge=0, le=90, alias="CAPACITY_RESERVE_PCT")
    # Utilisation (of effective usable) at which an array shows amber / red in the
    # UI and API. NOT the Teams/Datadog capacity alert thresholds
    # (CAPACITY_ALERT_THRESHOLDS above), which are configured separately.
    capacity_warn_pct: float = Field(default=65, alias="CAPACITY_WARN_PCT")
    capacity_crit_pct: float = Field(default=75, alias="CAPACITY_CRIT_PCT")

    # Replication health (app/api/v1/replication.py): a relationship whose replica is
    # this many hours behind shows Warning / Critical. Failures and stops are Critical
    # and pauses Warning regardless of lag.
    replication_lag_warn_hours: float = Field(default=6, alias="REPLICATION_LAG_WARN_HOURS")
    replication_lag_crit_hours: float = Field(default=24, alias="REPLICATION_LAG_CRIT_HOURS")
    # NAS tree quotas (NAS quotas page): share of the hard limit used, or days until the
    # last 30 days' change fills it.
    nas_quota_warn_pct: float = Field(default=90, alias="NAS_QUOTA_WARN_PCT")
    nas_quota_crit_pct: float = Field(default=98, alias="NAS_QUOTA_CRIT_PCT")
    nas_quota_full_warn_days: int = Field(default=60, alias="NAS_QUOTA_FULL_WARN_DAYS")
    nas_quota_full_crit_days: int = Field(default=14, alias="NAS_QUOTA_FULL_CRIT_DAYS")
    # Hitachi pool subscription (provisioned / logical capacity): host paths page
    hitachi_pool_sub_warn_pct: float = Field(default=85, alias="HITACHI_POOL_SUB_WARN_PCT")
    hitachi_pool_sub_crit_pct: float = Field(default=100, alias="HITACHI_POOL_SUB_CRIT_PCT")
    # Snapshot coverage page: a snapshot older than this is stale (HPE, Hitachi, ZFS, Unity,
    # and Pure volumes outside a scheduled protection group)
    snapshot_stale_hours: float = Field(default=48, alias="SNAPSHOT_STALE_HOURS")
    # StorageGRID tenant quotas (Object storage page): share of the quota used, or days
    # until the last 30 days' trend fills it.
    tenant_quota_warn_pct: float = Field(default=80, alias="TENANT_QUOTA_WARN_PCT")
    tenant_quota_crit_pct: float = Field(default=90, alias="TENANT_QUOTA_CRIT_PCT")
    tenant_full_warn_days: int = Field(default=90, alias="TENANT_FULL_WARN_DAYS")
    tenant_full_crit_days: int = Field(default=30, alias="TENANT_FULL_CRIT_DAYS")

    # Collector intervals (seconds)
    metrics_interval: int = Field(default=300, alias="METRICS_INTERVAL")
    volumes_interval: int = Field(default=1800, alias="VOLUMES_INTERVAL")
    alerts_interval: int = Field(default=300, alias="ALERTS_INTERVAL")

    # Alert lifecycle
    alert_resolve_days: int = Field(default=7, alias="ALERT_RESOLVE_DAYS")
    alert_purge_days: int = Field(default=30, alias="ALERT_PURGE_DAYS")
    # Only Teams-notify alerts opened within this window. Prevents a notification
    # storm when a backlog of long-open alerts is first ingested (e.g. the Pure
    # fetch fix that surfaced dozens of alerts opened years ago) — they are still
    # recorded and shown, just not re-paged. Genuinely new alerts appear within a
    # poll cycle of opening, well inside this window.
    alert_notify_max_age_hours: int = Field(default=24, alias="ALERT_NOTIFY_MAX_AGE_HOURS")
    # HPE alerts live in the WSAPI event log (there is no /alerts resource); we pull
    # this many days of the log and keep category==ALERT entries. The log only
    # retains ~2 weeks, so a value past that just returns everything available.
    hpe_alert_lookback_days: int = Field(default=30, alias="HPE_ALERT_LOOKBACK_DAYS")
    # Read timeout (s) for that event-log pull. Busy arrays take 60-90s to answer it
    # (09rw: ~49k events in ~88s; 3vbe: ~60s even when nearly empty), so the
    # client's 60s default timed out every cycle and alerts went stale.
    hpe_eventlog_timeout: int = Field(default=180, alias="HPE_EVENTLOG_TIMEOUT")
    # Hitachi VSP SIM alerts accumulate (up to 10240) and never drop off, so we keep
    # only alerts within this recent window as "active"; older ones age out (and the
    # absence-based resolver clears them). Same idea as the HPE event log.
    hitachi_alert_lookback_days: int = Field(default=30, alias="HITACHI_ALERT_LOOKBACK_DAYS")

    # Metrics history retention (days). Extended to 365 to support YTD
    # capacity-growth analytics. Set lower to reclaim space.
    # Applies to metrics_history: ~90 rows per collection, so 365d is cheap.
    history_retention_days: int = Field(default=365, alias="HISTORY_RETENTION_DAYS")

    # volumes_history retention (days) — deliberately SEPARATE from, and much
    # shorter than, history_retention_days.
    #
    # volumes_history is ~44k rows per collection (one per volume) against
    # metrics_history's ~90 (one per array) — roughly 500x the write volume, or
    # ~1.9M rows/day at current fleet size. Reusing the 365d metrics window would
    # mean ~700M rows / ~90GB. It is kept per-collection rather than daily because
    # the intra-day resolution feeds volume anomaly detection, so the cost has to
    # be paid here, in the retention window, rather than by discarding resolution.
    #
    # Sizing at current fleet size (~44k volumes, 48 collections/day), measured
    # from the live table (5,465 MB / 42.26M rows => ~0.13 KB/row):
    #     30d  ~=  57M rows  /  ~7 GB
    #     90d  ~= 171M rows  / ~22 GB
    #    180d  ~= 342M rows  / ~44 GB   <-- current setting
    #    365d  ~= 700M rows  / ~90 GB
    #
    # 180d is a deliberate choice: it buys two full quarters of intra-day baseline
    # for anomaly detection. It is not free — budget ~44GB and expect the nightly
    # cleanup to delete ~1.9M rows/day once the window fills (from ~2027-01-11;
    # the data only starts at 2026-06-19). Watch index maintenance on this table.
    volume_history_retention_days: int = Field(
        default=180, alias="VOLUME_HISTORY_RETENTION_DAYS"
    )


    # Pure1 licensing (services/pure1.py): Evergreen subscriptions, licences and per-array
    # support contracts from api.pure1.purestorage.com, daily. Off unless PURE1_ENABLED.
    # Credentials: KeePass entries read through PURE1_KEEPASS_URL (default KEEPASS_URL):
    # PURE1_APP_ID_KEY's Password = App ID, PURE1_PRIVATE_KEY_KEY's Password = the
    # private key body on one line.
    pure1_enabled: bool = Field(default=False, alias="PURE1_ENABLED")
    pure1_api_url: str = Field(default="https://api.pure1.purestorage.com", alias="PURE1_API_URL")
    pure1_keepass_url: str = Field(default="", alias="PURE1_KEEPASS_URL")
    pure1_app_id_key: str = Field(default="Pure1_API_ORBITS", alias="PURE1_APP_ID_KEY")
    pure1_private_key_key: str = Field(default="Pure1_API_ORBITS_KEY", alias="PURE1_PRIVATE_KEY_KEY")
    pure1_sync_hour_utc: int = Field(default=4, alias="PURE1_SYNC_HOUR_UTC")

    # Chat / Ollama (local LLM — CPU, in-container)
    ollama_base_url: str = Field(default="http://127.0.0.1:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen2.5:3b", alias="OLLAMA_MODEL")
    # Auth for a remote Ollama behind the sandbox proxy (docker/ollama-proxy/).
    # OLLAMA_API_KEY wins; else the Password of KeePass entry OLLAMA_CRED_KEY, read
    # from OLLAMA_KEEPASS_URL (defaults to KEEPASS_URL). Both empty = no auth header,
    # which is right for a local Ollama on 127.0.0.1 (the sandbox's own backend).
    ollama_api_key: str = Field(default="", alias="OLLAMA_API_KEY")
    ollama_cred_key: str = Field(default="", alias="OLLAMA_CRED_KEY")
    ollama_keepass_url: str = Field(default="", alias="OLLAMA_KEEPASS_URL")
    chat_enabled: bool = Field(default=True, alias="CHAT_ENABLED")
    chat_query_timeout: int = Field(default=10, alias="CHAT_QUERY_TIMEOUT")
    # Max concurrent chat requests. The backend is a single uvicorn worker that
    # also hosts the scheduler; unbounded chat (each holding a worker thread up to
    # 180s waiting on the LLM) can starve the API and flip the container
    # unhealthy — which is exactly what happened. Excess requests get a fast 503.
    chat_max_concurrent: int = Field(default=2, alias="CHAT_MAX_CONCURRENT")

    # Data-dictionary schema-linking (docs/chatbot-performance.md §1).
    # OFF by default: when true, build_system_prompt() appends the most relevant
    # usm_dictionary entries to the prompt. Keep OFF until the eval set confirms it
    # helps and that forecasting/analytics are unaffected (the §0 regression gate).
    chat_use_dictionary: bool = Field(default=False, alias="CHAT_USE_DICTIONARY")
    chat_dictionary_top_k: int = Field(default=8, alias="CHAT_DICTIONARY_TOP_K")
    # How dictionary entries are picked for the prompt (only when CHAT_USE_DICTIONARY):
    #   keyword   — synonym/token overlap (no model call; the default)
    #   embedding — cosine similarity of OLLAMA_EMBED_MODEL vectors
    #   hybrid    — both, blended (CHAT_HYBRID_WEIGHT = share given to embeddings)
    # embedding/hybrid fall back to keyword whenever the embed model is unreachable.
    # The 34 entry vectors are computed once per process; each question costs one
    # small embed call (~0.1s on the sandbox CPU).
    chat_retrieval: str = Field(default="keyword", alias="CHAT_RETRIEVAL")
    chat_hybrid_weight: float = Field(default=0.6, alias="CHAT_HYBRID_WEIGHT")
    chat_embed_timeout: float = Field(default=15.0, alias="CHAT_EMBED_TIMEOUT")
    ollama_embed_model: str = Field(default="nomic-embed-text", alias="OLLAMA_EMBED_MODEL")

    # Intent router (app/services/chat_intents.py): common questions are answered
    # by vetted queries + templated answers instead of free-form Text-to-SQL.
    # Routing = embedding similarity to each intent's example questions:
    #   >= ACCEPT (and MARGIN ahead of the runner-up) -> that intent, no LLM call
    #   >= CONSIDER -> the LLM picks among the top candidates or "other"
    #   otherwise / "other" -> Text-to-SQL as before. OFF by default.
    chat_intent_router: bool = Field(default=False, alias="CHAT_INTENT_ROUTER")
    chat_intent_accept: float = Field(default=0.82, alias="CHAT_INTENT_ACCEPT")
    chat_intent_consider: float = Field(default=0.62, alias="CHAT_INTENT_CONSIDER")
    chat_intent_margin: float = Field(default=0.03, alias="CHAT_INTENT_MARGIN")
    # verify | choose | off — what the LLM does in the borderline band (see chat_intents.py)
    chat_intent_llm: str = Field(default="verify", alias="CHAT_INTENT_LLM")
    # Time budget for the free-form path, so a request finishes inside the 120s
    # ingress timeout instead of running on after the client has given up:
    # skip the SQL self-correction call past FIX_BUDGET seconds, and the LLM
    # narration (use the plain row rendering) past NARRATE_BUDGET seconds.
    # Similar-question cache for Text-to-SQL (app/services/chat_answer_cache.py):
    # reuse a near-identical answer from the last TTL seconds, or re-run the SQL
    # of a near-identical 👍-rated answer. OFF by default.
    chat_answer_cache: bool = Field(default=False, alias="CHAT_ANSWER_CACHE")
    chat_answer_cache_ttl_s: int = Field(default=900, alias="CHAT_ANSWER_CACHE_TTL_S")
    chat_answer_cache_sim: float = Field(default=0.93, alias="CHAT_ANSWER_CACHE_SIM")
    chat_fix_budget_s: float = Field(default=50.0, alias="CHAT_FIX_BUDGET_S")
    chat_narrate_budget_s: float = Field(default=80.0, alias="CHAT_NARRATE_BUDGET_S")

    # Partial-collection data-loss guard.
    #
    # Delete-then-insert collectors (hitachi/hpe/dell/oracle) DELETE an array's
    # cached rows then INSERT what was just collected. A collection that returns a
    # PARTIAL set — e.g. a Hitachi LDEV query that times out mid-pagination and
    # yields 50 of 3,000 volumes — is non-empty, so the existing "is it empty?"
    # guard passes and the array's real inventory is replaced with the fragment.
    #
    # This refuses the destructive replace when the incoming row count is below
    # this fraction of what is already stored for the array (which is far more
    # likely a failed/partial collect than a real >50% shrink). Set to 0 to
    # disable. A genuine large shrink (decommission) just needs one retry or a
    # manual clear; silent data loss does not get a second chance.
    collect_shrink_min_ratio: float = Field(default=0.5, alias="COLLECT_SHRINK_MIN_RATIO")

    # Arrays config file
    arrays_config_file: str = Field(default="/app/config/arrays.txt", alias="ARRAYS_CONFIG_FILE")


@lru_cache
def get_settings() -> Settings:
    return Settings()
