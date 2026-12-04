"""
Endpoint smoke test for the SQL Server -> Postgres move (docs/postgres-migration.md).

Calls every GET endpoint in the OpenAPI schema with real sample values (one array per
vendor, a host, a volume ...) and records status, timing, row count and a fingerprint
of the response. Run it once per engine and compare:

    DB_ENGINE=mssql    python scripts/pg_smoke.py --out mssql.json
    DB_ENGINE=postgres python scripts/pg_smoke.py --out pg.json --writes
    python scripts/pg_smoke.py --compare mssql.json pg.json

--writes (Postgres TEST database only, refused on mssql) also exercises the write paths:
settings save, chat (vetted intent), chat log + feedback, learned examples.
"""

import argparse
import hashlib
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("RUN_SCHEDULER", "false")
os.environ.setdefault("DEBUG", "true")

SKIP = ("/docs", "/redoc", "/openapi.json", "/api/v1/chat/stream")
# Endpoints that call out to arrays / LLM / external systems rather than the DB.
EXTERNAL = ("/test", "/connectivity", "/keepass", "/datadog", "/teams", "/snow", "/ollama")


def _fingerprint(body):
    """Order-insensitive enough to compare engines: sorted JSON hash + shape."""
    def norm(x):
        if isinstance(x, float):
            return round(x, 4)
        if isinstance(x, dict):
            return {k: norm(v) for k, v in sorted(x.items())}
        if isinstance(x, list):
            return [norm(v) for v in x]
        return x
    n = norm(body)
    rows = len(body) if isinstance(body, list) else (
        max((len(v) for v in body.values() if isinstance(v, list)), default=0) if isinstance(body, dict) else 0)
    keys = sorted(body[0].keys()) if isinstance(body, list) and body and isinstance(body[0], dict) else (
        sorted(body.keys()) if isinstance(body, dict) else [])
    return {"rows": rows, "keys": keys[:40],
            "hash": hashlib.sha1(json.dumps(n, sort_keys=True, default=str).encode()).hexdigest()[:12]}


def _samples():
    from app.db.session import get_db_cursor, SCHEMA
    s = {}
    with get_db_cursor() as c:
        c.execute(f"SELECT vendor, MIN(array_name) FROM {SCHEMA}.metrics_current GROUP BY vendor")
        s["by_vendor"] = {v: a for v, a in c.fetchall()}
        c.execute(f"SELECT TOP 1 array_name, host_name FROM {SCHEMA}.hosts_cache ORDER BY array_name, host_name")
        r = c.fetchone()
        s["host"] = r[1] if r else "none"
        c.execute(f"SELECT TOP 1 array_name, volume_name FROM {SCHEMA}.volumes_cache ORDER BY array_name, volume_name")
        r = c.fetchone()
        s["volume"] = r[1] if r else "none"
        s["volume_array"] = r[0] if r else "none"
    s["array"] = s["by_vendor"].get("pure") or next(iter(s["by_vendor"].values()))
    return s


def _fill(path, s):
    vals = {"array_name": s["array"], "name": s["array"], "array": s["array"], "vendor": "pure",
            "host_name": s["host"], "volume_name": s["volume"], "example_id": "999999999"}
    out = path
    for k, v in vals.items():
        out = out.replace("{" + k + "}", str(v))
    return None if "{" in out else out


def run(args):
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import app
    engine = get_settings().db_engine
    if args.writes and engine == "mssql":
        raise SystemExit("--writes is only for a Postgres TEST database (SQL Server is shared with prod)")
    results = {"engine": engine, "calls": {}}
    with TestClient(app, raise_server_exceptions=True) as client:
        s = _samples()
        results["samples"] = s
        paths = sorted(app.openapi()["paths"].items())
        for path, ops in paths:
            skip = [x for x in args.skip.split(",") if x]
            if "get" not in ops or path.startswith(SKIP) or any(x in path for x in EXTERNAL) \
                    or any(x in path for x in skip):
                continue
            url = _fill(path, s)
            if not url:
                results["calls"][path] = {"status": "skipped (unknown path param)"}
                continue
            # per-vendor variants for array endpoints: each vendor's code path differs
            urls = [url] if "{array_name}" not in path else [
                path.replace("{array_name}", a) for a in sorted(s["by_vendor"].values())]
            for u in urls:
                t0 = time.time()
                try:
                    r = client.get(u)
                    entry = {"status": r.status_code, "ms": int((time.time() - t0) * 1000)}
                    try:
                        body = r.json()
                        entry.update(_fingerprint(body))
                        if len(r.content) < 400_000:
                            entry["body"] = body  # for --compare's field-level diff
                    except Exception:
                        entry["bytes"] = len(r.content)
                    if r.status_code >= 500:
                        entry["error"] = r.text[:300]
                except Exception as e:
                    entry = {"status": "EXC", "ms": int((time.time() - t0) * 1000),
                             "error": f"{type(e).__name__}: {str(e)[:400]}",
                             "where": "".join(traceback.format_tb(e.__traceback__)[-2:])[-600:]}
                results["calls"][u if u != path else path] = entry
                mark = "OK " if entry["status"] == 200 else "   " if isinstance(entry["status"], int) and entry["status"] < 500 else "XX "
                print(f"{mark}{str(entry['status']):>4} {entry['ms']:>6}ms {u}" + (f"  !! {entry.get('error','')[:160]}" if mark == "XX " else ""), flush=True)

        if args.writes:
            print("\n-- write paths (Postgres test DB)")
            checks = [
                # Admin writes need the admin token (app/core/auth.py): export ADMIN_TOKEN.
                ("PUT settings (UPDATE-then-INSERT)", lambda: client.put("/api/v1/settings/notifications", json={"teams_webhook_url": "https://example.invalid/hook"},
                                                                         headers={"Authorization": f"Bearer {os.environ.get('ADMIN_TOKEN', '')}"})),
                ("chat (vetted intent)", lambda: client.post("/api/v1/chat", json={"message": "which array is growing the most?"})),
                ("chat (alerts intent)", lambda: client.post("/api/v1/chat", json={"message": "show me open critical alerts"})),
            ]
            for name, fn in checks:
                try:
                    r = fn()
                    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                    results["calls"][f"WRITE {name}"] = {"status": r.status_code, "route": body.get("route"), "id": body.get("id")}
                    print(f"{'OK ' if r.status_code < 400 else 'XX '}{r.status_code} {name}  route={body.get('route')} id={body.get('id')}"
                          + ("" if r.status_code < 400 else f"  !! {r.text[:200]}"))
                    if name.startswith("chat") and body.get("id"):
                        fr = client.post("/api/v1/chat/feedback", json={"id": body["id"], "rating": -1, "wanted_intent": "fullest"})
                        print(f"{'OK ' if fr.status_code < 400 else 'XX '}{fr.status_code} feedback on #{body['id']}: {fr.text[:120]}")
                except Exception as e:
                    print(f"XX EXC {name}: {type(e).__name__}: {str(e)[:300]}")
                    results["calls"][f"WRITE {name}"] = {"status": "EXC", "error": str(e)[:300]}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=1, default=str)
    calls = results["calls"].values()
    bad = [c for c in calls if c.get("status") == "EXC" or (isinstance(c.get("status"), int) and c["status"] >= 500)]
    print(f"\n{engine}: {len(results['calls'])} calls, {len(bad)} server errors -> {args.out}")


