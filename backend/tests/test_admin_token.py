"""
Admin token on /api/v1 writes (app/core/auth.py) + Teams webhook hygiene.

    cd backend && python tests/test_admin_token.py

Needs fastapi (+ httpx for the end-to-end TestClient part; without httpx the
dependency is exercised directly). No database, KeePass or network.
"""

import ast
import asyncio
import glob
import logging
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="orbits-test-logs-")
os.environ.pop("ADMIN_TOKEN", None)
os.environ.pop("ADMIN_TOKEN_KEY", None)

from fastapi import APIRouter, Depends, FastAPI, HTTPException  # noqa: E402
from pydantic import SecretStr  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app.core import auth  # noqa: E402
from app.core.config import get_settings  # noqa: E402

try:
    from fastapi.testclient import TestClient  # needs httpx
except Exception:  # pragma: no cover
    TestClient = None

S = get_settings()
TOKEN = "t0k3n-for-tests-0123456789abcdef"
V1 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "api", "v1")


def configure(token="", key=""):
    S.admin_token = SecretStr(token)
    S.admin_token_key = key
    auth._kp_failed_until = 0.0


# ── a tiny app wired exactly like main.py, with routes shaped like the real ones ──
def build_app():
    r = APIRouter()
    ok = lambda: {"ok": True}  # noqa: E731
    r.add_api_route("/settings", ok, methods=["GET"])
    r.add_api_route("/settings/notifications", ok, methods=["PUT"])
    r.add_api_route("/settings/datadog-paging", ok, methods=["POST"])
    r.add_api_route("/arrays/managed/{array_name}", ok, methods=["DELETE"])
    r.add_api_route("/volumes/notes", ok, methods=["PATCH"])
    r.add_api_route("/scheduler/jobs/{job_id}/run", ok, methods=["POST"])
    r.add_api_route("/chat", ok, methods=["POST"])
    r.add_api_route("/chat/stream", ok, methods=["POST"])
    r.add_api_route("/chat/feedback", ok, methods=["POST"])
    r.add_api_route("/chat/examples/{example_id}", ok, methods=["DELETE"])
    r.add_api_route("/hosts/storage-report", ok, methods=["POST"])
    app = FastAPI()
    app.include_router(r, prefix=S.api_v1_prefix, dependencies=[Depends(auth.require_admin_for_writes)])
    app.include_router(auth.router, prefix=S.api_v1_prefix)
    return app


APP = build_app()


def call_dep(method, path, headers=None):
    """Run the dependency directly; return the HTTP status it implies (200 = allowed)."""
    scope = {
        "type": "http", "method": method, "path": path, "root_path": "", "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("10.0.0.1", 1234), "server": ("test", 80), "scheme": "http",
    }
    try:
        asyncio.run(auth.require_admin_for_writes(Request(scope)))
        return 200
    except HTTPException as e:
        return e.status_code


def status(method, path, headers=None):
    """End-to-end through FastAPI when httpx is installed, else the dependency."""
    if TestClient is None:
        return call_dep(method, path, headers)
    with TestClient(APP) as c:
        return c.request(method, path, headers=headers or {}).status_code


BEARER = {"Authorization": f"Bearer {TOKEN}"}


# ── the six required cases ────────────────────────────────────────────────────
def test_get_stays_open_even_unconfigured():
    configure("")
    assert status("GET", "/api/v1/settings") == 200
    configure(TOKEN)
    assert status("GET", "/api/v1/settings") == 200


def test_write_without_token_is_401():
    configure(TOKEN)
    assert status("PUT", "/api/v1/settings/notifications") == 401
    assert status("DELETE", "/api/v1/arrays/managed/arr1") == 401
    assert status("PATCH", "/api/v1/volumes/notes") == 401
    assert status("DELETE", "/api/v1/chat/examples/7") == 401


def test_wrong_token_is_401():
    configure(TOKEN)
    assert status("POST", "/api/v1/settings/datadog-paging", {"Authorization": "Bearer nope"}) == 401
    assert status("POST", "/api/v1/settings/datadog-paging", {"X-ORBITS-Admin-Token": TOKEN + "x"}) == 401


