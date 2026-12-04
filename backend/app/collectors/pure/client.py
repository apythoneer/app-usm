"""
Pure Storage REST API client (v1.19).
Handles authentication, session management, and raw API calls.
Reused by all Pure collector types.
"""

import logging
import urllib3
import requests
from typing import Optional, Any, Dict

from app.services.keepass import get_credentials
from app.core.config import get_settings
from app.collectors.base import (
    describe_credential_error, describe_http_status, describe_request_error, missing_credentials,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("usm.pure.client")
settings = get_settings()
API_VERSION = "1.19"
API_V2 = "2.17"  # v2 exposes NIC perf, provisioned/over-subscription, latency breakdown


class PureClient:
    """Thin session wrapper around the Pure Storage REST API."""

    def __init__(self, array_name: str, fqdn: Optional[str] = None,
                 mgmt_ip: Optional[str] = None):
        self.array_name = array_name
        # Candidate hosts in preference order: FQDN, management IP, then the bare
        # array name. The bare name only resolves where the resolver searches
        # corp.intranet (the on-prem host); inside k8s pods it doesn't, which made
        # every Pure array fail "Authentication failed" on the cluster. Same
        # fallback as the NetApp/StorageGrid clients.
        seen = set()
        self._hosts = [
            h for h in ((fqdn or "").strip(), (mgmt_ip or "").strip(), array_name)
            if h and not (h in seen or seen.add(h))
        ]
        self._set_host(self._hosts[0] if self._hosts else array_name)
        self.session: Optional[requests.Session] = None
        self._v2_token: Optional[str] = None
        self.last_error: Optional[str] = None   # classified reason for the last failure

    def _set_host(self, host: str):
        self.host = host
        self.base_url = f"https://{host}/api/{API_VERSION}"
        self.v2_base = f"https://{host}/api/{API_V2}"

    def authenticate(self) -> bool:
        self.last_error = None
        api_token = self._get_api_token()
        if not api_token:
            self.last_error = self.last_error or missing_credentials(f"PureStorage_API_{self.array_name}")
            logger.error(f"[{self.array_name}] No API token from KeePass")
            return False

        last_reason = None
        for host in self._hosts:
            session = requests.Session()
            session.verify = False
            session.headers["Content-Type"] = "application/json"
            try:
                resp = session.post(
                    f"https://{host}/api/{API_VERSION}/auth/session",
                    json={"api_token": api_token},
                    timeout=10,
                )
                if resp.status_code == 200:
                    self._set_host(host)
                    self.session = session
                    if host != self._hosts[0]:
                        logger.info(f"[{self.array_name}] Reached via fallback host {host}")
                    return True
                # The array answered but rejected the token — another address for
                # the same array won't help.
                self.last_error = describe_http_status(resp.status_code, host)
                logger.error(f"[{self.array_name}] Auth HTTP {resp.status_code} from {host} "
                             f"(API token rejected — check KeePass PureStorage_API_{self.array_name})")
                return False
            except Exception as e:
                last_reason = describe_request_error(e, host)
        self.last_error = last_reason or "no host to try"
        logger.error(f"[{self.array_name}] Cannot reach any host {self._hosts} ({last_reason})")
        return False

    def get(self, endpoint: str, params: Dict = None) -> Optional[Any]:
        """GET request, returns parsed JSON or None on failure."""
        if not self.session:
            return None
        try:
            resp = self.session.get(
                f"{self.base_url}/{endpoint.lstrip('/')}",
                params=params,
                timeout=15,
            )
            if resp.status_code == 200:
                return resp.json()
            self.last_error = describe_http_status(resp.status_code, self.host, f"GET {endpoint}")
            logger.warning(f"[{self.array_name}] GET {endpoint} → HTTP {resp.status_code}")
        except Exception as e:
            self.last_error = f"GET {endpoint}: " + describe_request_error(e, self.host)
            logger.error(f"[{self.array_name}] GET {endpoint} error: {e}")
        return None

    def get_v2(self, endpoint: str, params: Dict = None) -> Optional[list]:
        """GET a v2 REST resource (returns the `items` list) or None. Lazily logs
        into v2 (POST /login with the api-token header -> x-auth-token) on first use;
        the token is cached on the client. Best-effort: any failure returns None so
        v2 metrics are additive and never break the v1 collection."""
        if not self.session:
            return None
        if not self._v2_token:
            try:
                token = self._get_api_token()
                r = self.session.post(f"{self.v2_base}/login", headers={"api-token": token}, timeout=10)
                self._v2_token = r.headers.get("x-auth-token")
            except Exception as e:
                logger.debug(f"[{self.array_name}] v2 login failed: {e}")
                return None
        if not self._v2_token:
            return None
        try:
            resp = self.session.get(
                f"{self.v2_base}/{endpoint.lstrip('/')}",
                headers={"x-auth-token": self._v2_token},
                params=params, timeout=20,
            )
            if resp.status_code == 200:
                j = resp.json()
                return j.get("items", j) if isinstance(j, dict) else j
            self.last_error = describe_http_status(resp.status_code, self.host, f"REST 2 GET {endpoint}")
            logger.debug(f"[{self.array_name}] v2 GET {endpoint} -> {resp.status_code}")
        except Exception as e:
            self.last_error = f"REST 2 GET {endpoint}: " + describe_request_error(e, self.host)
            logger.debug(f"[{self.array_name}] v2 GET {endpoint} error: {e}")
        return None

    def disconnect(self):
        if self.session:
            # End the REST 2 session too: get_v2() opens one per collector run and it
            # was never closed, leaving sessions to pile up on the array until they
            # timed out.
            if self._v2_token:
                try:
                    self.session.post(f"{self.v2_base}/logout",
                                      headers={"x-auth-token": self._v2_token}, timeout=5)
                except Exception:
                    pass
                self._v2_token = None
            try:
                self.session.delete(f"{self.base_url}/auth/session", timeout=5)
            except Exception:
                pass
            self.session = None

    def _get_api_token(self) -> Optional[str]:
        """Fetch per-array API token from KeePass."""
        key = f"PureStorage_API_{self.array_name}"
        try:
            creds = get_credentials(key)
            return creds.get("password") or creds.get("Password")
        except Exception as e:
            self.last_error = describe_credential_error(e, key)
            logger.error(f"[{self.array_name}] KeePass error: {e}")
            return None

    def __enter__(self):
        self.authenticate()
        return self

    def __exit__(self, *args):
        self.disconnect()
