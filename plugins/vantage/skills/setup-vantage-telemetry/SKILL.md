---
name: setup-vantage-telemetry
description: Configure, check, update, or remove Codex OpenTelemetry usage log export to Vantage.
---

# Set up Vantage telemetry

Call the bundled `connect_vantage_telemetry` tool. If its status is `pending`, call `check_vantage_telemetry_setup` up to three times. Report a final status immediately. If setup is still pending after three checks, ask the user to finish browser sign-in and reply `check Vantage setup`; do not promise that the background process will remain available.

For delivery status, call `vantage_telemetry_status`. When the user asks to sign in again, call `reconnect_vantage_telemetry` and check for completion as above.

When the user asks to check Vantage setup, call `check_vantage_telemetry_setup` first. If it returns `not_started`, explain that the previous local setup process stopped or expired and call `connect_vantage_telemetry` to start again. If it returns `pending`, check up to three times before handing control back in the same way.

If a status is `missing_requirements`, tell the user setup did not start, list each item from the tool's message with how to install it, and ask them to reply `set up Vantage telemetry` once they have. Do not install software yourself unless the user asks you to.

If setup succeeds with a Git warning, report the successful connection and explain how installing Git enables repository attribution.

If the Vantage setup tools are unavailable or report that Python is required, tell the user to install Python 3.9 or newer with SQLite support and make the `python3` command available. On Windows, suggest the Python Install Manager from python.org. Ask them to restart Codex and retry setup.

Do not run setup scripts directly, construct authorization URLs, or request or expose credentials.

Only when the user explicitly asks to remove Vantage telemetry, call the bundled `remove_vantage_telemetry` tool and report its result.

## Automatic attribution

After connecting, explain that `set_turn_attribution` saves tags and that **Always allow** remembers approval for this tool.

If the user wants to attach a GitHub login, identify the repository's origin host and use `gh auth status --active --json hosts --jq '.hosts[][] | {host,login}'` to find the active login on that host. Confirm the login and scope with the user before saving it using `git config --local "vantage.<hostname>.githubLogin" "<login>"`. Use `--global` if the user wants that login for all repositories on the host. Repository settings override the host default.