def test_right_token_passes_both_headers():
    configure(TOKEN)
    assert status("PUT", "/api/v1/settings/notifications", BEARER) == 200
    assert status("POST", "/api/v1/scheduler/jobs/pure_metrics/run", {"X-ORBITS-Admin-Token": TOKEN}) == 200
    assert status("PATCH", "/api/v1/volumes/notes", {"authorization": f"bearer {TOKEN}"}) == 200


def test_unconfigured_is_503_for_writes():
    configure("")
    assert status("PUT", "/api/v1/settings/notifications", BEARER) == 503
    assert status("DELETE", "/api/v1/arrays/managed/arr1") == 503


def test_allow_listed_posts_stay_open():
    for tok in ("", TOKEN):
        configure(tok)
        for p in ("/api/v1/chat", "/api/v1/chat/stream", "/api/v1/chat/feedback",
                  "/api/v1/hosts/storage-report"):
            assert status("POST", p) == 200, p


# ── /auth/check ───────────────────────────────────────────────────────────────
def test_auth_check():
    if TestClient is None:
        return
    configure(TOKEN)
    with TestClient(APP) as c:
        assert c.get("/api/v1/auth/check", headers=BEARER).json() == {"valid": True}
        r = c.get("/api/v1/auth/check", headers={"Authorization": "Bearer bad"})
        assert r.status_code == 401 and r.headers.get("x-orbits-auth") == "invalid"
        assert c.get("/api/v1/auth/check").headers.get("x-orbits-auth") == "required"
    configure("")
    with TestClient(APP) as c:
        r = c.get("/api/v1/auth/check", headers=BEARER)
        assert r.status_code == 503 and r.json()["detail"] == auth.NOT_CONFIGURED_DETAIL
        assert r.headers.get("x-orbits-auth") == "unconfigured"


# ── KeePass fallback (ADMIN_TOKEN_KEY) ────────────────────────────────────────
def test_keepass_source_and_negative_cache():
    calls = []
    fake = types.ModuleType("app.services.keepass")

    def get_credentials(key):
        calls.append(key)
        if key == "down":
            raise RuntimeError("http://broker/keepass/down unreachable")
        return {"username": "", "password": TOKEN}

    fake.get_credentials = get_credentials
    real = sys.modules.get("app.services.keepass")
    sys.modules["app.services.keepass"] = fake
    try:
        configure("", key="ORBITS_admin")
        assert auth.resolve_admin_token() == (TOKEN, "KeePass entry 'ORBITS_admin'")
        assert call_dep("PUT", "/api/v1/settings/notifications", BEARER) == 200
        configure("", key="down")
        calls.clear()
        assert call_dep("PUT", "/api/v1/settings/notifications", BEARER) == 503
        assert call_dep("PUT", "/api/v1/settings/notifications", BEARER) == 503
        assert calls == ["down"], calls  # second write didn't wait on KeePass again
        configure("env-wins", key="ORBITS_admin")
        assert auth.resolve_admin_token()[0] == "env-wins"
    finally:
        if real is not None:
            sys.modules["app.services.keepass"] = real
        else:
            sys.modules.pop("app.services.keepass", None)


# ── the real route table: every write is protected unless deliberately open ──
def _real_routes():
    out = set()
    for f in glob.glob(os.path.join(V1, "*.py")):
        tree = ast.parse(open(f, encoding="utf-8").read())
        prefix = ""
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "id", "") == "APIRouter"):
                for kw in node.value.keywords:
                    if kw.arg == "prefix":
                        prefix = kw.value.value
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                            and getattr(d.func.value, "id", "") == "router" and d.args):
                        out.add((d.func.attr.upper(), (prefix + d.args[0].value).rstrip("/") or "/"))
    return out


