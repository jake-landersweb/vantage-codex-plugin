#!/usr/bin/env python3
"""Configure Codex OpenTelemetry log export to Vantage."""

import argparse
import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import runpy
import shlex
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from functools import lru_cache


BEGIN = "# BEGIN Vantage telemetry (managed by the Vantage plugin; rerun setup to change it)"
END = "# END Vantage telemetry"
STAGING_INGEST_ENDPOINT = "https://ingest-staging.vantage.sh/v1/logs"
INGEST_ENDPOINT = os.environ.get("VANTAGE_CODEX_INGEST_ENDPOINT", "https://ingest.vantage.sh/v1/logs")
CLAIM_ENDPOINT = os.environ.get(
    "VANTAGE_CODEX_CLAIM_ENDPOINT", "https://api.vantage.sh/plugins/codex_telemetry_setup/claim"
)
AUTHORIZATION_ENDPOINT = os.environ.get(
    "VANTAGE_CODEX_AUTHORIZATION_ENDPOINT", "https://console.vantage.sh/codex/telemetry/authorize"
)
AUTHORIZATION_TIMEOUT = 60 * 60
POLL_INTERVAL = 2
MAX_POLL_INTERVAL = 10
REQUEST_TIMEOUT = max(1, min(300, float(os.environ.get("VANTAGE_CODEX_REQUEST_TIMEOUT", "15"))))
MANAGED_KEYS = (
    "exporter",
    "log_user_prompt",
    "log_agent_responses",
    "log_guardian_assessments",
    "tool_result",
)
TABLE = re.compile(r"^\s*\[")
OTEL_TABLE = re.compile(r"^\s*\[\s*otel\s*\]\s*(?:#.*)?$")
OTEL_CONFIG = re.compile(r"^\s*(?:\[+\s*otel(?:\.|\s*\])|otel(?:\.|\s*=))")
TOKEN = re.compile(r'authorization\s*=\s*"Bearer ([A-Za-z0-9._~+/=\-]{8,512})"')
PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
try:
    PLUGIN_VERSION = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
except (OSError, ValueError, TypeError, KeyError):
    PLUGIN_VERSION = "unknown"
if not isinstance(PLUGIN_VERSION, str) or not PLUGIN_VERSION:
    PLUGIN_VERSION = "unknown"
USER_AGENT = "vantage-codex-plugin/%s" % PLUGIN_VERSION
BUNDLED_HOOKS_DIR = PLUGIN_ROOT / "hooks"
sys.path.insert(0, str(BUNDLED_HOOKS_DIR))
import credentials
HOOK_SCRIPT_NAMES = ("run_vantage_codex_hook.sh", "run_vantage_codex_hook.py")
MIN_PYTHON = (3, 9)
MISSING_REQUIREMENTS_EXIT = 6
TLS_ERROR_EXIT = 7
CERTIFICATE_ERROR_EXIT = 8
CERTIFICATE_ERROR_MESSAGE = (
    "Python can't verify Vantage's certificate. If you installed Python from python.org, "
    "run 'Install Certificates.command'. On a company network, set SSL_CERT_FILE to "
    "your company's CA bundle."
)
REQUIREMENT_MESSAGES = {
    "python_version": "Python 3.9 or newer is required. Install a newer Python 3, or set VANTAGE_CODEX_PYTHON to one.",
    "python_tls": (
        "Your Python can't negotiate a supported TLS version with Vantage. "
        "Install Python from Homebrew (`brew install python`) or python.org, "
        "or set VANTAGE_CODEX_PYTHON to one that supports TLS 1.2."
    ),
    "sqlite": "Python's sqlite3 module is missing. Install a Python 3 build that includes SQLite.",
    "curl_missing": "curl is unavailable. Install curl or set VANTAGE_CODEX_CURL to its full path.",
}
WARNING_MESSAGES = {
    "git_attribution": (
        "Install Git for repository, worktree, branch, and commit attribution. "
        "Usage reporting and classifier tags can still work."
    ),
}


def requirement_problems(*, version=None, os_name=None, which=shutil.which):
    """Return the IDs of missing prerequisites, in the order a user should fix them."""
    version = tuple(sys.version_info[:2] if version is None else version)
    os_name = os.name if os_name is None else os_name
    problems = []
    if version < MIN_PYTHON:
        problems.append("python_version")
    if not ssl.HAS_TLSv1_2:
        problems.append("python_tls")
    try:
        import sqlite3  # noqa: F401 - the attribution outbox needs it
    except ImportError:
        problems.append("sqlite")
    if os_name == "nt":
        return problems
    curl = os.environ.get("VANTAGE_CODEX_CURL") or "curl"
    if not which(curl):
        problems.append("curl_missing")
    return problems


