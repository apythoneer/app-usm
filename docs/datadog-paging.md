# Datadog paging

ORBITS sends storage alerts to Datadog Event Management. Datadog's correlation rules
group them into work items, and each work item opens one ServiceNow incident. Teams
notifications are separate and unaffected by anything here.

## Where it is on and off

| Environment | `DATADOG_ENABLED` | Set in |
|---|---|---|
| dev | `false`: nothing is ever sent | `deploy/base/configmap.yaml` |
| prod (EKS) | `true` | `deploy/overlays/prod/patch-datadog.yaml` |
| prod AKS collector (Azure arrays) | `true` | `deploy/overlays/azure-collector/patch-datadog.yaml` |

`DATADOG_ENABLED=true` only makes paging possible. What pages is decided in the UI.

## Settings → Datadog

All of it is stored in the database (`app_settings`). Collectors pick up a change
within a minute, with no redeploy. Saving needs the admin token.

1. **Paging switch.** This is the runtime on/off. Turning it on records a time.
   Only alerts opened after that time page, so switching on never backfills the
   alerts already open. **Validate API key** checks the key with Datadog and sends
   no event.
2. **Paging scope.** This decides what pages:
   - **Vendor × location.** A location is the array's data centre (ADC, CDC, DDC,
     IDC, MDC, ODC, …) or its cloud provider (AWS, Azure, GCP). Locations come from
     the array's tag (`group_label`): `Cloud-AZU-EUS2` is Azure, and `ODC` is ODC.
     Each cell shows the enabled arrays and the alerts active now.
   - **Severities.** Choose critical and/or warning. Info never pages.
   - **Mute rules.** Alerts matching a rule never page. A rule matches on vendor plus
     event, component or any field, using contains, equals, startswith or regex.
     An example is Oracle's "phone home service" nag.

   Until a scope is saved, nothing pages. The one exception is when the legacy env
   allow-lists are set (`DATADOG_NOTIFY_GROUPS` / `DATADOG_NOTIFY_VENDORS` /
   `DATADOG_SEVERITIES`); then those apply.
3. **Severity overrides.** These re-map an alert's severity before it is stored and
   before the paging decision. For example, a Pure controller reboot reported as a
   warning can be raised to critical.

In order, an alert pages only if all of these hold:
- `DATADOG_ENABLED` is on;
- the switch is on;
- it is in scope (vendor × location, severity, not muted);
- it opened after the switch was turned on;
- it hasn't already paged.

## How an alert opens and clears in Datadog

- **Open:** a v2 event with status `error` (critical) or `warn` (warning).
  - `host` = the array.
  - `aggregation_key` = `source:usm-<vendor>-<array>-<alert id>`.
  - Tags: `source`, `vendor`, `array`, `env`, `severity`, `location`, `component`.
- **Clear:** when the alert goes away on the array, ORBITS sends a new event with
  status `ok`. It carries the **same `aggregation_key`, host and tags**, and Datadog
  uses them to flip the work item to OK. This follows the Datadog team's guidance:
  a recovery is a separate event, matched by the aggregation key.
- The event id and link are saved on the alert (`datadog_event_id` / `datadog_event_url`).

## Paging history on the Alerts page

**Paged only** lists the alerts sent to Datadog. The Paged column shows each one's
Datadog state, with the times underneath (sent → recovery sent):

| State | Meaning |
|---|---|
| **Open** | The alert is still active; its Datadog event is open. |
| **Recovering** | The alert cleared, but the `ok` event hasn't been accepted yet. It is retried each collection. |
| **Recovered** | The `ok` event went out (`datadog_resolved`). |

The **Datadog ↗** badge opens the event. Alerts paged before 2026-12-08 have only the
event link, without times: the `datadog_resolved` change cleared their send time.

## Test event and errors

- **Send test event** (Settings → Datadog) posts one event titled
  `[TEST] ORBITS test event - no action needed`, tagged `source:usm`, `env:<env>` and
  `test:true`, on host `orbits-test` with its own aggregation key and **status `ok`**,
  so it cannot open or join a work item. The panel shows whether Datadog accepted it,
  the HTTP status, a link to the event and Datadog's response body. It works whether
  the paging switch is on or off; with `DATADOG_ENABLED=false` (dev) it says so and
  sends nothing. Needs the admin token.
- **Failures are shown in the UI.** Every post records its outcome in `app_settings`
  (`datadog_last_ok`, `datadog_last_error` = time, reason, what was being sent). The
  collectors write it, so a failed page or recovery shows up in Settings → Datadog and
  as a banner on Alerts → Paged only, not only in the collector log. A failure older
  than the last accepted event is shown greyed as history. Writes are throttled to a
  change of outcome, or once every 10 minutes.

### ServiceNow

In Datadog, the work item's ServiceNow section links to the INC, and the INC references
the work item. Alerts that correlate into a work item that is already open attach to it
and don't open a new INC.

## Turning it on in prod

1. The API key is the Password of the KeePass entry **`DataDog_API_Key`** (group
   "API Keys"; titles are case-sensitive). The entry is set by `DATADOG_CRED_KEY`.
   Prod pods read it through the in-cluster `keepass-broker`, and the AKS collector
   through the on-prem broker; both serve `StorageOps-Database.kdbx`. It was checked
   on 2026-12-08: the on-prem broker serves it, and Datadog us5 reports the key valid.
2. Promote. Writes need the admin token (`ORBITS_ADMIN_TOKEN`, see [admin-token.md](admin-token.md)).
3. In Settings → Datadog, click **Validate API key**, then **Send test event** and
   find it in Datadog (filter `test:true`).
4. Tick the vendor × location cells and severities, add mute rules, then **Save scope**.
5. Turn the switch on.
6. Check in Datadog: Event Management → Explorer, filter `source:usm env:production`.

To stop paging, turn the switch off; alerts already open in Datadog still get their
recovery event. To narrow paging, untick cells or add a mute rule.