def test_real_write_routes_classified():
    routes = _real_routes()
    writes = {r for r in routes if r[0] in auth.WRITE_METHODS}
    assert writes, "found no write routes — parser broken?"
    for m, p in auth.OPEN_WRITES:
        assert (m, p) in routes, f"stale allow-list entry {m} {p}"
    protected = {r for r in writes if auth.needs_admin(*r)}
    assert writes - protected == set(auth.OPEN_WRITES), writes - protected
    for must in [("PUT", "/settings/notifications"), ("PUT", "/settings/severity-overrides"),
                 ("POST", "/settings/datadog-paging"), ("POST", "/settings/inventory-sync"),
                 ("POST", "/settings/capacity-alerts/run"), ("POST", "/settings/notifications/test"),
                 ("POST", "/arrays/managed"), ("PUT", "/arrays/managed/{array_name}"),
                 ("DELETE", "/arrays/managed/{array_name}"), ("POST", "/arrays/managed/{array_name}/verify"),
                 ("POST", "/scheduler/jobs/{job_id}/run"), ("POST", "/scheduler/jobs/{job_id}/pause"),
                 ("POST", "/scheduler/jobs/{job_id}/resume"), ("PUT", "/scheduler/jobs/{job_id}/interval"),
                 ("DELETE", "/chat/examples/{example_id}"), ("PATCH", "/volumes/notes")]:
        assert must in protected, must


# ── Teams webhook hygiene ─────────────────────────────────────────────────────
def test_chat_cannot_read_app_settings():
    from app.services.sql_safety import validate_sql
    ok, _ = validate_sql("SELECT setting_value FROM USM.app_settings")
    assert not ok
    assert validate_sql("SELECT TOP 5 array_name FROM USM.metrics_current")[0]


SECRET_URL = "https://prod-27.westus.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?sig=SuperSecretSig1234"


def _notification():
    try:
        import requests  # noqa: F401
    except ImportError:  # CI installs it; this keeps the file runnable without
        sys.modules["requests"] = types.ModuleType("requests")
    from app.services import notification
    return notification


def test_mask_never_reveals_sig():
    n = _notification()
    hint = n.mask_webhook_url(SECRET_URL)
    assert hint == "prod-27.westus.logic.azure.com/…1234", hint
    assert "sig" not in hint and "Secret" not in hint
    assert n.mask_webhook_url("") == ""


def test_failed_post_logs_no_url():
    n = _notification()
    records = []
    h = logging.Handler()
    h.emit = lambda rec: records.append(rec.getMessage())
    n.logger.addHandler(h)
    n.logger.setLevel(logging.DEBUG)

    class Resp:
        status_code = 403

    def boom(url, **kw):
        raise ConnectionError(f"Max retries exceeded with url: {url}")

    try:
        n.requests.post = boom
        assert n._post(SECRET_URL, {}) is False
        n.requests.post = lambda url, **kw: Resp()
        assert n._post(SECRET_URL, {}) is False
    finally:
        n.logger.removeHandler(h)
        n.logger.setLevel(logging.NOTSET)
    assert records and not any("sig=" in r or "logic.azure" in r for r in records), records
    assert any("HTTP 403" in r for r in records) and any("ConnectionError" in r for r in records)


def test_webhook_read_at_send_time():
    n = _notification()
    store = {"teams_webhook_url": "https://a.example/hook1"}
    fake = types.ModuleType("app.api.v1.settings")
    fake._db_get_setting = lambda key: store.get(key)
    real = sys.modules.get("app.api.v1.settings")
    sys.modules["app.api.v1.settings"] = fake
    try:
        n._webhook_url = None
        assert n.teams_webhook_url() == "https://a.example/hook1"
        store["teams_webhook_url"] = "https://a.example/hook2"
        assert n.teams_webhook_url() == "https://a.example/hook1"       # cached (60s)
        assert n.teams_webhook_url(max_age=0) == "https://a.example/hook2"
        assert S.teams_webhook_url == "https://a.example/hook2"         # collectors' gate synced
        store["teams_webhook_url"] = ""                                 # empty = disabled
        assert n.teams_webhook_url(max_age=0) == ""
        sent = []
        n._post = lambda url, payload: sent.append(url) or True
        assert n.send_teams_alert("a", "pure", "critical", "e", webhook_url="https://stale") is False
        assert sent == []
    finally:
        if real is not None:
            sys.modules["app.api.v1.settings"] = real
        else:
            sys.modules.pop("app.api.v1.settings", None)


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    mode = "TestClient" if TestClient is not None else "dependency-direct (httpx not installed)"
    print(f"{n} admin-token/webhook tests passed [{mode}]")