def _tname(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return type(v).__name__


def _field_diff(x, y, path="", out=None, depth=0):
    """Structural diff that separates translation bugs (type changes, missing keys,
    order, date format) from live data drift (numbers moving a little)."""
    out = out if out is not None else {"type": [], "keys": [], "order": [], "value": 0, "fmt": []}
    if depth > 6:
        return out
    if isinstance(x, dict) and isinstance(y, dict):
        if set(x) != set(y):
            out["keys"].append(f"{path}: {sorted(set(x) ^ set(y))[:6]}")
        for k in set(x) & set(y):
            _field_diff(x[k], y[k], f"{path}.{k}", out, depth + 1)
    elif isinstance(x, list) and isinstance(y, list):
        ident = lambda r: (r.get("array_name") or r.get("id") or r.get("name") or r.get("host_name")
                           or r.get("volume_name")) if isinstance(r, dict) else None
        ix, iy = [ident(r) for r in x], [ident(r) for r in y]
        if any(ix) and set(ix) == set(iy) and ix != iy:
            first = next((i for i, (p, q) in enumerate(zip(ix, iy)) if p != q), None)
            out["order"].append(f"{path}: first difference at #{first}: {ix[first] if first is not None else None!r} vs {iy[first] if first is not None else None!r}")
        pairs = zip(x, y) if not any(ix) else ((r, {ident(s): s for s in y}.get(ident(r))) for r in x)
        for r, s in pairs:
            if s is not None:
                _field_diff(r, s, f"{path}[]", out, depth + 1)
    else:
        tx, ty = _tname(x), _tname(y)
        if tx != ty and "null" not in (tx, ty):
            out["type"].append(f"{path}: {tx} {str(x)[:25]!r} vs {ty} {str(y)[:25]!r}")
        elif tx == ty == "str" and x != y and len(x) >= 10 and x[:4].isdigit() and y[:4].isdigit() and x[4:5] == "-":
            if (len(x), "T" in x, "+" in x or x.endswith("Z")) != (len(y), "T" in y, "+" in y or y.endswith("Z")):
                out["fmt"].append(f"{path}: {x!r} vs {y!r}")
        elif x != y:
            out["value"] += 1
    return out


def compare(a_path, b_path):
    a, b = json.load(open(a_path)), json.load(open(b_path))
    print(f"compare {a['engine']} vs {b['engine']}")
    same = diff_rows = diff_status = 0
    for k in sorted(set(a["calls"]) | set(b["calls"])):
        x, y = a["calls"].get(k, {}), b["calls"].get(k, {})
        if x.get("status") != y.get("status"):
            diff_status += 1
            print(f"  STATUS {k}: {x.get('status')} vs {y.get('status')}  {y.get('error', '')[:150]}")
        elif x.get("hash") == y.get("hash"):
            same += 1
        else:
            diff_rows += 1
            extra = "" if x.get("keys") == y.get("keys") else f"  keys differ: {sorted(set(x.get('keys', [])) ^ set(y.get('keys', [])))}"
            print(f"  DATA   {k}: rows {x.get('rows')} vs {y.get('rows')}{extra}")
            if "body" in x and "body" in y:
                d = _field_diff(x["body"], y["body"])
                for kind in ("type", "keys", "order", "fmt"):
                    for line in sorted(set(d[kind]))[:4]:
                        print(f"           {kind.upper():5s} {line}")
                if d["value"]:
                    print(f"           values differing (live drift or real): {d['value']}")
    print(f"identical: {same}, different data: {diff_rows}, different status: {diff_status}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="smoke.json")
    ap.add_argument("--writes", action="store_true")
    ap.add_argument("--skip", default="", help="comma list of path substrings to skip")
    ap.add_argument("--compare", nargs=2)
    a = ap.parse_args()
    compare(*a.compare) if a.compare else run(a)
