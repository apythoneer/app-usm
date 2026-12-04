"""
Admin token for state-changing requests — the interim write guard until SSO.

Every POST/PUT/PATCH/DELETE under /api/v1 must carry the admin token, as
``Authorization: Bearer <token>`` or ``X-ORBITS-Admin-Token: <token>``. Reads
(GET/HEAD/OPTIONS) are never checked, so a missing or broken token configuration
can lock writes but never the dashboards.

Wired once, centrally: main.py adds ``require_admin_for_writes`` as a dependency
of the whole /api/v1 router, so new write routes are protected by default. The
few POSTs that are read-like or end-user actions are listed in ``OPEN_WRITES``
(with the reason) — adding a route there is a deliberate, reviewable decision.

Token source, first match wins:
  1. env ``ADMIN_TOKEN`` (on k8s: the optional Secret ``usm-secrets``)
  2. the Password field of the KeePass entry named by ``ADMIN_TOKEN_KEY``,
     through app/services/keepass.py (cached there for 24h)
Neither configured -> writes get 503 "admin token not configured" (fail closed).

The token is never logged. Rejections log method, path and peer only.
"""

import hmac
import logging
import threading
import time
from typing import Optional, Tuple

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings

logger = logging.getLogger("usm.auth")

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
TOKEN_HEADER = "X-ORBITS-Admin-Token"
# Response header that marks a 401/503 as coming from this guard (not from some
# other check), so the frontend only ever prompts for the admin token on these.
AUTH_STATE_HEADER = "X-ORBITS-Auth"
NOT_CONFIGURED_DETAIL = "admin token not configured"

# Writes that stay open, keyed by (method, route path relative to /api/v1).
# Keep this list short; every entry needs a reason.
OPEN_WRITES = {
    ("POST", "/chat"):
        "ask the AI assistant: read-only Text-to-SQL (validated SELECT on an allow-listed "
        "set of tables); an end-user action, not an admin one",
    ("POST", "/chat/stream"):
        "same as POST /chat, streamed as Server-Sent Events",
    ("POST", "/chat/feedback"):
        "thumbs up/down on a chat answer; an end-user action (a bare thumbs-down "
        "never teaches the router)",
    ("POST", "/hosts/storage-report"):
        "read-only report; POST only because the server-name list travels in the body",
}

# A KeePass lookup that failed is not retried for this long, so an unreachable
# broker can't stall every write request for its 15s timeout.
_KEEPASS_RETRY_S = 60.0
_kp_lock = threading.Lock()
_kp_failed_until = 0.0


def _route_path(request: Request) -> str:
    """The request path relative to the API prefix, e.g. '/chat/feedback'.

    Uses the (already percent-decoded) URL path, not scope['route'].path: since
    FastAPI's lazy include_router, the matched route's .path is relative to its own
    sub-router ('/stream', not '/chat/stream'). Allow-list entries have no path
    parameters, so an exact match on the URL is enough — and it cannot be bent:
    a path equal to an allow-listed one only ever matches that route."""
    path = request.url.path
    root = request.scope.get("root_path") or ""
    if root and path.startswith(root):
        path = path[len(root):]
    prefix = get_settings().api_v1_prefix.rstrip("/")
    if prefix and path.startswith(prefix):
        path = path[len(prefix):] or "/"
    return path.rstrip("/") or "/"


def is_open_write(method: str, path: str) -> bool:
    return (method.upper(), path.rstrip("/") or "/") in OPEN_WRITES


def needs_admin(method: str, path: str) -> bool:
    """True if a request with this method + route path must carry the admin token."""
    return method.upper() in WRITE_METHODS and not is_open_write(method, path)


def resolve_admin_token() -> Tuple[Optional[str], str]:
    """Return (token, source description). token is None when not configured or
    when the KeePass entry can't be read right now. Blocking (may call KeePass):
    call it from a thread in async code."""
    global _kp_failed_until
    s = get_settings()
    env_token = (s.admin_token.get_secret_value() or "").strip()
    if env_token:
        return env_token, "env ADMIN_TOKEN"
    key = (s.admin_token_key or "").strip()
    if not key:
        return None, "neither ADMIN_TOKEN nor ADMIN_TOKEN_KEY is set"

    with _kp_lock:
        if time.monotonic() < _kp_failed_until:
            return None, f"KeePass entry '{key}' unavailable (retrying shortly)"
    try:
        from app.services.keepass import get_credentials  # lazy: pulls in requests
        token = (get_credentials(key).get("password") or "").strip()
    except Exception as e:
        # Exception type only: the message can carry the broker URL.
        logger.warning("Admin token: KeePass entry '%s' unavailable (%s)", key, type(e).__name__)
        token = ""
    if not token:
        with _kp_lock:
            _kp_failed_until = time.monotonic() + _KEEPASS_RETRY_S
        return None, f"KeePass entry '{key}' unavailable or has an empty Password"
    return token, f"KeePass entry '{key}'"


def _presented_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        tok = auth[7:].strip()
        if tok:
            return tok
    tok = (request.headers.get(TOKEN_HEADER) or "").strip()
    return tok or None


def _peer(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


async def verify_admin(request: Request) -> None:
    """Raise 503 if no token is configured, 401 if the request lacks the right one."""
    s = get_settings()
    if (s.admin_token.get_secret_value() or "").strip():
        expected, _ = resolve_admin_token()          # env: no I/O
    else:
        expected, _ = await run_in_threadpool(resolve_admin_token)  # may hit KeePass
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=NOT_CONFIGURED_DETAIL,
            headers={AUTH_STATE_HEADER: "unconfigured"},
        )
    presented = _presented_token(request)
    if not presented:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin token required for this action.",
            headers={"WWW-Authenticate": "Bearer", AUTH_STATE_HEADER: "required"},
        )
    if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        logger.warning("admin: rejected token for %s %s from %s",
                       request.method, request.url.path, _peer(request))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin token.",
            headers={"WWW-Authenticate": "Bearer", AUTH_STATE_HEADER: "invalid"},
        )


async def require_admin_for_writes(request: Request) -> None:
    """Router-level dependency: admin token on every non-allow-listed write."""
    if not needs_admin(request.method, _route_path(request)):
        return
    await verify_admin(request)
    logger.info("admin: %s %s from %s", request.method, request.url.path, _peer(request))


def log_admin_token_status() -> bool:
    """Startup log line saying whether writes are possible. Returns configured?"""
    token, source = resolve_admin_token()
    if token:
        logger.info("Admin token: configured (source: %s). POST/PUT/PATCH/DELETE under "
                    "/api/v1 require it; reads and chat stay open.", source)
        return True
    logger.error("Admin token: NOT CONFIGURED — %s. Every admin write under /api/v1 will be "
                 "refused with 503 '%s' until ADMIN_TOKEN (k8s Secret usm-secrets) or "
                 "ADMIN_TOKEN_KEY (KeePass entry) is set. Reads are unaffected.",
                 source, NOT_CONFIGURED_DETAIL)
    return False


# ── GET /api/v1/auth/check ───────────────────────────────────────────────────
router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/check")
async def auth_check(request: Request):
    """Validate a presented admin token. No side effects.
    200 = valid, 401 = missing/invalid, 503 = no token configured on the server."""
    await verify_admin(request)
    return {"valid": True}
