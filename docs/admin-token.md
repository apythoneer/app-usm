# Admin token for write actions

ORBITS has no sign-in yet (SSO comes later). Until then, every action that
changes something needs a shared **admin token**. Reading never does.

## What is protected

Every `POST`, `PUT`, `PATCH` and `DELETE` under `/api/v1` needs the token. The
guard is one router-level dependency (`app/core/auth.py`, wired in `app/main.py`),
so a new write route is protected by default.

| Protected (admin token) | |
|---|---|
| `PUT /settings/notifications`, `POST /settings/notifications/test` | Teams webhook |
| `PUT /settings/severity-overrides` | alert severity rules |
| `POST /settings/datadog-paging` | Datadog paging on/off |
| `POST /settings/inventory-sync`, `POST /settings/capacity-alerts/run` | manual jobs |
| `POST /arrays/managed`, `PUT`/`DELETE /arrays/managed/{name}`, `POST /arrays/managed/{name}/verify` | managed arrays |
| `POST /scheduler/jobs/{id}/run`, `/pause`, `/resume`, `PUT /scheduler/jobs/{id}/interval` | scheduler (collector pod) |
| `DELETE /chat/examples/{id}` | retire a learned chat phrasing |
| `PATCH /volumes/notes` | volume notes |

Writes that stay open (`OPEN_WRITES` in `app/core/auth.py`; each entry has a reason):

| Open | Why |
|---|---|
| `POST /chat`, `POST /chat/stream` | Ask the assistant: read-only, validated SELECTs. An end-user action. |
| `POST /chat/feedback` | Thumbs up/down on an answer. An end-user action. |
| `POST /hosts/storage-report` | Read-only report. POST only because the server list is in the body. |

`GET`, `HEAD` and `OPTIONS` are never checked, so a missing or broken token setup
can lock writes but never the dashboards. `/api/ext/v1` (partner API) is GET-only
and keeps its own keys.

## Sending the token

Either header works:

```
Authorization: Bearer <token>
X-ORBITS-Admin-Token: <token>
```

| Response | Meaning |
|---|---|
| `401` + `X-ORBITS-Auth: required` | no token sent |
| `401` + `X-ORBITS-Auth: invalid` | wrong token (logged with method, path and client IP; never the token) |
| `503` `{"detail": "admin token not configured"}` + `X-ORBITS-Auth: unconfigured` | the server has no token: writes are refused (fail closed) |

`GET /api/v1/auth/check` validates a token with no side effects: `200 {"valid": true}`,
`401` or `503` as above.

In the UI, the first write that gets one of these opens a small "Admin token"
dialog. The token is checked with `/auth/check`, kept in the browser's
localStorage only once it is valid, and the write is retried once. The Navbar shows
**Admin unlocked** with a **Lock** button that forgets it. Browsing, chat and
feedback never ask for it.

## Configuring the token

The server takes the first of:

1. env **`ADMIN_TOKEN`** — on k8s from the optional Secret **`usm-secrets`**
   (`deploy/base/backend.yaml` and `collector.yaml` load it with
   `envFrom: secretRef: {name: usm-secrets, optional: true}`, after the ConfigMap,
   so a key in both comes from the Secret);
2. the Password of the KeePass entry named by env **`ADMIN_TOKEN_KEY`**, read through
   the KeePass broker (`app/services/keepass.py`, cached 24 h; a failed lookup is
   retried after 60 s).

Neither set: the startup log says `Admin token: NOT CONFIGURED …` and every
protected write answers 503. Set it on **both** `usm-backend` and `usm-collector`
(the scheduler controls go to the collector pod). The AKS collector doesn't serve
the UI, so it can run without one.

Create the Secret (operator; once per namespace — dev is `storage-mgt-tools-na-dev`,
prod `storage-mgt-tools-na`):

```bash
kubectl -n storage-mgt-tools-na-dev create secret generic usm-secrets \
  --from-literal=ADMIN_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)"
kubectl -n storage-mgt-tools-na-dev rollout restart deploy/usm-backend deploy/usm-collector
```

**Prod:** a personal kubectl identity can't write in `storage-mgt-tools-na`, so the
prod deploy does it. Set the GitHub secret **`ORBITS_ADMIN_TOKEN`** (repo Settings →
Secrets and variables → Actions, or on the `production` environment) to a long random
value, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
`deploy-prod.yml` applies it as `usm-secrets` / `ADMIN_TOKEN` on every promotion and
restarts `usm-backend` and `usm-collector` when it changed. Not set: the step leaves
the Secret alone and warns.

Keep the generated token in KeePass so the team can find it. To rotate, replace the
Secret (`kubectl create secret … --dry-run=client -o yaml | kubectl apply -f -`) and
restart both deployments; browsers holding the old token are asked again on their
next write.

`SECRET_KEY` belongs in the same Secret. It still has a dev value in the
`usm-config` ConfigMap; once `usm-secrets` carries a real one (which wins), that
ConfigMap entry can be removed. Don't remove it first: without any `SECRET_KEY`
the app refuses to start.

Local docker compose passes `ADMIN_TOKEN` through from `.env`.