def requirement_warnings(run=subprocess.run):
    try:
        completed = run(["git", "--version"], capture_output=True, text=True, timeout=0.5, check=False)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ["git_attribution"]
    if completed.returncode != 0 or not completed.stdout.startswith("git version "):
        return ["git_attribution"]
    return []


def report_requirement_problems(problems, stream=None):
    stream = stream or sys.stderr
    print("Vantage telemetry setup needs a few things first:", file=stream)
    for problem in problems:
        # The MCP server reads only the ID before the first space.
        print("requirement:%s %s" % (problem, REQUIREMENT_MESSAGES[problem]), file=stream)


def codex_home_path():
    configured = os.environ.get("CODEX_HOME")
    return pathlib.Path(configured or "~/.codex").expanduser()


def config_path():
    return str(codex_home_path() / "config.toml")


def user_hooks_path():
    return codex_home_path() / "hooks.json"


def managed_hooks_dir():
    return codex_home_path() / "vantage" / "hooks"


def state_directory():
    return codex_home_path() / "vantage"


def hook_handler(event_name):
    hooks_dir = managed_hooks_dir()
    shell_script = hooks_dir / "run_vantage_codex_hook.sh"
    handler = {
        "type": "command",
        "command": "sh %s" % shlex.quote(str(shell_script)),
        "commandWindows": bundled_hook()["windows_hook_command"](hooks_dir),
        "timeout": 3 if event_name == "SessionEnd" else 15,
        "statusMessage": {
            "SessionStart": "Refreshing Vantage attribution",
            "UserPromptSubmit": "Loading Vantage attribution",
        }.get(event_name, "Recording Vantage usage"),
    }
    if event_name == "PostModelRequest":
        handler["command"] += " spool"
    if event_name == "Stop":
        handler["async"] = True
    return handler


@lru_cache(maxsize=1)
def bundled_hook():
    return runpy.run_path(str(BUNDLED_HOOKS_DIR / "vantage_codex_hook.py"))


def is_managed_hook(handler):
    return bundled_hook()["is_managed_hook"](handler, managed_hooks_dir())


def remove_managed_hook_handlers(groups):
    if not isinstance(groups, list):
        raise ValueError("a Vantage hook event is not a list")

    result = []
    changed = False
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            result.append(group)
            continue
        remaining = [handler for handler in group["hooks"] if not is_managed_hook(handler)]
        if len(remaining) == len(group["hooks"]):
            result.append(group)
            continue
        changed = True
        if remaining:
            updated = dict(group)
            updated["hooks"] = remaining
            result.append(updated)
    return result, changed


def load_user_hooks():
    path = user_hooks_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("%s could not be read safely" % path) from error
    if not isinstance(payload, dict):
        raise ValueError("%s must contain a JSON object" % path)
    hooks = payload.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise ValueError("the hooks value in %s must be a JSON object" % path)
    return payload


def write_file(path, content, mode=0o600):
    path = pathlib.Path(path)
    credentials.write_private_file(path, content)
    if mode != 0o600:
        path.chmod(mode)


def write_user_hooks(payload):
    content = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    write_file(user_hooks_path(), content)


def remove_legacy_credentials():
    state = state_directory()
    for name in ("connection.json", "classifier_read_token", "classifier.md", "classifier.etag"):
        (state / name).unlink(missing_ok=True)


def copy_managed_hook_scripts():
    destination = managed_hooks_dir()
    for name in HOOK_SCRIPT_NAMES:
        source = BUNDLED_HOOKS_DIR / name
        write_file(destination / name, source.read_bytes(), mode=0o700)
    if os.name == "nt":
        interpreter = sys.executable.replace("'", "''")
        launcher = (
            "$ErrorActionPreference = 'Stop'\n"
            f"& '{interpreter}' -I (Join-Path $PSScriptRoot 'run_vantage_codex_hook.py')\n"
            "exit $LASTEXITCODE\n"
        )
        write_file(destination / "run_vantage_codex_hook.ps1", launcher.encode("utf-8-sig"))


HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PostModelRequest", "Stop", "SessionEnd")
LEGACY_HOOK_EVENTS = ("PreToolUse", "PostToolUse", "SubagentStart")


def install_user_hooks():
    payload = load_user_hooks()
    hooks = dict(payload.get("hooks") or {})
    strip_managed_hooks(hooks)
    for event_name in HOOK_EVENTS:
        hooks.setdefault(event_name, []).append({"hooks": [hook_handler(event_name)]})
    payload["hooks"] = hooks

    hook = bundled_hook()
    hook["write_hook_pointer"](os.environ)
    copy_managed_hook_scripts()
    write_user_hooks(payload)
    (state_directory() / "disabled").unlink(missing_ok=True)
    write_file(state_directory() / "enabled", b"")
    return user_hooks_path()


def remove_managed_hook_scripts():
    changed = False
    directory = managed_hooks_dir()
    paths = [directory / name for name in HOOK_SCRIPT_NAMES]
    paths.extend([directory / "run_vantage_codex_hook.ps1", directory.parent / "current",
                  directory.parent / "enabled"])
    for path in paths:
        try:
            path.unlink()
            changed = True
        except FileNotFoundError:
            pass
    try:
        shutil.rmtree(directory.parent / "model-requests")
        changed = True
    except FileNotFoundError:
        pass
    for path in (directory, directory.parent):
        try:
            path.rmdir()
        except OSError:
            pass
    return changed


def strip_managed_hooks(hooks):
    changed = False
    for event_name in (*HOOK_EVENTS, *LEGACY_HOOK_EVENTS):
        if event_name not in hooks:
            continue
        groups, event_changed = remove_managed_hook_handlers(hooks[event_name])
        if event_changed:
            changed = True
            if groups:
                hooks[event_name] = groups
            else:
                del hooks[event_name]
    return changed


def remove_user_hooks():
    path = user_hooks_path()
    payload = load_user_hooks()
    hooks = dict(payload.get("hooks") or {})
    changed = strip_managed_hooks(hooks)

    if changed:
        if hooks:
            payload["hooks"] = hooks
        else:
            payload.pop("hooks", None)
        if payload:
            write_user_hooks(payload)
        else:
            path.unlink(missing_ok=True)
    return remove_managed_hook_scripts() or changed


def install_user_hooks_or_report():
    try:
        path = install_user_hooks()
    except (OSError, UnicodeError, ValueError) as error:
        print("Vantage telemetry is configured, but its hooks could not be installed: %s" % error, file=sys.stderr)
        return False
    print("Installed or refreshed Vantage hooks in %s." % path)
    return True


def remove_managed_block(text):
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip().startswith("# BEGIN Vantage telemetry")]
    ends = [index for index, line in enumerate(lines) if line.strip().startswith(END)]
    if not starts and not ends:
        return lines, False
    if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
        raise ValueError("the Vantage telemetry block markers are invalid")
    del lines[starts[0] : ends[0] + 1]
    return lines, True


def otel_section(lines):
    headers = [index for index, line in enumerate(lines) if OTEL_TABLE.match(line)]
    if len(headers) > 1:
        raise ValueError("config.toml has more than one [otel] section")
    if not headers:
        return None, None
    start = headers[0]
    end = next((index for index in range(start + 1, len(lines)) if TABLE.match(lines[index])), len(lines))
    return start, end


def inspect_otel(lines):
    start, end = otel_section(lines)
    conflicts = set()
    has_environment = False

    for index, line in enumerate(lines):
        if start is not None and start < index < end:
            for key in MANAGED_KEYS:
                if re.match(r"^\s*%s\s*=" % re.escape(key), line):
                    conflicts.add(key)
            has_environment = has_environment or bool(re.match(r"^\s*environment\s*=", line))
            continue

        for key in MANAGED_KEYS:
            pattern = r"^\s*(?:otel\.%s\s*=|\[+\s*otel\.%s(?:\.|\s*\]))" % (key, key)
            if re.match(pattern, line):
                conflicts.add(key)
        has_environment = has_environment or bool(re.match(r"^\s*otel\.environment\s*=", line))

    if start is None and any(OTEL_CONFIG.match(line) for line in lines):
        conflicts.add("existing otel configuration")
    return start, has_environment, sorted(conflicts)


