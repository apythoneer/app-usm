# Pure1 licensing in ORBITS

ORBITS reads Pure Storage licensing from **Pure1** (the vendor's SaaS portal): Evergreen
subscriptions, subscription licences with reserved vs effective-used capacity, and each
array's support contract. The arrays themselves don't expose this. Their REST API only
gives a subscription ID.

## What it shows

| Where | What |
|---|---|
| Capacity page → **Pure Evergreen licences** | Per licence: term, reserved TiB, effective used TiB, % of reservation (over 100% = on-demand billing), average on-demand TiB, data reduction, arrays. Plus subscriptions with no capacity reservation (Evergreen//Forever). |
| Dashboard → **Expiring soon** | Licence and subscription end dates; per-array support contracts that end on a different date than the array's subscription (when they match, the licence row already covers them). Licences and support are listed 90 days ahead; expired items always. |
| `GET /api/v1/lifecycle/pure1` | The stored snapshot (licences, subscriptions, arrays). |

Evergreen//One capacity is **effective** (after data reduction). It isn't comparable with the
physical used capacity ORBITS shows elsewhere.

## How it works

- `backend/app/services/pure1.py`, scheduled job `pure1_sync` in the collector (home zone only):
  daily at `PURE1_SYNC_HOUR_UTC`:15 (default 04:15 UTC), plus once about 3 minutes after the
  collector starts.
- Auth: a JWT `{iss: App ID}` signed RS256 with the registered private key is exchanged at
  `POST https://api.pure1.purestorage.com/oauth2/1.0/token` for a bearer token (~10 h).
  Then read-only GETs of `/api/1.latest/subscriptions`, `/subscription-licenses`,
  `/subscription-assets` and `/arrays/support-contracts`, following `continuation_token`.
- Storage (Postgres only): `pure1_subscriptions`, `pure1_licenses`, `pure1_assets`, with the
  usual table prefix (prod `stormart."orbits__pure1_*"`). Each successful run replaces all
  three in one transaction, so a failed run keeps the last good data. Pure1 array names match
  ORBITS array names (case-insensitive). Unmatched ones are listed in the job status.
- Status: `GET /api/v1/scheduler/status`, job `pure1_sync` (`last_run`, `last_success`, row
  counts, `unmatched_arrays`, or `error`).

## Credentials

A read-only ("Viewer") API registration in Pure1 Manage → Administration → API Registration,
made 2026-12-15. KeePass group **API Keys**:

| Entry | Password field |
|---|---|
| `Pure1_API_ORBITS` | the App ID (`pure1:apikey:…`) |
| `Pure1_API_ORBITS_KEY` | the RSA private key: the PKCS#8 base64 body on **one line**, without the `BEGIN`/`END` lines |

The KeePass broker returns only Username and Password, so the key can't live in notes or an
attachment. The pods read these entries from the sandbox broker (`PURE1_KEEPASS_URL`), as the
chat token is read, because the in-cluster broker serves a different database.

**Rotate the key:** generate a new pair (`openssl genrsa -out k.pem 2048`, `openssl rsa -in k.pem
-pubout -out pub.pem`), register `pub.pem` in Pure1 (a new App ID), update both KeePass
entries (the one-line body: `grep -v '^-----' k.pem | tr -d '\n'`), check the next
`pure1_sync` run, then delete the old registration in Pure1 and the local key files.

## Settings

| Setting | Default | Dev / prod |
|---|---|---|
| `PURE1_ENABLED` | false | true (`deploy/overlays/*/patch-pure1.yaml`) |
| `PURE1_KEEPASS_URL` | `KEEPASS_URL` | sandbox broker `:2000` |
| `PURE1_APP_ID_KEY` / `PURE1_PRIVATE_KEY_KEY` | `Pure1_API_ORBITS` / `Pure1_API_ORBITS_KEY` | — |
| `PURE1_API_URL` | `https://api.pure1.purestorage.com` | — |
| `PURE1_SYNC_HOUR_UTC` | 4 | — |

Reach from the EKS (prod, dev) and AKS collector pods to `api.pure1.purestorage.com:443` was
checked on 2026-12-15 with the workflow **Probe external reach**: direct connection, Pure's
own certificate. Re-run it if the job starts failing on connection errors.

## What it found on day one (2026-12-15)

- The **AWS** Evergreen//One licence: 400 TiB reserved, about 1,180 TiB effective used (295%),
  averaging about 660 TiB on-demand. It ends 2027-02-06.
- The **Azure** licence: 3,250 TiB reserved, about 2,013 TiB used (62%). It ends 2028-01-29.
- Evergreen//Forever subscription 00173880 (psdnpa040, psompa03b) ends **2026-12-28**.
- IDCSWING's support contract ended 2026-02-05.
