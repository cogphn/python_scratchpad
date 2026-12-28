"""Minimal Proxmox VE API client — stdlib only, no third-party deps.

Auth supports either an API token (preferred) or user + password:

    PVE_TOKEN_ID=root@pam!recreate
    PVE_TOKEN_SECRET=<uuid from the UI>

    UN=root
    PROXMOX_PW=<password>

Optional: PVE_HOST (default 10.30.23.230:8006).
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_HOST = "10.30.23.230:8006"
ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(ROOT, ".env")


def load_env(path: str = ENV_PATH) -> dict[str, str]:
    """Parse a KEY=VALUE file. Returns {} when the file does not exist."""
    env: dict[str, str] = {}
    if not os.path.exists(path):
        return env
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


class PVEAPIError(RuntimeError):
    """A non-2xx answer from the Proxmox API."""

    def __init__(self, method: str, path: str, code: int, body: str):
        super().__init__(f"{method} {path} -> HTTP {code}: {body.strip()}")
        self.method = method
        self.path = path
        self.code = code
        self.body = body


class HttpTransport:
    """Default transport: real HTTPS. Swapped for a fake in tests."""

    def __init__(self, verify_tls: bool = False, timeout: int = 120):
        self.timeout = timeout
        self.ctx = ssl.create_default_context()
        if not verify_tls:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def __call__(self, url: str, method: str, headers: dict[str, str],
                 body: bytes | None) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()


class PVE:
    """Thin Proxmox VE API wrapper.

    `env` is a dict of credentials (see module docstring); when omitted it is
    read from .env next to this file. `transport` accepts any callable with the
    HttpTransport signature, which is how the tests run without a network.
    """

    def __init__(self, host: str | None = None, env: dict[str, str] | None = None,
                 transport=None, verify_tls: bool = False,
                 user: str | None = None, password: str | None = None):
        env = load_env() if env is None else env
        self.host = host or env.get("PVE_HOST", DEFAULT_HOST)
        self.base = f"https://{self.host}/api2/json"
        self.transport = transport or HttpTransport(verify_tls)
        self.csrf: str | None = None
        self.auth_headers: dict[str, str] = {}

        token_id = env.get("PVE_TOKEN_ID")
        token_secret = env.get("PVE_TOKEN_SECRET")
        if token_id and token_secret:
            self.auth_headers = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        else:
            self._login(user or env.get("UN", "root"), password or env["PROXMOX_PW"])

    # -- auth ---------------------------------------------------------------
    def _login(self, user: str, password: str) -> None:
        if "@" not in user:
            user = f"{user}@pam"
        data = urllib.parse.urlencode({"username": user, "password": password}).encode()
        status, raw = self.transport(
            self.base + "/access/ticket", "POST", {}, data)
        if status // 100 != 2:
            raise PVEAPIError("POST", "/access/ticket", status, raw.decode(errors="replace"))
        payload = json.loads(raw)["data"]
        # pveproxy answers DELETE only when the ticket arrives as a cookie,
        # so ticket auth always goes in the Cookie header.
        self.auth_headers = {"Cookie": f"PVEAuthCookie={payload['ticket']}"}
        self.csrf = payload["CSRFPreventionToken"]

    # -- verbs --------------------------------------------------------------
    def request(self, method: str, path: str, params: dict | None = None):
        params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        url = self.base + path
        headers: dict[str, str] = dict(self.auth_headers)
        body: bytes | None = None
        if method in ("GET", "DELETE"):
            # PVE rejects a body on DELETE ("Unexpected content for method")
            if params:
                url += "?" + urllib.parse.urlencode(sorted(params.items()))
        else:
            body = urllib.parse.urlencode(params).encode()
        if method != "GET" and self.csrf:
            # ticket auth needs the CSRF token on every write, DELETE included
            headers["CSRFPreventionToken"] = self.csrf
        status, raw = self.transport(url, method, headers, body)
        if status // 100 != 2:
            raise PVEAPIError(method, path, status, raw.decode(errors="replace"))
        if not raw:
            return None
        return json.loads(raw).get("data")

    def get(self, path: str, **params):
        return self.request("GET", path, params)

    def post(self, path: str, **params):
        return self.request("POST", path, params)

    def put(self, path: str, **params):
        return self.request("PUT", path, params)

    def delete(self, path: str, **params):
        return self.request("DELETE", path, params)

    # -- convenience --------------------------------------------------------
    def node(self) -> str:
        """Name of the first online node (single-node labs are the target)."""
        for entry in self.get("/nodes"):
            if entry.get("status") == "online":
                return entry["node"]
        raise PVEAPIError("GET", "/nodes", 200, "no online node found")

    def wait_task(self, node: str, upid: str, timeout_s: int = 900) -> str:
        """Poll a task until it stops. Returns exitstatus ('OK' on success)."""
        import time
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            status = self.get(f"/nodes/{node}/tasks/{urllib.parse.quote(upid, safe='')}/status")
            if status.get("status") == "stopped":
                return status.get("exitstatus", "unknown")
            time.sleep(2)
        raise TimeoutError(f"task {upid} still running after {timeout_s}s")


if __name__ == "__main__":
    client = PVE()
    print("version:", client.get("/version"))
    print("node:", client.node())