def vantage_exporter_token(lines, endpoint=None):
    endpoint = endpoint or INGEST_ENDPOINT
    start, end = otel_section(lines)
    candidates = []

    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or endpoint not in line:
            continue

        in_otel = start is not None and start < index < end
        assignment = r"^\s*exporter\s*=" if in_otel else r"^\s*otel\.exporter\s*="
        if not re.match(assignment, line):
            continue

        match = TOKEN.search(line)
        if match:
            candidates.append(match.group(1))

    return candidates[0] if len(set(candidates)) == 1 else None


def has_vantage_endpoint(lines):
    return any(INGEST_ENDPOINT in line and not line.lstrip().startswith("#") for line in lines)


def remove_managed_settings(lines):
    start, end = otel_section(lines)
    result = []

    for index, line in enumerate(lines):
        in_otel = start is not None and start < index < end
        if in_otel and any(re.match(r"^\s*%s\s*=" % re.escape(key), line) for key in MANAGED_KEYS):
            continue
        if any(re.match(r"^\s*otel\.%s\s*=" % re.escape(key), line) for key in MANAGED_KEYS):
            continue
        result.append(line)

    return result


def managed_block(connection, include_environment):
    lines = [BEGIN]
    if include_environment:
        environment = "staging" if connection["endpoint"] == credentials.STAGING else "production"
        lines.append('environment = "%s"' % environment)
    lines += [
        'exporter = { otlp-http = { endpoint = %s, protocol = "binary", headers = { authorization = %s } } }'
        % (json.dumps(connection["endpoint"] + "/v1/logs"), json.dumps("Bearer " + connection["token"])),
        "log_user_prompt = false",
        "log_agent_responses = false",
        "log_guardian_assessments = false",
        "tool_result = { max_bytes = 0 }",
        END,
    ]
    return lines


def open_authorization_url(authorization_url):
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["open", authorization_url],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return False
        return result.returncode == 0

    try:
        return webbrowser.open(authorization_url, new=1)
    except webbrowser.Error:
        return False


def browser_sign_in():
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    authorization_expires_at = int(time.time()) + AUTHORIZATION_TIMEOUT
    query = urllib.parse.urlencode(
        {
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "authorization_expires_at": authorization_expires_at,
        }
    )
    authorization_url = "%s?%s" % (AUTHORIZATION_ENDPOINT, query)

    if not open_authorization_url(authorization_url):
        raise ValueError("Vantage sign-in could not be opened in your browser.")
    return code_verifier, authorization_expires_at


class TLSConnectionError(ValueError):
    def __init__(self, message, exit_code):
        super().__init__(message)
        self.exit_code = exit_code


