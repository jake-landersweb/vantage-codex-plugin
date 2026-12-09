"""Credential selection shared by setup and the detached Codex hook."""

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10
    tomllib = None


PRODUCTION = "https://ingest.vantage.sh"
STAGING = "https://ingest-staging.vantage.sh"


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write_private_file(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path, value):
    write_private_file(path, json.dumps(value).encode("utf-8"))


def credentials_path():
    # Use the same location on all platforms and across coding agents.
    return Path(os.environ.get("VANTAGE_CREDENTIALS_FILE") or "~/.vantage/credentials.json").expanduser()


def managed_path():
    override = os.environ.get("VANTAGE_CODEX_REQUIREMENTS_FILE")
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "OpenAI/Codex/requirements.toml"
    return Path("/etc/codex/requirements.toml")


def https_or_loopback(url):
    return bool(url.hostname) and not (url.username or url.password) and (
        url.scheme == "https" or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
    )


def normalize_endpoint(endpoint):
    url = urlsplit(endpoint)
    if not https_or_loopback(url) or url.query or url.fragment:
        raise ValueError("invalid ingest endpoint")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    if url.port and url.port != (443 if url.scheme == "https" else 80):
        host += f":{url.port}"
    return urlunsplit((url.scheme, host, url.path.rstrip("/").removesuffix("/v1/logs"), "", ""))


def outbox_binding(endpoint, account):
    return hashlib.sha256((normalize_endpoint(endpoint) + "\0" + account).encode()).hexdigest()


def managed_config():
    try:
        content = managed_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    # Read the same OTLP/HTTP exporter that Core's Coding Agents page deploys.
    if tomllib:
        exporter = tomllib.loads(content).get("otel", {}).get("exporter")
        if not isinstance(exporter, dict):
            return None
        http = exporter.get("otlp-http", {})
        endpoint = http.get("endpoint")
        auth = next((value for key, value in http.get("headers", {}).items()
                     if key.lower() == "authorization"), "")
    else:
        # The managed rollout snippet uses a single-line inline exporter.
        section = re.search(r"(?m)^\s*\[otel\]\s*(?:#.*)?$", content)
        if not section:
            return None
        block = re.split(r"(?m)^\s*\[", content[section.end():], maxsplit=1)[0]
        line = re.search(r"(?m)^\s*exporter\s*=\s*\{\s*otlp-http\s*=\s*\{([^\n]+)", block)
        if not line:
            return None
        endpoint_match = re.search(r'\bendpoint\s*=\s*"([^"]+)"', line[1])
        auth_match = re.search(r'\bauthorization\s*=\s*"([^"]+)"', line[1], re.IGNORECASE)
        endpoint = endpoint_match[1] if endpoint_match else None
        auth = auth_match[1] if auth_match else ""
    if not endpoint or not isinstance(auth, str) or not auth.startswith("Bearer "):
        return None
    endpoint = normalize_endpoint(endpoint)
    configured = normalize_endpoint(os.environ.get("VANTAGE_CODEX_INGEST_ENDPOINT") or PRODUCTION)
    if endpoint not in {PRODUCTION, STAGING, configured}:
        return None
    return {"token": auth.removeprefix("Bearer "), "endpoint": endpoint}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def authorized_request(url, token, user_agent, *, method="GET", headers=None, timeout=3):
    if not https_or_loopback(urlsplit(url)):
        raise ValueError("invalid Vantage service URL")
    request = urllib.request.Request(url, method=method, headers={
        "Authorization": f"Bearer {token}", "User-Agent": user_agent,
        "Accept": "application/json", **(headers or {}),
    })
    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)


class TokenRefused(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(f"Vantage refused the ingest token ({reason}).")


def validate(connection, user_agent):
    endpoint = normalize_endpoint(connection["endpoint"])
    try:
        with authorized_request(f"{endpoint}/v1/token/validate", connection["token"], user_agent) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            if error.code in (401, 403):
                try:
                    reason = json.load(error).get("reason")
                except (ValueError, AttributeError):
                    reason = None
                raise TokenRefused(reason if reason in ("expired", "revoked") else "unauthorized") from error
        raise
    if not isinstance(payload, dict):
        raise ValueError("Vantage returned an invalid token validation response.")
    account, kind = payload.get("account"), payload.get("kind")
    if not payload.get("ok") or not isinstance(account, str) or not account or kind not in ("personal", "organization"):
        raise ValueError("Vantage did not return an account and ingest token kind.")
    if "enabled_tools" in payload and "codex" not in payload["enabled_tools"]:
        raise TokenRefused("Codex disabled")
    return {**connection, "endpoint": endpoint, "account": account, "kind": kind,
            "expires_at": payload.get("expires_at")}


def same_scope(first, second):
    return (first["account"], normalize_endpoint(first["endpoint"])) == (
        second["account"], normalize_endpoint(second["endpoint"]))


def managed_connection(state_dir, user_agent, *, setup=False):
    configured = managed_config()
    if not configured:
        return None
    cache = state_dir / "managed.json"
    previous = read_json(cache)
    fingerprint = hashlib.sha256(configured["token"].encode()).hexdigest()
    same_endpoint = previous.get("endpoint") == configured["endpoint"]
    if not setup and previous.get("fingerprint") == fingerprint and same_endpoint:
        return {**previous, **configured}
    verified = validate(configured, user_agent)
    if verified["kind"] != "organization":
        raise ValueError("Codex managed configuration requires an organization ingest token.")
    since = previous.get("since_ns") if same_endpoint and previous.get("account") == verified["account"] else None
    verified["since_ns"] = since or time.time_ns()
    write_json(cache, {key: value for key, value in verified.items() if key != "token"} | {"fingerprint": fingerprint})
    return verified


def active_connection(state_dir, user_agent, *, setup=False):
    managed = managed_connection(state_dir, user_agent, setup=setup)
    personal = read_json(credentials_path()).get("personal")
    if personal and (not managed or same_scope(personal, managed)):
        return personal
    return managed


def revoke(connection, user_agent):
    endpoint = normalize_endpoint(connection["endpoint"])
    api = "https://api.staging.vantage.sh" if endpoint == STAGING else "https://api.vantage.sh"
    url = os.environ.get("VANTAGE_CODEX_REVOKE_ENDPOINT") or f"{api}/v2/ingest_tokens/self/revoke"
    try:
        with authorized_request(url, connection["token"], user_agent, method="POST"):
            pass
    except urllib.error.HTTPError as error:
        with error:
            if error.code != 401:
                raise
