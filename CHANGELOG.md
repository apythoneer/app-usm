# Changelog

All notable changes to **ORBITS (formerly SIP) — powered by USM** are
recorded here. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
(see [docs/VERSIONING.md](docs/VERSIONING.md)).

> Versions 3.0.0–3.4.0 were **reconstructed from git history + merged PRs** when
> formal versioning was adopted (2026-09-26). From here forward, every release is
> tagged `vX.Y.Z` and cut from the `[Unreleased]` section below.

## [Unreleased]

### Security
- **Admin token for write actions** (#126). Every `POST`/`PUT`/`PATCH`/`DELETE` under
  `/api/v1` now needs the admin token (`Authorization: Bearer …` or `X-ORBITS-Admin-Token`),
  checked by one router-level dependency (`app/core/auth.py`). Open by design: `POST /chat`,
  `/chat/stream`, `/chat/feedback` and the read-only `POST /hosts/storage-report`. Reads are
  never checked.
  - Token from env `ADMIN_TOKEN` (k8s Secret `usm-secrets`, now loaded optionally by
    `usm-backend` and `usm-collector`), else the KeePass entry named by `ADMIN_TOKEN_KEY`.
    Not configured = writes refused with 503 and a clear startup log line (fail closed).
  - New `GET /api/v1/auth/check`. The UI asks for the token on the first refused write,
    keeps it in localStorage once it checks out, retries once, and shows
    **Admin unlocked / Lock** in the top bar. Write failures now show a message everywhere.
  - Setup: [docs/admin-token.md](docs/admin-token.md).
- **Teams webhook no longer exposed** (#126). `GET /api/v1/settings` returns only
  `teams_webhook_configured` and a masked `teams_webhook_hint` (host + last 4 characters)
  instead of the full URL with its `sig=`. The chat SQL allow-list drops `app_settings`, and a
  failed Teams post logs only the HTTP status or exception type, never the URL.

### Fixed
- **Snapshot coverage no longer flags thousands of Pure volumes by mid-day** (#171). The
  platform lists each array's snapshots once a day, so a 6-hourly schedule was judged
  against the clock and looked stopped by the afternoon (4,372 false "Schedule stopped" on
  dev). Every vendor is now judged at its array's last collection; a collection older than
  48 h falls back to the clock, so a stalled collection still shows. Items carry
  `collected_at`.
- **Settings: Paging scope grid uses the full card width** (#159) instead of stopping at its
  content width; vendor names read HPE / NetApp rather than Hpe / Netapp.
- **Sidebar shows the real version** (#159), read from `/settings` (was a hard-coded "v3.0").
- **Overview, Fleet and Alerts use the full window width** (#158). They were capped at 1,600 px,
  leaving an empty band on wide screens. With the Fleet detail panel open, Usable and Seen now
  stay in the table on windows 1,600 px and wider; below that they move into the panel as before.
- **No false "expired support" for Pure Cloud Block Store arrays (#155).** Pure1 still lists
  the pre-subscription support contracts of five CBS arrays (ended 312–684 days ago), and
  *Expiring soon* showed each as expired. A support contract is now hidden when the array's
  Evergreen subscription runs at least as long. Arrays without a subscription (IDCSWING)
  are still listed.
- **HPE alerts no longer time out on busy arrays.** The event-log pull that carries HPE alerts
  takes 60–90s on busy arrays (09rw ≈ 49k events in ~88s; 3vbe ~60s), longer than the
  client's 60s read timeout, so 3vbe and five EKS arrays (01cg, 09rw, 03g8, 05k6, 02yl)
  went stale every cycle. That call now has its own timeout (`HPE_EVENTLOG_TIMEOUT`,
  default 180s).
- **NetApp status shows why a cluster failed instead of "Authentication failed".** The
  NetApp client now records the reason (connect timeout / DNS / host unreachable per
  address tried, credentials rejected, missing KeePass entry), as the other vendors
  already do. Unreachable CVOs had been misreported as a credentials problem.
- **Postgres: TRY_CONVERT / TRY_PARSE no longer become strict casts** (#143). The T-SQL → Postgres
  translator guarded TRY_CAST (NULL for an unparseable value) but not its siblings: sqlglot
  turned `TRY_CONVERT(type, x)` into a plain CAST, so one odd value failed the whole query
  (logged as `sqlglot: TRY_CAST is unsupported`), and `TRY_PARSE(x AS type)` reached Postgres
  untranslated. Both now get the same regex-guarded conversion; plain `CONVERT(type, x)` is
  an explicit strict CAST (same SQL as before, without the warning). Mostly chat-written SQL.
- **Analytics: metrics a selection can't show say so** (stakeholder review). SAN Latency
  and Queue Latency are written only by the Pure collector, so with the vendor filter on
  NetApp the chart was empty under a bare "Reported by: Pure" footer. The page now works
  out from the trend data which vendors report each metric: a metric with no data for the
  current vendor / group / array selection is greyed out in the picker (e.g. "Pure only"),
  and an empty chart explains why ("SAN Latency is reported by Pure arrays only — none in
  this selection"). Total IOPS and Bandwidth no longer draw capacity-only arrays (Dell,
  Hitachi, Oracle, StorageGRID) as a flat 0 line.
- **Datadog recoveries match the alert they clear** (#137). The `ok` event now carries
  the same tags as the open event (plus the same aggregation key and host, as
  before), as Datadog requires to close the work item. Events gain a
  `location:<DC|Cloud-CSP>` tag. A missing API key no longer marks an alert as sent.
- **Backup resolutions show as resolved in Datadog.** (#136) cvlt-backup-summary now runs
  PJ's v3 script: "Backup Resolved" events are sent as `alert_type: success` (was `info`)
  and carry a `check:<client:agent:instance:backupset:subclient>` tag, so they match the
  failure event for the same backup. Failure events are unchanged.
- **Backup failures: Datadog events only for jobs from the last 24 hours.** (#135)
  cvlt-backup-summary now runs PJ's v2 script: `send_failure_events()` only considers jobs
  that started in the last 24 hours, instead of the whole job history. In prod this cuts
  the failure events sent per hourly run from 165 to 116. Resolution events are unchanged.
  Ships as a new `ghcr.io/apythoneer/cvlt-backup-summary` image; deploy with the manual
  `Deploy cvlt-backup-summary` workflow.
- **Oracle and Dell alert occurrence counts.** (#134) New one-off script
  `backend/scripts/cleanup_alert_occurrences.py` (dry run by default) repairs alert history
  inflated by the old per-process alert ids: while several collectors shared one table, each
  re-opened its own copy of an alert every poll and resolved the others', so one Oracle "phone
  home service" problem showed ~77,000 occurrences and 317 copies. It keeps one row per alert
  episode, deletes the resolved copies, and resets the counts (dev: Oracle 6,646 rows -> 604,
  Dell 512 -> 12). Stable ids (#131) and one writer per table stopped new inflation.
- **One active-alert count everywhere.** (#133) The Dashboard, the Alerts page, the array table, Fleet
  and the assistant now count an active alert once per array + event + component (the latest
  firing; repeats show in Occurrences). NetApp stores every firing as its own row, so one array
  showed 1,803 identical "cooling scan has not run" alerts. The Alerts page also leaves out
  alerts on disabled arrays and on duplicate NetApp identities, as the Dashboard already did
  (dev: 11,772 listed vs 6,500 on the Dashboard; both now 1,306). Resolved and All still list
  every row.
- **Stale / never-collected tags moved off the array lists.** (#133) The Dashboard and Fleet rows no
  longer carry the tags; the array's details (double-click) show a Data line instead.
- **Postgres gaps and slow queries** (#129; dev and prod on `stormart01p`).
  - Translator (`app/db/pg_compat.py`): `UPDATE/DELETE TOP (n)` become a `ctid … LIMIT n`
    subquery, so NetApp alerts auto-resolve again (15.7k were stuck open on dev) and the
    `volumes_history` retention delete works. `TRY_CAST` to a date/time or number gives NULL
    for text that doesn't parse, instead of aborting the statement (the nightly alert purge
    failed on Oracle's `Wed Sep 16 2026 … GMT+0000` dates). `ROUND(x, n)` works on
    floats, `GETDATE() - 7` means 7 days, `LIKE` is case-insensitive again (`ILIKE`), and
    `TOP n PERCENT` is refused.
  - A caught statement error no longer silently rolls back a transaction's writes: Postgres
    aborts the transaction, so its commit now raises. Best-effort statements run in a savepoint.
  - The alert purge goes by when an alert was resolved (`closed`, else `last_seen`), not by
    when it opened; NetApp auto-resolve sets `closed`. A failed purge is recorded in the job status.
  - Filters compare case-insensitively as on SQL Server (`/volumes?vendor=Pure`,
    `/alerts?severity=Critical`, `/arrays/003M`), and `%`, `_` in search boxes match
    literally. `limit` must be ≥ 1 (a negative limit was a 500).
  - Alerts list: sorting by event occurrences or paging deep took ~30 s and timed out; now
    under a second (one grouped subquery instead of a per-row SUM).
  - Analytics: `volume-history-coverage` no longer scans 120M rows (30 s timeout → 0.4 s; the
    row count is the planner's estimate, cached 1 h); `top-growers` probes one index entry per
    array; `history/{array}` returns the newest samples, not the oldest; `fleet-history`
    buckets long windows to cover all of `hours`; `fleet-trend` and `capacity-history` use
    coarser buckets for long windows (7d trend 4.1 → 2.0 MB, 30d 7.1 → 3.4 MB; 1y capacity
    1.4 → 0.24 MB).
  - New indexes `messages (array_name, event)` and `metrics_history (array_name, collected_at)`,
    built with `CREATE INDEX CONCURRENTLY` in a background thread after startup.
  - The heavy analytics queries no longer auto-refresh every minute in the UI. Daily jobs get a
    10-minute misfire grace; `PG_POOL_MAX` defaults to 20 (the collector runs 16 threads).
- **Fleet numbers count each array once and only when it is current.** (#127) One fleet definition
  (`app/services/fleet_scope.py`) now feeds the Dashboard, Fleet, Capacity, Capacity Explorer,
  `/arrays/fleet-stats`, the capacity export and daily stats.
  - NetApp clusters reached under several names (cluster-mgmt plus each node) count once. The
    collector records the ONTAP cluster UUID, and the fresh, inventory-backed name is kept.
  - Arrays with no metrics in the last `FLEET_FRESHNESS_HOURS` (default 24) are marked **stale** and
    left out of capacity and performance totals. Never-collected arrays are listed as **Offline**,
    and their page no longer returns 404. API rows carry `data_status`.
  - Utilisation is used / usable everywhere. Averages skip arrays that report 0 for "no data".
    The Dashboard alert card shows per-severity counts.
  - NetApp data reduction comes from `efficiency_without_snapshots` (weighted by logical used).
    NIC utilisation now reads link speed as Mb/s, and ports are keyed by node and name.
  - Prod on 2026-12-04: 83 reporting + 10 stale + 4 never-collected arrays, with 6 duplicate
    identities removed. Usable is 41,403 TiB (was 44,067), and utilisation is 44.2% on every page
    (was 37.3% on the Dashboard and 43.8% on Capacity). Active alerts are 8,073 (was 15,519).
  - Post-merge: `backend/scripts/backfill_daily_stats.py` (dry run by default) rebuilds past
    `daily_stats` capacity rows the same way, so the trend has no step on the deploy date.
- **Timestamps are UTC on the wire and in the UI.** (#127) Every JSON response emits ISO-8601 with `Z`
  (legacy `Oct 22 2026  2:13PM` text included), and the UI parses them with one helper. Alert
  times, Analytics axes and Hardware "as of" are no longer shifted by 6–7 hours.
- **Binary units everywhere:** (#127) TiB/PiB in formatters, chart axes, tooltips and the capacity
  export. Empty values show "—", and capacity changes keep their sign.
- **Analytics:** Top-N ranks within the active filter, tooltips name their series, and the
  snapshot uses the last complete bucket. **Capacity Explorer:** gaps are forward-filled for
  at most 3 days, and the partial current day is left out.
- **A Teams webhook saved in Settings now reaches the collector without a restart** (#126). It is
  read from `app_settings` at send time (60 s cache; an empty value disables Teams). The
  Notifications tab shows the masked current webhook, takes a new URL, can remove it, and
  disables **Send Test** while an unsaved URL is typed.
- **HPE performance and data reduction are reported again.** (#128) The 3PAR and Primera System
  Reporter endpoints the collector used (`cachestats`, `portstatisticsbyport`) return HTTP 501,
  so every HPE array stored 0 IOPS and 0 latency. Performance now comes from
  `vlunstatistics/hires;groupby:node`, with host-port `portstatistics/hires` as a fallback.
  IOPS and bandwidth are summed; latency is IO-weighted. Data reduction comes from `/capacity`
  (`capacityEfficiency.dataReduction`) instead of a CPG ratio, and is NULL when the array doesn't
  report one. Unreported metrics are stored as NULL instead of 0.

### Removed
- **Settings → General: "Registered Collectors" box** (#159). It was always empty: collectors
  register in the collector pod, not in the web API pod that answers `/settings`. Per-vendor
  reach is on the Overview (*Collector reach*); Settings → Scheduler lists every collector job.
- **Standalone backup-ops view retired** (#151). The Backup Operations page in ORBITS (`/backup`,
  #145) replaces it. Removed `jobs/backup-ops-mockup/` and its CI and deploy workflows; the new
  manual workflow `Retire backup-ops view (AWS EKS prod)` deletes its Deployment, Service and
  Ingress in prod. The Commvault pipeline (`cvlt-backup-summary`) keeps running: ORBITS reads
  the tables it loads.

### Changed
- **One Licences panel on Capacity** (#174). Pure Evergreen and Cloud Volumes ONTAP licences share
  one panel with the same term column (dates, then Current / Renew soon / Renew now / Expired with
  days left) and aligned columns; Pure names read "Block - Performance" and "Evergreen Forever".
- **Quieter panel headers, no self-references** (#174). Header asides keep data and chart legends
  only; method and source notes are gone (Needs attention, Analytics, Backup, Capacity Explorer).
  In-app text no longer says "ORBITS" ("monitored" / "not monitored" instead); the brand stays
  in the sidebar and top bar.
- **"Backup operations" is now "Commvault backups"** (#158) in the sidebar, breadcrumb, search
  and page title, so the page says which backup product it covers. The URL (`/backup`) is unchanged.
- **Fleet table with a detail panel, and grouped alerts (#157).**
  - **Fleet:** one filter row (search plus Cloud / Data centre / Vendor / Technology menus with
    live counts, removable chips) and saved views: **Capacity risk** (effective use at or above
    75%), **With alerts**, **Not reporting**, **End of life**.
    - A compact sortable table: array and model, location, health, effective used with an
      inline bar, usable, alerts, last seen.
    - Click a row for a side panel: health and reason, effective use, 12-month used trend,
      capacity facts, and buttons for details, hardware, volumes and the array's alerts.
    - Views and the selected array are in the URL (`/fleet?view=capacity&array=09rw`), and the
      Overview's "Needs attention" items link straight to them.
    - The capacity treemap and the breakdowns by cloud, vendor and technology move below the
      table and still filter it.
  - **Alerts:** **Group repeats** (on by default in the Active view) shows one row per array
    and event. The same event on several components of one array (e.g. an expired certificate
    on six SVMs) is one row marked "6 instances"; expand it to list them.
    - On dev this cuts 1,644 open rows to about 480.
    - Severity is shown with an icon and a label, and the table fits without sideways
      scrolling.
    - Deep links: `/alerts?array=…&severity=…&status=…`.
  - API: `GET /api/v1/alerts` takes `group=event` (Active view only; each row carries
    `component_count`) and `event=<exact name>`.
- **New look and a new Overview (#156).** Every page moves to one visual system: graphite
  surfaces, a single blue accent, Inter for text and JetBrains Mono for array names (both
  bundled with the app), and figures aligned in columns. Status colours are kept for status
  and always come with an icon and a label.
  - **App frame:** a new sidebar with Storage / Backup / Assistant groups, the array count on
    Fleet and the open critical alerts on Alerts, collector status at the bottom, and a search
    box (**Ctrl+K**) that jumps to a page or opens any array's detail. A slim top bar shows
    where you are, plus refresh and the admin lock.
  - **Overview** (was Dashboard) answers "what needs me today":
    - Five key figures: array health mix, effective utilisation and used capacity with
      90-day sparklines, open alerts by severity, and the last Commvault load.
    - A 90-day capacity chart (used against usable) that marks one-day drops in usable
      capacity as likely coverage gaps.
    - A ranked **Needs attention** list built from expiry dates, arrays over their effective
      capacity, critical alerts, Pure licences over reservation and arrays not reporting.
    - Effective use by site, the fullest arrays, collector reach per vendor, grouped expiry
      dates and the Pure Evergreen licence meters.
    - A capacity report (Excel) button.
  - The full array list is no longer repeated on the Overview: it is on **Fleet**. The array
    detail dialog now opens from anywhere and closes with Esc.
- **Sidebar grouped by domain** (#145). The storage pages (Dashboard, Fleet, Volumes, Hosts, Alerts,
  Analytics, Capacity) sit under **Storage**, Backup Operations under **Backup**; Storage AI
  and Settings stand apart at the bottom.
- **Capacity: the 25% reserve is visible, and effective capacity has its own view** (#142).
  - The Capacity Trend (top of `/capacity`) and the Used · Free · Reserve by Platform/Cloud
    bars now split vendor usable into **Used**, **Free (effective)** and **Reserve (25%)**
    (magenta), instead of one "Free" that hid the reserve. The trend tooltip also gives
    effective usable, vendor usable, used % of effective, and how much reserve is in use
    once an array runs past effective usable.
  - New **Effective capacity** card: one bar per platform (plus the whole selection) of used ÷
    effective usable, with the 65% / 75% thresholds and the 100% (= effective usable) mark;
    a row past 100% is eating into the reserve. The level is written out next to the figure.
  - Vendor display names (NetApp, HPE) on these charts; one shared `vendorName` helper.
  - Colours checked with a palette validator on the dark card surface. Frontend only.
- **Capacity colours: amber at 65%, red at 75%** (#141; was 75% / 90%, with 70/85 and 85 in a few
  places). One definition everywhere — Dashboard, Capacity, capacity explorer, Fleet — applied
  to utilisation of effective usable; the trend chart shows both lines. Configurable for the
  API with `CAPACITY_WARN_PCT` / `CAPACITY_CRIT_PCT`. Teams/Datadog capacity alerts
  (`CAPACITY_ALERT_THRESHOLDS`, 80/90/95 of vendor usable) are unchanged.
- **Analytics: Capacity Used removed, Dell hidden** (stakeholder review). Capacity lives
  on the Capacity page. Dell arrays (capacity-only) are left out of the Analytics page's
  vendor dropdown, array list, Top-N ranking and charts (`ANALYTICS_EXCLUDED_VENDORS`);
  they stay on every other page.
- **Capacity: Total Usable up front** (stakeholder review). The slicer view at the top of
  `/capacity` gets a **Total Usable** tile (with free TiB) for the current selection, and
  its By Array table a sticky **Total** row (used, usable, capacity-weighted used %).
- **Dashboard drops the performance columns and tiles** (#138; stakeholder feedback). The array
  table no longer shows IOPS or Latency R/W, and the stat row no longer shows Total IOPS or
  Avg Latency (R); the remaining six tiles re-flow as 2 / 3 / 6 per row (mobile / md / xl).
  Performance stays in the per-array detail panel and on Analytics. Frontend only; no API change.
- **Alert detail shows who resolved it and where it went.** The Status field says
  "by Auto (cleared on array)", because the collector resolves every alert when the array
  stops reporting it; nobody resolves alerts by hand. The Datadog field gives the send
  time and when the recovery was sent, or says the alert wasn't paged. The send time is
  now kept after the recovery: a new `messages.datadog_resolved` column (added at
  startup on both engines) records when the recovery went out, instead of clearing
  `datadog_notified`. A re-opened alert still pages again once its recovery was sent.
  Alerts also carry `datadog_paged`, true for alerts recovered before this change too.
- **Collector status tells the truth: ok / stale / failed, with the real reason** (#132).
  - A run that fetched nothing new (metrics with no capacity, an empty volume list from a
    partial collect, an alert fetch that failed) used to count as success. It is now **stale**:
    stored data is kept as before, and `GET /collectors/status` reports `arrays_stale` and
    `last_warnings` next to `arrays_success` (fresh data only) and `arrays_failed`.
  - Failures say why: each client records a classified `last_error` — DNS did not resolve,
    connection refused / timed out, TLS error, HTTP 401/403 (credentials), other HTTP status,
    no KeePass entry — instead of "Authentication failed" or "Collection returned no data".
    Crashed runs now list their exception in `last_errors` too.
  - HPE: when the FQDN doesn't resolve or answer, the client falls back to the array's
    management IP, then its name (the same fallback NetApp uses).
  - Pure: the REST 2 session is logged out on disconnect (only the v1 session was), so runs
    no longer leave sessions open on the array.
- **Prod runs on AWS Postgres** (`stormart01p`), phase 4 of
  [docs/postgres-migration.md](docs/postgres-migration.md).
  - `deploy/overlays/prod/patch-postgres.yaml` and `deploy/overlays/azure-collector/patch-postgres.yaml`
    set `DB_ENGINE=postgres`, `DB_SCHEMA=orbits` and the interim layout (`stormart."orbits__*"`),
    using the team's `postgres_db_creds` login. Prod EKS fetches it from the in-cluster broker,
    the AKS collector from the on-prem broker.
  - Cutover: collectors paused, data copied from SQL Server (all tables, 30 days of
    `volumes_history`) and verified by row counts, then prod promoted and AKS switched.
  - Rollback: remove the patch from both overlays; SQL Server keeps its data up to the cutover.
- **Storage AI assistant enabled on prod**, with the same settings as dev
  (`deploy/overlays/prod/patch-chat.yaml`): the sandbox LLM proxy, data-dictionary hybrid
  retrieval, the intent router and the answer cache. Prod EKS pods reach the proxy (`:11435`) and
  its KeePass broker (`:2000`); checked 2026-12-01 with a throwaway pod.
- **Dev runs on AWS Postgres** (`stormart01p`), phase 3 of
  [docs/postgres-migration.md](docs/postgres-migration.md).
  - `deploy/overlays/dev/patch-postgres.yaml` sets `DB_ENGINE=postgres`,
    `DB_SCHEMA=orbits_dev` and the interim layout (`stormart."orbits_dev__*"`), using the
    team's `postgres_db_creds` login from the in-cluster KeePass broker.
  - Data copied and verified on 2026-11-30: every table, all of `metrics_history`
    (7.19 M rows) and 30 days of `volumes_history` (119.5 M rows). 32 GB in total.
  - Prod stays on SQL Server.
  - Rollback: remove the patch from the dev kustomization.
  - `copy_mssql_to_pg.py --verify-only` now compares the history tables over exactly the
    time range that was copied.

### Added
- **Switch and filer hardware events on the Alerts page** (#175). A **Switches & filers** source
  next to Arrays lists Cisco/Brocade switch hardware events (module, power, fan, error-disabled
  ports, EEM log events) and 7-Mode filer shelf / disk / aggregate events from the collection
  platform, with the same severity and Active / Resolved / All filters (resolved within 7, 30 or
  90 days). Port events name the monitored arrays and hosts logged in behind the port; switch
  names link to the SAN fabric page. Open critical events with no monitored array behind them
  (today: a powered-down fabric module on cioms0b02) join Overview's Needs attention.
  `GET /san/hw-events`; `/san/summary` gains open hardware counts. Shelf "information condition"
  events, logged as high but cleared within one poll, are Info.
- **Cloud Volumes ONTAP licence term** (#173). The NetApp collector now reads each cluster's
  licence packages from ONTAP (`/cluster/licensing/licenses`); the CVO licence end date (the `cloud`
  package) becomes a lifecycle item, so Overview and the expiring list warn 90 days ahead and go
  critical inside 30. Capacity gains a **Cloud Volumes ONTAP licences** panel (`GET /lifecycle/cvo`):
  licence end, nodes, used of usable and provisioned per CVO. Licensed capacity isn't in ONTAP (it is
  in the NetApp Console's Digital Wallet, which the Console API doesn't yet let ORBITS read).
- **Backups in Overview's Needs attention** (#172). Backups failing three days running with no
  incident raised show as a critical item, ranked just after full arrays, because nobody is working
  on them (7 on dev today). Backup disk libraries near full or filling fast show too (none flagged
  today). Each item opens Backup → Trends scrolled to its table (`?tab=trends&focus=failing`).
- **Snapshot coverage page** (#169). Storage → **Snapshot coverage** answers which volumes have
  no working snapshots, and which applications (and SOX systems) run on them, across Pure,
  NetApp, HPE, Hitachi, Oracle ZFS and Dell Unity (storage-ops platform tables, Postgres only).
  - **Schedule stopped (Critical):** a Pure volume in a scheduled protection group whose last
    snapshot is older than two schedule intervals.
  - **Unprotected (Warning):** a Pure volume outside a scheduled protection group with no recent
    snapshot, an ONTAP volume with snapshot policy `none`, a ZFS share or Unity file system
    without snapshots, or HPE / Hitachi snapshots that stopped (older than
    `SNAPSHOT_STALE_HOURS`, default 48).
  - **No snapshots:** HPE and Hitachi volumes that never had one are counted and listed
    separately, not alerted: those arrays rely on replication and backup.
  - Coverage per vendor, filters (vendor, array, SOX only, search by volume, app or owner), and
    the CMDB apps, environment and owner team of the servers each flagged volume is mapped to.
  - Sidebar badge (schedules stopped), Overview *Needs attention* items (schedules stopped; SOX
    volumes without working snapshots) and a **Snapshots** line in the Fleet array panel.
- **SAN fabric page and host SAN path** (#167). Storage → **SAN fabric** lists fabric alerts from
  the 350 Brocade and Cisco switches, each with the ORBITS hosts and arrays logged in behind the
  port (or the switch).
  - **Alerts:** SFPs past their alarm threshold (Critical) or warning threshold (Warning), on
    Online ports with a login only. MAPS violations of the last 24 h: frame loss and Class 3
    timeouts are Critical, the rest Warning. MARGINAL switch health monitors are Warning. Open
    switch hardware events keep their severity.
  - **Coverage:** share of ORBITS host WWNs logged into the fabric. **Single-fabric hosts** are
    hosts with two or more WWNs whose logins all sit on one fabric (no fabric redundancy).
  - **Host dialog (Hosts page):** new **SAN path** section. Per WWN it shows the switch port it is
    logged into (state, speed, Rx/Tx optics, alerts), its zones, and the array ports zoned with it.
  - **Elsewhere:** sidebar badge (critical count), a Needs attention item for critical alerts on
    ports serving ORBITS arrays, and a **SAN fabric** line in the Fleet array panel.
  - **API:** `GET /api/v1/san/summary`, `/san/alerts`, `/san/hosts?issue=single_fabric|not_logged_in`
    and `/san/path?array=&host=`. 15-min cache, Postgres only. Reads the platform's `brocade_*`,
    `cisco_*` and `ops_switch_hw_event` tables, the array port tables and the Hitachi host-group
    WWNs, all read-only.
- **Backup trends** (#170). Commvault backups → new **Trends** tab, from the Commvault report
  tables in the shared database:
  - **Daily job success rate** since March 2024 (90 days / 1 year / all), the last 30 days'
    average against the 30 before, and the yearly averages.
  - **Disk libraries:** used of capacity per library, the 12-month consumed trend, and a fill
    forecast from a straight-line fit of the last 6 months; flagged at 85% used (95% critical) or
    full within 12 months (6 critical). Libraries no longer reported are listed.
  - **Failing 3 days running:** the subclients Commvault reports failing three days in a row, with
    the client's CMDB applications / SOX and any open backup incident.
  - **Backup incidents:** the ServiceNow incidents the backup pipeline raised, with links, client,
    agent, failure reason and CMDB applications.
  - **Licensed capacity by agent:** this month's capacity per agent and the change since January.
- **Inventory health page** (#166). Storage → **Inventory health** shows, for every enabled
  array, whether the inventory platform's daily probe runners (AWS `aws-eks`, Azure
  `azure-k8s`) reach it (DNS, ports, TLS, latency), and where the storage inventory sheet
  disagrees with the array (code level, serial, model, FQDN, not seen).
  - Rated **Unreachable** (no runner gets through), **Wrong zone** (the runner of the array's
    own collector zone fails but another succeeds: move its zone), or **Sheet drift**.
    Code levels missing from the sheet are informational, not rated.
  - Explains offline arrays: on prod the 6 unreachable arrays (AWS/GCP CVOs with no API port
    open) are offline for network reasons. "Offline but reachable" points at credentials
    or the collector instead.
  - Arrays match their probe target by name, FQDN, short name or IP. A400 cluster entries
    (`<cluster>-mgmt`, the n2 node) match the cluster target.
  - Sheet rows that match no ORBITS array are listed separately.
  - Also: sidebar badge (critical count), a Wrong-zone item in Needs attention, the
    not-reporting item now says how many arrays are unreachable, and a **Network reach**
    line in the Fleet array panel.
  - API: `GET /api/v1/inventory/summary` and `GET /api/v1/inventory?level=` (15-min cache,
    Postgres only). Reads `stormart.inv_target`, `inv_reachability` and `inv_drift`
    (`sheet = 'storage'`, open) read-only.
- **Host paths page** (#165). Storage → **Host paths**: do hosts with storage mapped reach
  their Pure and Hitachi arrays redundantly?
  - **One path** (critical): Pure "Single Controller", or a Hitachi host logged in through a
    single port. **Degraded** (warning): Pure "Uneven" / "Unused Port", or a Hitachi host
    with some registered WWNs not logged in. **No path**: volumes mapped but the host is not
    logged in at all (usually off, standby or a stale definition such as a scaled-away
    Kubernetes node); listed separately as a cleanup / reclaim list, not counted as alarms.
  - Only hosts with volumes mapped are rated. Each host shows its paths, volume / LUN count
    and CMDB environment, apps (SOX first) and owner team; filters for vendor, array, SOX.
  - **Hitachi pool subscription**: provisioned capacity against the pool's logical capacity
    (after data reduction) and its physical capacity, 30-day change, use against the
    array's own thresholds. Warning at `HITACHI_POOL_SUB_WARN_PCT` (85), critical at
    `HITACHI_POOL_SUB_CRIT_PCT` (100) or past threshold 2.
  - Sidebar badge (hosts with one path), Overview "Needs attention" items, Fleet panel lines
    (host paths per array, pool subscription). `GET /paths`, `GET /paths/summary`
    (cached 15 min). Sources: storage-ops platform `pure_dim_host`,
    `hitachi_bridge_host_group_wwn` / `_lun`, `hitachi_dim_port_login`,
    `hitachi_fact_pool_capacity`, `hitachi_dim_pool` (read-only).
- **Apps, owners and SOX across Hosts, Volumes and arrays** (#164). Builds on the CMDB
  context from #147 (environment, owner team, applications, SOX/BIA/critical per host).
  - **Hosts:** filter by CMDB environment (or "Not in the CMDB"), owner team, SOX only and
    "Being decommissioned". Search also matches application and owner team, and the
    Environment / Application / Owner team columns sort. Four tiles (CMDB match rate,
    production servers, SOX servers, servers being decommissioned) toggle their filter.
    Deep links: `/hosts?array=&env=&owner=&sox=1&decom=1&q=`.
  - **Array dialog → Apps & owners tab** (also from a Fleet panel line "N apps · M SOX
    servers"): the servers behind the array's hosts, their apps (SOX first) with the other
    arrays they use, owner teams and environments. Hypervisor-only arrays say so.
  - **Volumes:** an Application column and a CMDB section in the volume details, merged
    from the servers the volume maps to (directly or through a Pure host group). Pure
    volumes mapped only to ESX hosts fall back to their volume-group name, which is usually
    the VM's name.
  - `GET /hosts/cmdb-summary?array_name=&vendor=`: distinct servers by environment, owner
    team and application, with SOX / critical / decommissioning counts (cached 10 min).
  - `GET /hosts` gains `environment`, `sox`, `owner`, `decom`; `GET /volumes` returns `cmdb`.
  - "Being decommissioned" = CMDB status DECOM-SOAK or decommissioned: storage still mapped
    to those servers is a reclaim candidate.
- **NAS quotas page** (#163). Storage → **NAS quotas** lists the tree quotas on the NetApp
  clusters and CVOs (qtrees) and the Dell Unity (trees) that the storage-ops platform collects
  daily; ORBITS collected no quotas before. Worst first, with used vs the hard limit, the last
  30 days' change, the month it fills at that rate and file-count use; filter by status and
  system, search by qtree, SVM, volume or path.
  - Critical at `NAS_QUOTA_CRIT_PCT` (98) of the hard limit or over it, or full within
    `NAS_QUOTA_FULL_CRIT_DAYS` (14); Warning at `NAS_QUOTA_WARN_PCT` (90) or within
    `NAS_QUOTA_FULL_WARN_DAYS` (60). File limits are rated the same way. Soft-only quotas are
    listed but not rated; tracking-only quotas and default rules are counted, not listed.
  - Only tree quotas are read: user and group quotas (which name people) are never queried.
  - The Overview's *Needs attention* and the sidebar count critical quotas; a NetApp or Unity
    array's Fleet panel shows its quotas (both nodes of an A400 cluster match).
  - New `GET /api/v1/quotas/summary` and `GET /api/v1/quotas` (filtered, paged; Postgres only,
    cached 30 min).
  - First run: 2,404 quotas with a hard limit; 16 Critical (2 over their limit, one at 277%;
    one Informatica CVO share full in about 5 days), 48 Warning.
- **Object storage page** (#162). Storage → **Object storage** shows every StorageGRID grid the
  storage-ops platform collects, including **Lumen-GP**, which ORBITS does not monitor (its admin
  nodes are disabled in the inventory): 1.74 PiB of data, 20 tenants.
  - One card per grid: data vs total, share of the licensed capacity, the last 30 days' change
    and the month it fills at that rate, tenants and buckets, ILM backlog and lost objects.
  - Tenants, worst first: used vs quota, 30-day change, the month the quota fills, objects;
    each expands to its buckets (versioning, region, 30-day change). Critical at
    `TENANT_QUOTA_CRIT_PCT` (90) or full within `TENANT_FULL_CRIT_DAYS` (30); Warning at
    `TENANT_QUOTA_WARN_PCT` (80) or within `TENANT_FULL_WARN_DAYS` (90). Tenants without a quota
    (Commvault targets, FabricPool tiers) are not rated.
  - The Overview's *Needs attention* lists tenants over threshold, the sidebar counts critical
    ones, and a StorageGRID array's Fleet panel links to its grid's tenants.
  - New `GET /api/v1/object-storage` (Postgres only, cached 15 min). Tenant descriptions are
    not read.
  - First run: the CRX Archive tenant is at 81% of its quota (Warning); the DDC1 grid grew
    177 TiB in 30 days (Commvault DDC1) and fills around May 2027 at that rate.
- **Capacity since 2020** (#161). The Capacity page has a new panel with month-end used,
  usable and effective usable back to February 2020, for the whole fleet or one array. ORBITS's
  own history starts in June 2026; the earlier months come from the storage-ops platform's daily
  pool capacity (`stormart."FactDailyPoolCap"`, mapped to arrays through `DimStorageFinance`).
  - Each array's history is scaled by the median ratio between ORBITS and the platform over the
    last 30 days, so the series ends at ORBITS's own numbers (HPE usable is ~1.3–1.45× the
    platform's, most other vendors ~1.0).
  - An array is left out, with the reason shown, when it overlaps ORBITS on fewer than 7 days,
    the ratio is unstable, its used and usable factors differ by more than 1.5× (used is counted
    differently), or the scaled history would exceed 115 % used. Smaller overshoots are capped
    at 100 %.
  - Duplicate pool rows are counted once and dates before 2020 dropped. A gap of up to 6 months
    in the source feed is bridged with the last value and flagged (e.g. StorageGRID, Jun–Oct 2026).
  - A yearly table separates like-for-like growth from arrays that first appear in the data
    that year, so onboarding does not read as growth.
  - New `GET /api/v1/analytics/long-history[?array=]` (Postgres only, cached 12 h).
- **Replication health page** (#160). Storage → **Replication** lists every replication
  relationship the storage-ops platform loads into `stormart`, worst first: Oracle ZFS projects
  (`zfs_fact_replication_status`), Pure pod replica links (`pure_fact_replica_link_lag`, each link
  once, from the source side) and HPE Remote Copy groups and links (`hpe_dim_remote_copy_*`,
  `hpe_fact_remote_copy_volume`). Critical when the last update failed, the target is offline,
  the relationship is stopped or the replica is `REPLICATION_LAG_CRIT_HOURS` (24) behind; Warning
  when paused or `REPLICATION_LAG_WARN_HOURS` (6) behind. Filters for status and vendor, search,
  `?array=` / `?vendor=` / `?level=problems` links; arrays open their detail dialog.
  - The sidebar shows the critical count, the Overview's *Needs attention* lists critical
    relationships, and the Fleet detail panel shows each array's relationships.
  - New `GET /api/v1/replication` (Postgres only, cached 30 min; a failing source is named
    instead of hiding the others).
  - First run on prod data: 116 relationships; the paused Pure ebs-captiva link (63 days behind)
    and two ZFS projects on orbfp5587-c2 (41 days, "package/target pool not found") are Critical.
- **Pure1 licensing** (#153). A daily read-only job (`pure1_sync`, collector) reads Evergreen
  subscriptions, subscription licences (reserved vs effective used, on-demand, data reduction)
  and per-array support contracts from the Pure1 API into `pure1_subscriptions`,
  `pure1_licenses` and `pure1_assets`. The Capacity page gets a **Pure Evergreen licences** panel;
  licence, subscription and support end dates join the Dashboard's expiring-soon list; new
  `GET /api/v1/lifecycle/pure1`. Credentials: KeePass `Pure1_API_ORBITS` (App ID) and
  `Pure1_API_ORBITS_KEY` (private key), read from the sandbox broker. On in dev and prod
  (`patch-pure1.yaml`). See `docs/pure1-licensing.md`.
- **Probe external reach workflow** (#152). Manual, read-only: from inside the running
  `usm-collector` pod in EKS prod, EKS dev and the AKS collector it checks DNS, TCP, a verified
  TLS handshake and one unauthenticated HTTPS GET to a given host. No credentials, nothing
  deployed. First use: `api.pure1.purestorage.com`, before building a Pure1 licence collector.
- **Capacity Excel export: By Model and Model x Location sheets** (#150). Capacity per model
  (vendor shown alongside) and per model and site, with the same columns, end-of-life rule and
  filter dropdowns as the other summary sheets. Summary grouping now folds case, so "Primera
  A670" and "primera a670" land in one row.
- **End-of-life arrays count only their used capacity** (#149). An array is end-of-life when it
  is on-prem and its EOSL date (`managed_arrays.eosl_date`) has passed, or when someone switches
  on the new **Phasing out** toggle in Settings → Arrays (new column `managed_arrays.phase_out`,
  added by the collector's migration). Such an array adds its used capacity to every fleet
  capacity total and nothing more: counted usable = used, no reserve taken off it, free = 0.
  Applies everywhere (Dashboard, Fleet, Capacity, Capacity Explorer, daily trend, forecast,
  Excel export, chat); per-array figures and alerts are unchanged. One rule in
  `services/array_lifecycle.py`, carried on `fleet_scope.ArrayState.eol`.
  - Capacity page lists the end-of-life arrays and the free space left out; Capacity Explorer
    gets a Lifecycle slicer (all / exclude end-of-life / end-of-life only); Fleet badges EOL
    arrays and shows their lifecycle in the detail view.
  - `daily_stats` now stores raw vendor usable; the trend applies the rule when read, so past
    days follow today's end-of-life list.
- **Capacity Excel export: filter dropdowns on every sheet** (#149), plus Lifecycle, EOSL date,
  vendor usable and counted usable columns on the Arrays sheet, end-of-life counts and the
  free space left out on the summary sheets, and a note explaining the rule.
- **Chat: hosts by environment** (#148). "How many test hosts vs production?" used to go to
  Text-to-SQL, which has no environment data, and failed after ~90 s. A new vetted intent,
  `hosts_by_environment`, answers in seconds from the CMDB (same lookup as the Hosts page):
  servers with storage on ORBITS arrays, counted once each by environment (Production,
  Test, Development, Decom-Soak), with ESX hypervisors called out and hosts with no CMDB
  match counted separately. Works fleet-wide, per array or per vendor; environments named
  in the question are answered first. A keyword rule sends host questions that name an
  environment here (not to `hosts_on_array`) and keeps other host questions (backups, WWNs,
  volumes, owners) away from it. Routing eval: 66 cases, 49 right, **0 wrong**.
- **Expiring soon, backup coverage and CMDB context from stormart** (#147). Three read-only
  views over data the storage-ops platform and the CMDB already load into `stormart`
  (Postgres only; on SQL Server they fall back or report "unavailable").
  - Dashboard → **Expiring soon**: licences, support contracts, certificates, maintenance and
    end-of-support dates that have expired or are coming up, each marked Expired / Within
    30 days / Coming up. Windows: certificates, licences and support 90 days, maintenance
    180, end of support 365. Sources: `managed_arrays` (EOSL / maintenance) plus
    `storagegrid_dim_grid`, `pure_dim_certificate` and `ontap_dim_certificate` (ONTAP CA
    certs left out; only the newest certificate of a given name counts). A source that
    fails is named on the card instead of hiding the rest. New `GET /api/v1/lifecycle/expiring`
    (cached 30 min).
  - Backup Operations → **Coverage** tab (`/backup?tab=coverage`): every CMDB server that
    has storage from an ORBITS array, and whether Commvault backed it up cleanly within the
    chosen window (1 / 3 / 7 / 14 / 30 days): **Protected**, **At risk** (jobs ran but none
    clean) or **Not backed up**. Filters for environment, SOX / BIA / critical apps and
    status; per-team gap counts. Hypervisors (ESX hosts, VMware / Hyper-V platform servers)
    are excluded because their VMs are backed up by name. New `GET /api/v1/backup/coverage`
    (cached 10 min).
  - Hosts: **Environment**, **Application**, **Owner team** and SOX / BIA / critical flags
    from the CMDB (`CMSHost`, `CMSMal2Server`, `CMSMalApps`, `ASR_SOX_InScope`); the host
    popup shows the full CMDB record and its applications. `GET /hosts` adds a `cmdb`
    object per host and `cmdb_available`. Hosts are matched on the short name (~90 % of
    non-ESX hosts). No people fields are read.
- **Datadog paging history, test event and visible errors** (CIPIPE-1432, #146).
  - Alerts → **Paged only**: each paged alert shows its Datadog state (**Open**,
    **Recovering** = cleared but the recovery event not sent yet, **Recovered**), when it
    was sent and when the recovery went out, and the badge links to the Datadog event.
  - Settings → Datadog → **Send test event** posts one event titled `[TEST]`, tagged
    `test:true`, with status OK (so it opens no work item or ServiceNow incident), and shows
    what Datadog answered: accepted/rejected, HTTP status, event link and the response body.
    New `POST /api/v1/settings/datadog-test` (admin token).
  - Datadog post failures are no longer log-only: the latest outcome is kept in
    `app_settings` (`datadog_last_ok`, `datadog_last_error`) by whichever process sent it,
    returned by `GET /settings/datadog-paging`, and shown in Settings → Datadog and as a
    banner on Alerts → Paged only. Reasons are readable (`HTTP 403: API key not allowed`,
    `Datadog not reachable: connect timeout`, `No API key: …`) and never include the key.
- **Backup Operations is part of ORBITS** (`/backup`, #145). The standalone backup-ops view moves
  into the app: KPIs (jobs, success rate, failures, data protected / written, clients), a
  job-status breakdown, jobs by workload, the average dedupe-savings trend and a sortable
  table of the newest jobs, with window (24 h / 7 / 30 / 90 days), client and status filters.
  A header line shows when the Commvault pipeline last loaded data and, if its latest run
  failed, the error. New read-only APIs: `GET /api/v1/backup/jobs` and
  `GET /api/v1/backup/status`, which read the pipeline's `stormart.cvlt_backupjobsummary` /
  `cvlt_job_runs` tables (SELECT only, cached 2 min).
- **Alerts page: Resolved, Duration and Paged columns.** The list shows when each alert
  resolved (sortable; the column is hidden in the Active view) and how long it was open
  (or has been open so far). A **Paged** column shows a Datadog badge on alerts sent to
  Datadog, with the send time in its tooltip and a link to the event. The **?** on that
  column explains when a ticket is created: an alert pages only if Datadog paging is on
  and it matches the paging scope in Settings → Datadog; Datadog then opens the
  ServiceNow incident, whose number isn't shown in ORBITS yet. A **Paged only** filter
  lists just those alerts (`GET /alerts?paged=true`).
- **Effective usable capacity: a 25% operating reserve** (#141). Every array's vendor usable
  capacity is now also reported as **effective usable** = usable less
  `CAPACITY_RESERVE_PCT` (default 25; 1 PB usable = 750 TB effective). Utilisation %
  and its colours are measured against effective usable (used / effective usable — it can
  pass 100%, shown red); the vendor figure stays alongside.
  - API: new fields next to the existing ones (all unchanged): `effective_usable_bytes` /
    `effective_util_pct` on `/arrays`, `/arrays/table`, `/arrays/{name}`;
    `effective_usable_tb` / `effective_utilization_pct` / `capacity_reserve_pct` on
    `/arrays/fleet-stats`; `effective_usable_tb` / `effective_free_tb` /
    `effective_utilization_pct` on every `/analytics/capacity-breakdown` bucket; per-point
    `effective_capacity_tb` / `effective_utilization_pct` and projection
    `effective_usable_tb` / `effective_headroom_tb` / `effective_days_to_full` /
    `effective_projected_full_date` on `/analytics/daily-trend`; the same plus
    `effective_current_pct` / `effective_projected_pct` on `/analytics/forecast`;
    `effective_util_pct` on top-growers, array-growth and fleet-overview (+ `cap_effective`);
    `capacity_reserve_pct` on capacity-history. New `GET /analytics/capacity-policy`.
  - UI: Capacity shows **Usable (vendor)** and **Effective usable (−25%)** tiles, an
    effective-usable column in the breakdown tables, an effective-usable line on the trend
    charts, and headroom / projected-full / forecast against effective usable. Dashboard,
    Fleet and the capacity explorer show utilisation of effective usable. An info tooltip
    explains the reserve. The Excel export gains effective-usable and effective-util columns.
  - One backend definition (`app/services/capacity_policy.py`), one frontend definition
    (`frontend/src/utils/capacity.ts`).
- **Datadog paging control panel** (#137). New **Settings → Datadog** tab holding the
  paging switch, a new **paging scope** and the severity overrides. The scope picks
  which vendors page in which data centre or cloud (vendor × DC/CSP matrix, with
  array and active-alert counts per cell), which severities page (critical/warning),
  and mute rules for alerts that must never page. Until a scope is saved nothing
  pages. **Validate API key** checks the Datadog key without sending an event.
  The key comes from the KeePass entry `DataDog_API_Key` (`DATADOG_CRED_KEY`; was `Datadog`).
  Guide: `docs/datadog-paging.md`.
- **Datadog on in prod, off in dev** (#137). `DATADOG_ENABLED=true` for prod EKS and
  the AKS collector (`patch-datadog.yaml`); dev stays off. Paging still starts only
  once the switch is turned on in the UI.
- **Prod admin token from the deploy** (#137). `deploy-prod.yml` creates `usm-secrets`
  from the GitHub secret `ORBITS_ADMIN_TOKEN` and restarts the pods when it changes.

- **Collector zones: each array is polled by exactly one collector.** Until now the AWS (EKS) and
  Azure (AKS) collectors both polled every array. EKS timed out on the ~30 arrays it can't reach,
  both wrote the same rows, and the fleet-wide jobs (daily stats, cleanups, inventory sync,
  capacity alerts) ran twice.
  - New `managed_arrays.collector_zone`; empty = home zone `aws`.
  - New `COLLECTOR_ZONE` setting: `aws` on EKS, `azure` on AKS.
  - Only the home zone runs the fleet-wide jobs.
  - Set an array's zone via `PUT /arrays/managed/{name}`.
  - Routing and the `azure` list are in `docs/SIP-deployment-architecture.md` §3.
- **Postgres: interim table layout, so dev can move before the new schemas exist.**
  Only the database owner can create schemas in `stormart01p`, but the team's `stormart`
  login can create tables in the `stormart` schema.
  - With `PG_TABLE_SCHEMA=stormart` and `PG_TABLE_PREFIX=orbits_dev__`, ORBITS keeps its
    objects as `stormart."orbits_dev__<table>"`. The translator maps the code's
    `orbits_dev.<table>` there and aliases it back to the short name. The generated DDL,
    views, collation and copy tool use the same settings.
  - `scripts/pg_move_to_schema.py` later moves everything into the real schema with
    metadata-only `ALTER … SET SCHEMA` + `RENAME` in one transaction (dry run by default).
- **Postgres support, off by default (phase 1 of the move to AWS Postgres)**. Plan:
  [docs/postgres-migration.md](docs/postgres-migration.md).
  - `DB_ENGINE=postgres` points the app at the AWS RDS `stormart01p` instead of SQL Server.
  - The app's T-SQL is translated at runtime (`app/db/pg_compat.py`, sqlglot, cached per
    statement), with fixes for dates (UTC everywhere), the 5 boolean columns,
    `OUTPUT INSERTED`, the 1900-01-01 bucketing idiom, NUL characters, and
    `dbo` → `stormart`. Procedural T-SQL is refused rather than guessed.
  - The Postgres schema is generated from the live SQL Server catalog
    (`scripts/gen_postgres_schema.py`). ORBITS gets its own `vw_cms_*` views over the
    shared `stormart` CMS tables (`scripts/gen_postgres_cms_views.py`), keeping the
    columns the chatbot knows. A collation keeps paged lists sorted like SQL Server.
  - `scripts/copy_mssql_to_pg.py` copies the data (volume history limited to 30 days) and
    verifies row counts. `scripts/pg_smoke.py` runs every endpoint on both engines and
    compares the results.
  - The settings save (T-SQL `MERGE`) and the chat-example insert (`IF NOT EXISTS`) are
    rewritten in SQL that runs on both databases.
  - New settings: `DB_ENGINE` (default `mssql`), `PG_HOST`, `PG_PORT`, `PG_DATABASE`,
    `PG_SSLMODE`, `PG_CRED_KEY`, `PG_SOURCE_SCHEMA`, `PG_POOL_MAX`. New dependencies:
    `psycopg[binary,pool]`, `sqlglot` (pinned).
- **Storage AI: answers stream as they're written** — new `POST /chat/stream`
  (Server-Sent Events). The chat UI shows each step (matching, writing SQL, running
  the query, writing the answer), then the SQL, then the answer word by word. A
  heartbeat every 10 s means slow CPU answers no longer hit the 120 s proxy timeout:
  that only applies to silence now. Falls back to `POST /chat` if streaming is
  unavailable. nginx (`frontend/nginx.conf`, `deploy/base/nginx-configmap.yaml`) has
  an unbuffered location for the stream.
- **Storage AI: similar-question cache (dev)** — Text-to-SQL questions that closely match
  one answered in the last 15 min reuse that answer (0.0 s). Questions that match an
  answer rated 👍 at any age re-run its SQL for fresh data (3 s instead of ~80 s).
  "Closely match" means cosine ≥ 0.93 *and* the same arrays, vendor, period, numbers and
  contrast words, so "over 80%" never reuses "over 90%". Sources rated 👎 are never
  reused. Backed by `USM.chat_log`, so it's shared by every backend process. New
  settings: `CHAT_ANSWER_CACHE` (off by default, on in dev), `CHAT_ANSWER_CACHE_TTL_S`,
  `CHAT_ANSWER_CACHE_SIM`.
- **Storage AI: the suggestion buttons answer instantly** — new question types
  `fleet_capacity`, `capacity_by_vendor`, `peak_iops` (1–90 days, fleet or one array)
  and `uptime` cover the six suggestions on the empty chat screen, which used to take
  80–100 s through Text-to-SQL. Current-value types (busiest, latency, fullest, …) no
  longer answer questions about a past period: "busiest this week" becomes the 7-day
  peak, and the others go to Text-to-SQL. Routing eval: 42/59 right, 0 wrong.
- **Storage AI: 👍/👎 feedback that teaches the assistant** — every answer is logged
  (new additive `USM.chat_log`, with how it was routed) and gets 👍/👎 buttons. After
  a 👎 the user can pick the question type they wanted. That phrasing is saved
  (`USM.chat_intent_examples`), so the next time it's answered directly with no model
  change. A bare 👎 is only recorded. Picking another type, or "none of these", stops
  that phrasing from routing to the wrong type again. New API: `GET /chat/intents`,
  `POST /chat/feedback`, `GET /chat/feedback?only=down|fallthrough` (review misses),
  `GET /chat/examples` and `DELETE /chat/examples/{id}` (retire a learned phrasing).
  Chat responses now include `id` and `route`.
- **Storage AI: instant answers for common questions (dev)** — a new intent router
  (`app/services/chat_intents.py`) answers 16 common question types with vetted
  queries and templated answers instead of free-form Text-to-SQL. Types: fastest
  growing/shrinking arrays, volume growth on an array, fullest / most free, latency,
  IOPS, EOSL, open alerts, unhealthy arrays, hosts or volumes on an array, data
  reduction, array counts, arrays by site, one-array summary. Questions are matched
  to example questions by embedding similarity. Borderline matches go to a tiny
  LLM chooser, and anything else falls through to Text-to-SQL as before. The answer's
  `sql` field shows `-- vetted query · intent=…`. "Which array is growing the most?"
  went from a timeout to a few seconds. New settings `CHAT_INTENT_ROUTER` (off by
  default, on in dev), `CHAT_INTENT_ACCEPT`, `CHAT_INTENT_CONSIDER`,
  `CHAT_INTENT_MARGIN`. Routing eval: `backend/eval/chat_intents.json`.
- **Storage AI: embedding retrieval for the data dictionary (dev)** — the chat picks
  the dictionary entries it adds to the prompt by meaning, not just keywords, using
  `nomic-embed-text` on the sandbox Ollama. New `CHAT_RETRIEVAL`
  (`keyword` | `embedding` | `hybrid`), `CHAT_HYBRID_WEIGHT`, `CHAT_EMBED_TIMEOUT`;
  embedding modes fall back to keyword automatically. On a 34-question eval
  (`backend/eval/`), recall went from 59% (keyword) to 95% (hybrid), and from 21%
  to 89% on paraphrased questions. Enabled on dev only (`CHAT_USE_DICTIONARY=true`,
  `hybrid`); base/prod defaults unchanged. New **Ollama model bundle** workflow
  brings models to the sandbox, which can't reach the Ollama registry.
- **Storage AI on Kubernetes (dev)** — the chat assistant is enabled on dev k8s and
  uses the sandbox LLM (`qwen2.5:3b`) until cloud compute exists. A new authenticated
  proxy (`docker/ollama-proxy/`) fronts the sandbox Ollama on `:11435`: bearer token
  required, inference + read-only endpoints only (pull/delete/push refused), Ollama
  itself stays on loopback. The token lives only in KeePass (`SIP_Ollama_Proxy_Token`);
  the proxy and the backend both read it from there. New settings `OLLAMA_API_KEY`,
  `OLLAMA_CRED_KEY`, `OLLAMA_KEEPASS_URL`; `/api/v1/chat/status` reports
  `unauthorized` when the proxy rejects the token. Prod follows after dev checks out.
- **Unified array health** — every array now reports one of four statuses:
  **Healthy** (green), **Warning** (yellow), **Critical** (red), **Offline** (gray,
  replacing "unknown"), with a short reason in the status tooltip (new
  `metrics_current.health_detail`). Each vendor's metrics collector rolls up its
  documented current-state endpoints: Pure controllers/hardware/drives (REST 2.x);
  ONTAP node health, node state + FRUs, broken disks, shelf errors, HA
  takeover-possible and health-monitor alerts (the checks NetApp Harvest runs);
  HPE node membership, failed capacity and port link state; Hitachi
  `components/instance` (VSP F900); Oracle problems, chassis, cluster takeover and
  pool state; Dell Unity system + storage-processor health; StorageGRID grid health
  + disconnected nodes. Offline = no fresh collection for
  `HEALTH_OFFLINE_AFTER_SECONDS` (default 30 min), and enabled arrays that have
  never reported now appear as Offline instead of being missing. Alerts are not an
  input — four vendors' alert feeds are event logs and would keep a fixed fault red
  for days. Dashboard status pills, filter and sort use the four states.
- **Hardware wireframe** — a new **Hardware** tab in the array drilldown draws the
  array's physical layout: one card per enclosure (chassis, controller/node,
  shelf, cage, drive box, DPE/DAE, grid site) with every drive bay, port (grouped
  by protocol), controller, PSU, fan, battery, DIMM/CPU and module coloured by
  health — green/yellow/red, gray for unknown, dashed outline for empty bays and
  unused ports — plus per-type counts, a hover details panel (capacity, speed,
  model, mode…), a "needs attention" list and an issues-only highlight. Built from
  each vendor's hardware endpoints (Pure `hardware`/`drives`, ONTAP nodes+FRUs /
  shelves+bays / disks / ports, HPE `/disks` cages + `/ports`, Hitachi
  `components/instance`, Oracle chassis details + NICs, Unity DPE/DAE/disk/port/
  PSU/fan/LCC/IOM/memory/battery, StorageGRID `node-health`). Collected every
  metrics cycle into the new `hardware_inventory` table; served at
  `GET /arrays/{name}/hardware`.
- **backup-ops** (`jobs/backup-ops-mockup/`) — a standalone, on-network **Backup
  Operations** view for SIP (the platform's first Backup Operations capability):
  KPI tiles, a job-status donut, a jobs-by-workload panel, and a
  filterable/sortable job table. A small Python read-only web app (stdlib HTTP
  server) serving the page plus `/api/jobs` — **live, SELECT-only** queries over
  `stormart.cvlt_backupjobsummary`. Runs in the prod namespace
  `storage-mgt-tools-na` next to `cvlt-backup-summary` (the only place `stormart`
  is reachable), reusing that pipeline's Postgres creds read-only. Separate from
  the SIP app: own image `ghcr.io/apythoneer/backup-ops-mockup`, own path-filtered
  CI, own manual deploy on the `eks-prod` runner, exposed at
  `backup-ops.eks-cm-svcs-prod-ue2.aws.corp.intranet` so it can be demoed on the
  corp network (claude.ai is blocked). The job table includes a **Job ID** column;
  the KPI row carries a **Data Written** tile (`sum(media_size_gb)`) and there is an
  **Average Dedupe Savings %** line chart (`avg(dedup_savings_pct)` bucketed hourly
  in the 24h view, daily otherwise). The Commvault `*_gb` columns are byte-scaled
  (confirmed with PJ), so all data sizes are formatted from bytes.
- **cvlt-backup-summary service** (`jobs/cvlt-backup-summary/`) — standalone,
  separate from the SIP app. Containerises PJ's Commvault backup-job pipeline as a
  nightly `CronJob` (Commvault report → AWS RDS `stormart` Postgres → Datadog
  failure/resolution events; ships suspended until validated) plus an always-on
  health service exposing `/`, `/health`, `/status`, `/ping` with live
  Commvault/Postgres/Datadog connection checks and last-run/uptime. Own image,
  path-filtered CI, and a manual deploy workflow on the `eks-prod` runner.
  Temporary ownership — handoff plan in `docs/cvlt-backup-handoff.md`.
  Credentials use a self-renewing Commvault `token`+`refresh_token` pair persisted
  on a writable PVC (`cvlt-backup-var`), seeded once from a Secret by an
  initContainer — the script renews and rewrites it in place on each 401.
- **Chatbot data dictionary (`usm_dictionary`)** — foundation for the chatbot
  performance program (SCPSB-946, item 1 "tag the data"). A new additive
  `USM.usm_dictionary` table + a git-versioned seed
  (`app/services/dictionary.py`) describing core tables/columns with units and
  the synonyms users actually type. `build_system_prompt()` can inject the
  most-relevant entries as schema-linking context, gated behind
  `CHAT_USE_DICTIONARY` (**default off** — no prompt change until an eval set
  confirms no regression to forecasting/analytics). Retrieval is keyword-based
  today and is the drop-in seam for pgvector cosine similarity after the
  SCPSB-1022 Postgres cutover.

### Added
- **cvlt-backup-summary credential rotation** — `deploy-cvlt-backup.yml` gained a
  `reseed` input that recreates the `cvlt-backup-secrets` Secret from a freshly
  updated `CVLT_SECRETS_JSON` and wipes the PVC so the init container re-seeds the
  new token+refresh pair (the PVC otherwise keeps the old file). Needed because a
  stale seed pair fails Commvault auth (401 on report, 500/errorCode 101 on renew).

### Changed
- **Renamed SIP → ORBITS** (Observability & Reporting for Backup, Infrastructure,
  Telemetry & Storage). New name in the UI (logo, header, page title, dashboard), the
  API title, `APP_NAME`, the README and the docs. New addresses on the platform wildcard
  DNS and certificate: `orbits.eks-cm-svcs-nonprod-ue2.aws.corp.intranet` (dev) and
  `orbits.eks-cm-svcs-prod-ue2.aws.corp.intranet` (prod). The old `sip.…` hosts stay on
  the ingress and the frontend nginx answers them with a **308 redirect** to the same
  path on `orbits.…`, so bookmarks, links and API clients keep working (308 keeps POST
  bodies). Internal names are unchanged: `usm-*` images/services, the `USM` schema,
  namespaces, `app.kubernetes.io/part-of: sip` labels (Deployment selectors can't
  change in place), KeePass entries and the `sip_` API-key prefix. The dev nginx config
  also gains the unbuffered `/api/v1/chat/stream` location it was missing.
- **Storage AI: answers finish inside the 120 s timeout** — free-form Text-to-SQL
  skips the SQL self-correction call after `CHAT_FIX_BUDGET_S` (50 s) and the LLM
  narration after `CHAT_NARRATE_BUDGET_S` (80 s), instead of running on after the
  client has given up and holding a chat slot. The sandbox Ollama now runs with
  `OLLAMA_NUM_PARALLEL=2` and `OLLAMA_CONTEXT_LENGTH=8192`. The ~4.1k-token SQL
  prompt had filled the 4k default, so the prompt cache never worked: reading the
  prompt took 73 s cold and now takes 0.1–12 s cached.
- **cvlt-backup-summary schedule moved to hourly daytime** — the CronJob now runs
  `0 7-15 * * *` in `America/Denver` (07:00–15:00 Mountain, 9 runs/day) instead of
  once at 13:00 UTC. Backups run overnight where failures are expected and
  auto-retry; evaluating/ticketing then is noisy, so the pipeline runs across the
  settled business day. Pinned to the window's own timezone so Kubernetes handles
  MST/MDT. (Hourly re-ingests the same 24h window each run — the
  `cvlt_backupjobsummary` INSERT must upsert on `job_id`; flagged for PJ.)

### Fixed
- **Collector data correctness: Hitachi, Oracle ZFSSA, Pure, HPE** (#130).
  - Hitachi: LDEVs are paged (`headLdevId` + `count`, `ldevOption=defined`) and empty slots
    (`NOT DEFINED`) are always dropped. The old unfiltered fallback stored ~7,800 zero-size
    phantom volumes per VSP (38,692 rows) and never saw LDEVs above ID 8191 (HVDNP5409: 3,587
    real LDEVs up to ID 65279). A run that pages to the end replaces the inventory even when it
    is smaller; an incomplete run keeps the stored rows. DP volumes report used space from
    `numOfUsedBlock` instead of 100 % used. Pool used = total − available (the integer
    `usedCapacityRate` was off by up to 0.5 %, ~8 TB on HVDNP5409); data reduction = logical
    used / physical used (2.01:1 on HVDNP5409, was always 1.0).
  - Oracle ZFSSA: a head whose pools are all served by its cluster partner records 0 capacity,
    flagged `controller_status='standby'`, instead of keeping its last 437–547 TB (which double
    counted the partner), and drops its volume rows. A complete listing passes the shrink guard,
    so a takeover/failback no longer freezes the old volume set. A pool detail that fails leaves
    capacity unknown (kept) rather than under-reported. `compressratio` is in hundredths: 722 is
    now 7.22x, not "722:1".
  - Pure: read and write bandwidth were swapped (v1 `input_per_sec` is bytes written).
  - HPE: system volumes (`.srdata`, `.mgmtdata`, `.shared.*`, `policies.system`) are no longer
    inventory; `snapshots` (snapshot space, bytes) and `created` are stored.
  - Volumes page: the `snapshots` column is snapshot space, shown as bytes ("Snap Space"); "—"
    when a vendor doesn't report it.
  - One-off scripts, dry run by default: `backend/scripts/cleanup_hitachi_phantom_ldevs.py`
    (`--history` also cleans `volumes_history`) and `backend/scripts/backfill_oracle_compressratio.py`.
  - CI runs every `backend/tests/test_*.py`.
- **Volume saves retry on database deadlocks.** Collectors save many arrays' volumes in
  parallel, and SQL Server picks deadlock victims ("rerun the transaction"). On 2026-12-01 the
  AKS collector lost 11 of its 12 3PAR volume saves this way. A volume save that deadlocks is
  now retried up to 3 times with jitter; the victim's transaction is rolled back whole, so a
  re-run is safe. Alert saves are never retried (they can send notifications).
  - **Volume saves also run one at a time per collector.** With the retry alone, the AKS
    collector still lost 6 of 12 3PAR saves: all 12 started within a second and kept
    deadlocking each other. Collection stays parallel; only the short database write is
    serialised. The retry still covers collisions between the EKS and AKS collectors.
- **Pure alerts on Postgres (dev).** The alert upsert failed on every Pure array
  (`column "resolved" is of type boolean but expression is of type integer`), so dev's Pure
  alerts stopped updating after the switch. The translator now converts
  `bitcol = CASE … THEN 1 ELSE 0 END` to booleans, and types parameters used only in
  `? IS [NOT] NULL`. Prod (SQL Server) is unaffected.
- **Collectors no longer get OOM-killed: memory limit 1 GiB → 2 GiB** (request 512 → 768 MiB)
  in `deploy/base/collector.yaml`. The prod EKS collector was OOM-killed 36 times in 9 days and
  the AKS one 71 times in 10 days, losing work mid-cycle. Quota headroom checked: prod
  8,064/20,000 Mi, dev 5,856/10,000 Mi, AKS 1/20 GiB.
- **Azure arrays' health on prod (operational fix, 2026-11-30).** The AKS azure-collector was
  still on its Oct 19 image (`6d628c5`), before the health checks (#104/#105) and the Pure
  name fix (#106). Every Azure Pure CBS array failed (bare hostnames don't resolve in
  Kubernetes), and the rest wrote no health timestamp, so the dashboard showed them
  offline. Its deploy path is broken (the `azure-prod` runner is offline, and the
  kubeconfigs pin a copy of the corporate issuing CA that expired 2026-11-04), so it was
  updated by hand from the sandbox to prod's image `7014741` with 2 GiB.
  - Now all 18 Azure arrays report healthy on prod, health-checked within minutes.
  - Prod's offline count went from 22 to 9: the GCP and AWS DR CVOs and the StorageGRIDs,
    which are genuinely unreachable or missing credentials.
  - The "expired" Pure CBS tokens (`cus-01`, `eus2-02`, `eus2-03`) were the hostname bug,
    not the tokens.
- **Storage AI on Postgres** (found while auditing the AI features after dev moved):
  - **Text-to-SQL was rejected on Postgres.** The safety filter only allowed schema `USM`,
    and the model correctly writes `orbits_dev`. It now allows the configured `DB_SCHEMA` too.
  - **The safety filter now checks unqualified tables.** It used to check table names only
    when a schema was given. An unqualified name resolves to the login's default schema:
    `dbo` on SQL Server, and on Postgres the shared `stormart` schema with other teams'
    tables, including personal data. Every table must now be on the allow-list. The
    translator also maps unqualified ORBITS names to ORBITS' own tables, never the stale
    `stormart` copies.
  - **The 10 s cap on LLM-written SQL (`CHAT_QUERY_TIMEOUT`) was silently ignored on
    Postgres.** It used `pyodbc`'s `connection.timeout`. The Postgres cursor now exposes
    `connection`, and the timeout becomes `SET LOCAL statement_timeout` for that
    transaction only. Tested: a 15 s query is cancelled at 10.3 s, and the pool keeps its
    60 s default.
  - **Text joined with `+` failed on Postgres in model-written SQL.** Chains only had
    their outermost `+` converted (`'%' + name + '%'`), and `N'…'` strings weren't
    recognised as text. A separate bottom-up pass now converts every `+` that has a text
    side to `||`, while arithmetic stays `+`.
  - On Postgres, the collector prefetches the Postgres login instead of the SQL Server
    secret, and `/settings` reports the Postgres server.
  - Verified with the real model on dev's Postgres data: 12 different Text-to-SQL questions
    ran, and the 2 failures were the model's own mistakes (an invented column; Python
    code for an off-topic question). The chatbot's self-correction step handles those on
    either database. The vetted question types score 42/59 routed with 0 wrong, the same
    as on SQL Server.
- **`/analytics/top-volume-growers` no longer times out** (500 after 60 s on SQL Server, 30 s on
  Postgres). It numbered every `volumes_history` row in the window
  (`ROW_NUMBER() OVER (PARTITION BY …)`, ~120 M rows per 30 days) to find each volume's
  first sample. Now each current volume does one `MIN(collected_at)` index lookup. Same
  result; 30 days fleet-wide in ~5 s on both engines, one array in 0.1–0.3 s.
- **Storage AI: capitalised questions missed the intent router, and EOSL/retired
  questions got wrong SQL** — the embedding is case-sensitive, so "any arrays past
  EOSL?" scored 0.76 instead of 0.95 and fell through to Text-to-SQL. That SQL filtered
  on a non-existent `disposition = 'Retired'` and answered "no results", when 2 active
  arrays are past EOSL. Questions are now lower-cased before routing (routing eval: 36 →
  38 of 52 right, still 0 wrong). The dictionary and schema prompt list the real
  `disposition` values (`Current` / `Decomming` / `Decommissioned`) and the
  `monitoring_status` values, and state that "slowest" means highest latency.
- **Pure arrays never collected on Kubernetes (0/25 "Authentication failed")** —
  `PureClient` connected to the bare array name (`https://psompa03b/…`), which
  only resolves where the resolver searches `corp.intranet` (the on-prem host).
  It now tries the array's FQDN, then management IP, then the name — the same
  fallback the NetApp/StorageGrid clients use — from `managed_arrays`, and stops
  at once if the array rejects the API token.
- **Array health flip-flopped and Offline was timezone-dependent** — two collector
  instances write the same `metrics_current` rows (on-prem in MST, cloud pods in
  UTC, the latter still on older code), so `array_status` was overwritten with
  the old vocabulary every cycle, and `collected_at` (a naive local timestamp)
  made a UTC API see every MST-written row as 7 h old → Offline. Health now uses
  `health_state` + `health_checked_at`, written only by the current collector and
  stamped on the **database clock** (`SYSUTCDATETIME()`), compared with the DB
  clock at read time. Rows not yet checked fall back to the old fields with a
  timezone-tolerant age.
- **Array health was hardcoded or never read** — HPE, Oracle and Hitachi always
  wrote `healthy`; NetApp called `/api/cluster/nodes` without `fields`, so node
  health was never returned and fell through to `healthy`; Dell mapped Unity
  `UNKNOWN` (0) to healthy and `MINOR` (15) to critical; Oracle silently skipped
  degraded/faulted pools. All now derive status from live component state (see
  *Unified array health* above).
- **cvlt-backup-summary ETL crashed on every run after the first** — the credential
  Secret mounts read-only (`0400`) and the init container's `cp` preserves that
  mode, so `secrets.json` lands on the PVC read-only. The pipeline script backs it
  up to `secrets.json.bak` at import time; the first run creates `.bak` fresh (fine)
  but it inherits `0400`, so the second run's `shutil.copy` can't overwrite the
  read-only `.bak` and the job dies with `PermissionError` before doing any work
  (and a token renewal, which rewrites `secrets.json`, would fail the same way).
  Only surfaced now because every prior successful run was the first on a freshly
  seeded PVC. The `seed-secrets` init container now `chmod 0600`s `secrets.json`
  (and any existing `.bak`) every start. Without this the new hourly CronJob would
  succeed once then fail the rest of the day.
- **cvlt-backup-summary health endpoint 500'd once a run was recorded** — `last_run`
  surfaces `EXTRACT(EPOCH …) AS duration_s`, a psycopg2 `Decimal`, which
  `json.dumps` can't serialize; `/health` therefore threw before responding and the
  health pod stayed `0/1` NotReady (blocking the deploy) the moment the first row
  landed in `cvlt_job_runs` — not a credential/secret problem. Cast `duration_s` to
  float and added a `json.dumps` default that coerces `Decimal`/`datetime` so the
  health endpoint can never 500 on serialization again.
- **cvlt-backup-summary reseed deadlocked on the PVC** — the reseed PVC delete hung
  on the `kubernetes.io/pvc-protection` finalizer (leftover completed/failed job
  pods still referenced the claim), which `|| true` masked; `apply` then couldn't
  recreate the `Terminating` claim, and the bound-check passed falsely because a
  `Terminating` PVC still reports `phase=Bound`. The reseed step now deletes the
  pinning Jobs/pods first, waits for the PVC to actually disappear (failing loudly
  if it can't), and the bound-check also requires an empty `deletionTimestamp`.
  Added `ttlSecondsAfterFinished: 1800` to the Job template so finished pods
  self-clean (also curbs orphaned pods), and raised the health rollout timeout to
  240s for slow ADOT-sidecar pod termination.
- **cvlt-backup-summary ETL pod blocked by the namespace ResourceQuota** — the
  `seed-secrets` initContainer had no `resources` block, so `storage-mgt-tools-na-rq`
  rejected pod creation (`must specify limits.memory for: seed-secrets`) and the
  Job never got a pod (which also left the PVC without a first consumer). Added a
  tiny requests+limits block to the initContainer. This was the actual blocker
  behind the ETL never running.
- **cvlt-backup-summary PVC moved from EBS to EFS** — `ebs-sc`
  (`WaitForFirstConsumer`) never bound on the prod cluster, so the nightly ETL
  pod sat `Pending` until the Job's `activeDeadlineSeconds` killed it
  (`DeadlineExceeded`) and no run ever completed. The PVC now uses
  `efs-prometheus-sc` (EFS access-point, `Immediate` binding); `deploy-cvlt-backup.yml`
  auto-migrates an existing unbound `ebs-sc` PVC and verifies the PVC is `Bound`
  before proceeding.
- **Prod-deploy ghcr image-provenance guard** (`deploy-prod.yml`) — the check now
  sends the OCI/Docker manifest `Accept` media types (ghcr serves a buildx OCI
  image index, which a bare request can't read) and is non-fatal, so it can't
  false-block a promotion whose images actually exist.
- **Alerts: stable ids, one severity scale, no flapping; volume notes survive collection**
  (#131).
  - Oracle and Dell alert ids used Python's per-process `hash()`, so every pod restart re-inserted
    every open alert under a new id, resolved the old row and re-notified Teams. Both now use a
    stable md5 id (as Hitachi/StorageGRID do). On the first run an open row stored under the old
    id is re-keyed (matched on array + event + opened), so the switch causes no duplicate burst.
  - Oracle `opened` was a JavaScript date string the recency gate couldn't parse, so old problems
    passed it; it is stored as ISO UTC now (and the gate also reads the old format).
  - Pure alerts come from REST 2 `alerts?filter=state='open'`. The v1 `message` list is the alert
    history (psompa03b: 60 listed, all closed, oldest 2022), which is why 822 Pure alerts showed
    open and 3 had ever resolved; those close on the first run. Ids carry over (v2 `name` = v1 id).
  - Dell: alerts filtered `state ne 2`, newest first, up to 2,000; severity read with Unity's real
    enum (4 = WARNING), so the "software older than 180 days" warning is no longer critical.
  - Hitachi (DKC/CTL1/CTL2) and StorageGRID (alarms/alerts): when one source fails, only the
    sources that answered resolve their own rows — no more resolve/reopen/re-page cycles.
  - One severity scale for all vendors (`alert_utils.normalize_severity`): critical / emergency /
    alert / fatal → critical; major / minor / error / warning / degraded → warning; notice / info
    → info. Changes: Oracle and StorageGRID `minor` and NetApp EMS `warning` are now warning (were
    info).
  - Volume notes moved to a `volume_notes` table (created at startup on SQL Server and Postgres;
    any notes left in `volumes_cache` copied once). The Dell/Hitachi/HPE/Oracle volume saves
    delete and re-insert their rows every 30 minutes, which erased every note.

### Changed
- **Azure collector uses the on-prem USM KeePass directly** — the `azure-collector`
  overlay no longer deploys an in-AKS `keepass-broker` or needs `keepass-kdbx` /
  `keepass-master` secrets; the collector's `KEEPASS_URL` points at
  `usodclpsandadm1:2000` (reachable from AKS pods). Removes the Krunal-secret
  dependency for the Azure satellite.

### In progress
- **Chatbot performance program** — a data-dictionary / semantic layer + pgvector
  RAG (SCPSB-946), explicitly guard-railed to not affect capacity forecasting or
  analytics that share the model/DB (`docs/chatbot-performance.md`).
- **SQL Server → AWS Postgres:** application repoint (driver + SQL dialect +
  `sslmode=require`) + cutover; connectivity to `stormart01p` is proven from pods.
- Stable ingress for the prod/dev dashboards (currently port-forward).

---

## [3.5.0] — 2026-10-13 — Multi-CSP deployment & local-only chat

### Removed
- **DGX chat backend (POC)** — removed the off-network DGX / `qwen3:30b` second
  chat backend and its Cloudflare Access wiring from the chat service, API,
  frontend toggle and compose (`CHAT_DGX_*`, `CF_ACCESS_*`). It was a benchmark /
  POC; chat is now **local-only** (`qwen2.5:3b` via Ollama), so no chat path leaves
  the host.

### Fixed
- **Frontend crash-loop on the rootless nginx image** — the `nginx-unprivileged`
  switch (#68) `COPY`'d the config as root, so the uid-101 runtime user could not
  read `/etc/nginx/conf.d/default.conf` (`[emerg] Permission denied`), crash-looping
  the container. Fixed with `COPY --chown=nginx:nginx`. Surfaced on the first real
  run of that image (the on-prem sandbox deploy).

### Added
- **AWS prod deployment (EKS `c-5zsl4`)** — `deploy/overlays/prod` is the **full
  app** (backend + collector + frontend) on the AWS backbone, namespace
  `storage-mgt-tools-na`, deployed by `deploy-prod.yml` on `prod`-branch promotion
  (guards that the image exists in ghcr first), gated behind a `production` GitHub
  Environment (required-reviewer approval).
- **In-cluster prod runner** (`deploy/runner/eks-prod-runner.yaml`) — a self-hosted
  GitHub Actions runner (`eks-prod`) deployed as a pod in the dev EKS cluster — the
  only vantage point that reaches both GitHub and the prod Rancher (the nonprod EC2
  is firewalled off prod). Mounts the prod kubeconfig; PAT-registered. Bring-up
  runbook: `docs/SIP-prod-runner-setup.md`.
- **Azure collector satellite (AKS)** — `deploy/overlays/azure-collector` runs the
  **collector only** on AKS `c-jmkcx` (the 18 Azure arrays are reachable only from
  inside Azure), writing back to the central DB. Collector + in-namespace
  `keepass-broker` are hardened for Azure Policy / Gatekeeper (non-root,
  readonly-rootfs, drop caps, no SA-token automount; verified via server-side
  admission dry-run). Deployed by the `azure-prod` runner
  (`.github/workflows/deploy-azure-collector.yml`), which preflights the
  `keepass-kdbx`/`keepass-master` secrets. Needs those secrets in the namespace.
- **Deployment design of record** — `docs/SIP-deployment-architecture.md`: AWS is
  the backbone (dev + prod, full app); AKS is an Azure-collector-only satellite;
  GCP arrays are collected from AWS (no GCP namespace).

### Changed
- **Frontend image is now rootless** (`frontend/Dockerfile` →
  `nginxinc/nginx-unprivileged`) so a single image passes the AKS readonly-rootfs
  policy; drop-in for on-prem compose and dev EKS (both already bind 8080).

---

## [3.4.0] — 2026-09-23 — Cloud enablement (dev) & CI/CD

First cloud footprint: the stack now builds and deploys to AWS Rancher.

### Added
- **CI pipeline** (`.github/workflows/ci.yml`, #64) — PR checks (backend
  `compileall`, frontend `tsc` + `vite build`) and, on merge to `main`, builds
  `usm-backend` / `usm-frontend` / `usm-keepass` images and pushes them to
  `ghcr.io/apythoneer` (`:<sha>` + `:dev`), with buildx layer cache.
- **Dev deployment to AWS Rancher** (`deploy/` Kustomize, #65) — API, collector,
  and frontend Deployments + Services, a shared ConfigMap, and a k8s nginx config
  that proxies to the in-cluster Services (the baked config assumes host
  networking). Overlay targets `storage-mgt-tools-na-dev`, pointed at the current
  on-prem SQL Server.
- **`deploy-dev` workflow** (#65) — runs on a self-hosted runner inside the corp
  network (the Rancher API is corp-internal), injects a private GHCR pull secret
  from an encrypted Actions secret, applies the overlay, and pins to the built SHA.

### Fixed
- **EKS ADOT auto-instrumentation crash** (#66) — the CloudWatch Application
  Signals webhook injected an OpenTelemetry Python agent whose stale
  `typing_extensions` broke `anyio`/`fastapi` (`ImportError: cannot import name
  'sentinel'`), crash-looping the API + collector. Pods now opt out via
  `instrumentation.opentelemetry.io/inject-*: "false"`.

---

## [3.3.0] — 2026-09-17 — Fleet Overview & repo hardening

### Added
- **Fleet Overview dashboard** (`/fleet`, #59) — cross-filtering slicers
  (cloud / datacenter / vendor / technology), a squarified **capacity treemap**
  (tile = usable capacity, fill = utilization, colour = cloud), used-vs-usable
  breakdown bars, and a sortable fleet table with drill-in. Backed by
  `GET /analytics/fleet-overview` (single NOLOCK join, 60s cache).
- **Smart slicers** (#61) — options that would yield no results are disabled, so
  impossible filter combinations can't be selected.

### Changed
- Repo cleanup + documentation refresh (#63) — removed 17 one-off deploy scripts,
  archived historical plans, rewrote the README for the current architecture,
  refreshed `.env.example`, added `docs/PROGRESS.md`.
- Treemap made responsive with a cleaner "tank-fill" capacity treatment (#60).

### Fixed
- `index.html` served with a single unambiguous `Cache-Control: no-store` (#62) —
  a duplicate `max-age=0` header let some proxies serve a stale bundle.

---

## [3.2.0] — 2026-08-18 — Reliability, metrics & the partner API

### Added
- **Metric expansion** (#55, #56) — NetApp controller load (CPU), NIC utilization
  (Pure + NetApp), Pure SAN/queue latency, over-subscription, port errors and HW
  temperature (via a new Pure v2.17 client path).
- **Interactive Analytics** (#57) — server-side time-bucketed
  `GET /analytics/fleet-trend`, a metric selector, and streamlined multi-select
  filters; fixed disconnected lines + truncated history.
- **External partner API** (#58) — isolated, token-authenticated, read-only
  `/api/ext/v1` (`hosts`, `volumes`) with per-client SHA-256-hashed keys, scopes,
  rate limiting, and a key generator.

### Changed
- Multi-worker API (#54) — the API container runs N uvicorn workers (scheduler
  split out to the collector).
- Per-request DB statement timeouts (#53), tuned per role (API 30s / collector 120s).

### Fixed
- Capacity-history performance (#52) — replaced a `ROW_NUMBER` window over ~1.3M
  rows with a daily `GROUP BY` aggregate + cache, ending a query-timeout / worker
  saturation outage.

---

## [3.1.0] — 2026-08-05 — Alerting, Datadog paging & resilience

### Added
- **Datadog Event-Management paging** (#38, #44–#47) — criticals/warnings paged to
  Datadog, with a runtime on/off switch (#45), captured event id + link (#46), and
  group/vendor scoping (#44, #47). Teams remains on regardless.
- **Custom severity overrides** (#48) — per-array/message severity remapping.
- **Auto-recovery** (#49) — willfarrell/autoheal restarts unhealthy containers;
  DB-aware `/health/ready`.
- **Capacity slicers** (#51) — Power BI-style vendor / site-group / model filters
  on the capacity views.

### Changed
- **Collector / API container split** (#43) — the scheduler + collectors run in a
  separate `usm-collector` container so a collector failure can't take the API down.
- **SIP rebrand** (#50) — UI rebranded to "SIP — Storage Intelligence Platform"
  (backend/codebase stays USM).
- Alert lifecycle unified across all 7 vendors (#33–#41).

### Fixed
- Vendor-specific alert-id overflow/collision handling (Hitachi #37, StorageGrid #39).
- pyodbc pre-ping + resolved-alert filtering (#42).

---

## [3.0.0] — 2026-05-11 — Platform baseline

### Added
- FastAPI + React platform monitoring **7 storage vendors** (Pure, NetApp ONTAP,
  NetApp StorageGRID, HPE, Oracle ZFS, Hitachi VSP, Dell EMC).
- Capacity, performance, volume, host and alert collection on a plugin-based
  collector registry (APScheduler).
- **Storage AI** — local Text-to-SQL chat (Ollama).
- KeePass-backed credential broker; SQL Server (`StorMart.USM`) persistence.

[Unreleased]: https://github.com/apythoneer/app-usm/compare/v3.4.0...HEAD
[3.4.0]: https://github.com/apythoneer/app-usm/releases/tag/v3.4.0
[3.3.0]: https://github.com/apythoneer/app-usm/releases/tag/v3.3.0
[3.2.0]: https://github.com/apythoneer/app-usm/releases/tag/v3.2.0
[3.1.0]: https://github.com/apythoneer/app-usm/releases/tag/v3.1.0
[3.0.0]: https://github.com/apythoneer/app-usm/releases/tag/v3.0.0