def raise_for_tls_error(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        raise TLSConnectionError(CERTIFICATE_ERROR_MESSAGE, CERTIFICATE_ERROR_EXIT) from error
    if isinstance(reason, ssl.SSLError) and getattr(reason, "reason", None) in {
        "TLSV1_ALERT_PROTOCOL_VERSION", "UNSUPPORTED_PROTOCOL",
    }:
        raise TLSConnectionError(REQUIREMENT_MESSAGES["python_tls"], TLS_ERROR_EXIT) from error


def wait_for_setup_credentials(code_verifier, authorization_expires_at):
    remaining = authorization_expires_at - time.time()
    if remaining <= 0:
        raise ValueError("Vantage sign-in timed out. Start setup again.")

    deadline = time.monotonic() + remaining
    poll_interval = POLL_INTERVAL
    while True:
        if time.monotonic() >= deadline:
            raise ValueError("Vantage sign-in timed out. Start setup again.")

        request = urllib.request.Request(
            CLAIM_ENDPOINT,
            data=json.dumps(
                {
                    "code_verifier": code_verifier,
                    "authorization_expires_at": authorization_expires_at,
                }
            ).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                payload = json.loads(response.read().decode("utf-8"))
                if response.status == 202:
                    if time.monotonic() >= deadline:
                        raise ValueError("Vantage sign-in timed out. Start setup again.")
                    time.sleep(poll_interval)
                    poll_interval = min(MAX_POLL_INTERVAL, poll_interval * 2)
                    continue
        except urllib.error.HTTPError as error:
            if error.code in (429, 503):
                error.close()
                if time.monotonic() >= deadline:
                    raise ValueError("Vantage could not finish setup. Start setup again.") from error
                time.sleep(poll_interval)
                poll_interval = min(MAX_POLL_INTERVAL, poll_interval * 2)
                continue
            try:
                detail = json.loads(error.read().decode("utf-8")).get(
                    "errors", ["Setup could not be completed."]
                )[0]
            except (json.JSONDecodeError, AttributeError, IndexError, TypeError):
                detail = "Setup could not be completed."
            finally:
                error.close()
            raise ValueError(detail) from error
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
            raise_for_tls_error(error)
            raise ValueError("Vantage could not be reached to complete setup.") from error

        token = payload.get("plaintext_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Vantage did not return an ingest credential.")
        return token.strip()


def verify_ingest_token(token):
    deadline = time.monotonic() + 5
    while True:
        try:
            return credentials.validate({"endpoint": INGEST_ENDPOINT, "token": token}, USER_AGENT)
        except credentials.TokenRefused as error:
            if error.reason != "unauthorized" or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)  # A newly issued token may still be propagating to ingest.
        except OSError as error:
            raise_for_tls_error(error)
            raise ValueError("Vantage could not be reached to validate the ingest credential.") from error


def revoke_personal(connection):
    if not connection or connection.get("kind") != "personal":
        return
    try:
        credentials.revoke(connection, USER_AGENT)
    except (OSError, ValueError):
        print("Vantage could not revoke the previous personal token. Revoke it in Vantage Coding Agents settings.",
              file=sys.stderr)


def flush_once(connection):
    if not connection:
        return
    try:
        import sqlite3
    except ImportError:
        return
    try:
        bundled_hook()["flush_once"](connection, codex_home_path())
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        print("Vantage could not complete the final telemetry flush.", file=sys.stderr)


def legacy_connection():
    return credentials.read_json(state_directory() / "connection.json")


def migrate_legacy(old, active):
    if not old.get("token") or not old.get("endpoint"):
        return None
    binding = hashlib.sha256((old["endpoint"] + "\0" + old["token"]).encode()).hexdigest()
    outbox = state_directory() / "outbox"
    legacy = outbox / binding
    if not legacy.is_dir():
        return None
    try:
        verified = active if old["token"] == active["token"] else credentials.validate(old, USER_AGENT)
    except (OSError, ValueError):
        return None
    destination = outbox / credentials.outbox_binding(verified["endpoint"], verified["account"])
    if not destination.exists():
        legacy.rename(destination)
    return {**verified, "since_ns": old.get("since_ns")}


def remove_telemetry(path, lines, configured):
    state = state_directory()
    personal = credentials.read_json(credentials.credentials_path()).get("personal")
    try:
        active = credentials.active_connection(state, USER_AGENT)
    except (OSError, ValueError):
        active = personal
    (state / "enabled").unlink(missing_ok=True)
    write_file(state / "disabled", b"")
    if configured:
        write_config(path, lines)
    flush_once(active)
    removed = remove_user_hooks()
    outbox = state / "outbox"
    if outbox.exists():
        shutil.rmtree(outbox)
        removed = True
    remove_legacy_credentials()
    for name in ("managed.json", "managed_auth_notice"):
        (state / name).unlink(missing_ok=True)
    if personal:
        store = credentials.read_json(credentials.credentials_path())
        if store.get("personal") == personal:
            del store["personal"]
            if store:
                credentials.write_json(credentials.credentials_path(), store)
            else:
                credentials.credentials_path().unlink(missing_ok=True)
        revoke_personal(personal)
    if configured or removed or personal:
        print("Removed Vantage telemetry. Restart Codex to apply.")
    else:
        print("Nothing to remove.")


def write_config(path, lines):
    content = ("\n".join(lines).rstrip("\n") + "\n").encode("utf-8")
    write_file(path, content)


def print_next_steps():
    print("Next steps:")
    print("1. Review and trust the Vantage hooks in Settings > Hooks.")
    print("2. Restart Codex.")
    print("3. Start a new conversation.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--remove", action="store_true", help="flush and remove Vantage telemetry")
    actions.add_argument("--sign-in", action="store_true", help="sign in again and replace the personal credential")
    actions.add_argument("--status", action="store_true", help="show connection and delivery status")
    actions.add_argument("--check-requirements", action="store_true", help="check prerequisites only")
    args = parser.parse_args()

    if args.status:
        hook = BUNDLED_HOOKS_DIR / "vantage_codex_hook.py"
        return subprocess.call([sys.executable, "-I", str(hook), "status"])
    if not args.remove:
        problems = requirement_problems()
        if problems:
            report_requirement_problems(problems)
            return MISSING_REQUIREMENTS_EXIT
        for warning in requirement_warnings():
            print("warning:%s %s" % (warning, WARNING_MESSAGES[warning]), file=sys.stderr)
        if args.check_requirements:
            print("All Vantage telemetry requirements are installed.")
            return 0

    path = pathlib.Path(config_path())
    try:
        original = path.read_text(encoding="utf-8") if path.exists() else ""
        lines, configured = remove_managed_block(original)
        otel_header, has_environment, conflicts = inspect_otel(lines)
        existing_vantage_token = vantage_exporter_token(lines) or vantage_exporter_token(lines, STAGING_INGEST_ENDPOINT)
    except (OSError, ValueError) as error:
        print("Could not read %s: %s" % (path, error), file=sys.stderr)
        return 1

    if args.remove:
        try:
            remove_telemetry(path, lines, configured)
        except (OSError, ValueError) as error:
            print("Could not remove Vantage files: %s" % error, file=sys.stderr)
            return 5
        return 0

    if existing_vantage_token:
        lines = remove_managed_settings(lines)
        otel_header, has_environment, conflicts = inspect_otel(lines)
    if conflicts or has_vantage_endpoint(lines):
        print("Existing OpenTelemetry settings in %s conflict with Vantage setup." % path, file=sys.stderr)
        return 3

    state = state_directory()
    try:
        # Fail before starting sign-in if an existing hooks file cannot be updated.
        load_user_hooks()
        store = credentials.read_json(credentials.credentials_path())
        previous = store.get("personal")
        old = legacy_connection()
        managed = credentials.managed_connection(state, USER_AGENT, setup=True)
        personal = previous
        if args.sign_in or not (personal or managed):
            legacy_token = old.get("token") or vantage_exporter_token(original.splitlines())
            if legacy_token and not args.sign_in and old.get("endpoint"):
                try:
                    personal = credentials.validate(old, USER_AGENT)
                except credentials.TokenRefused:
                    personal = None
                if personal and personal["kind"] != "personal":
                    personal = None
            if not personal or args.sign_in:
                code_verifier, expires_at = browser_sign_in()
                new_token = wait_for_setup_credentials(code_verifier, expires_at)
                personal = verify_ingest_token(new_token)
                if personal["kind"] != "personal":
                    raise ValueError("Browser sign-in did not return a personal ingest credential.")
        elif personal and (not managed or credentials.same_scope(personal, managed)):
            personal = credentials.validate(personal, USER_AGENT)
        if personal:
            if previous and credentials.same_scope(previous, personal):
                since = previous.get("since_ns")
            else:
                since = personal.get("since_ns")
            personal = {**personal, "since_ns": since or time.time_ns()}
        active = personal if personal and (not managed or credentials.same_scope(personal, managed)) else managed

        rotated = previous and previous["token"] != personal["token"]
        if rotated:
            # Preserve the account outbox and its salt across token rotations.
            flush_once(previous)
        upgraded = migrate_legacy(old, active)
        if upgraded and upgraded["kind"] == "personal" and upgraded["token"] != active["token"]:
            if not rotated or upgraded["token"] != previous["token"]:
                flush_once(upgraded)
                revoke_personal(upgraded)
        if personal and personal != previous:
            credentials.write_json(credentials.credentials_path(), {**store, "personal": personal})
        block = managed_block(active, not has_environment)
        if otel_header is None:
            lines += ([""] if lines else []) + ["[otel]"] + block
        else:
            lines[otel_header + 1:otel_header + 1] = block
        write_config(path, lines)
        if rotated:
            revoke_personal(previous)
        remove_legacy_credentials()
    except TLSConnectionError as error:
        print(error, file=sys.stderr)
        return error.exit_code
    except (OSError, ValueError, KeyError) as error:
        print("Could not complete Vantage setup: %s" % error, file=sys.stderr)
        return 2
    if not install_user_hooks_or_report():
        return 5
    if configured and not rotated and not args.sign_in:
        print("Vantage telemetry is already configured in %s." % path)
    else:
        print("Configured Vantage telemetry in %s." % path)
    print("Connection mode: %s." % active["kind"])
    print_next_steps()
    return 0


if __name__ == "__main__":
    sys.exit(main())
