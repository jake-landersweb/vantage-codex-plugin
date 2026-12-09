# Vantage Codex plugin

This repository is the local Codex plugin marketplace for Vantage.

## Test

Run the dependency-free Python test suites:

```sh
./bin/test
```

## Install from this checkout

From the repository root:

```sh
./bin/install-local
```

The installer replaces any existing local `vantage-codex-plugin` marketplace registration,
installs `vantage@vantage-codex-plugin` from this checkout, and prints the active source.
Start a new Codex session after installation so Codex reloads the plugin.

After editing the plugin, run `./bin/install-local` again to refresh the installed copy.

## Connect Codex

In Codex, ask **“Set up Vantage telemetry.”** Trust the Vantage hooks in
Settings > Hooks and restart Codex after setup. The plugin uses
`~/.vantage/credentials.json` for the personal credential shared by coding
agents. Setup opens browser sign-in when it needs a new credential.

Administrators can deploy the Coding Agents settings page's `[otel]` exporter
block with an organization token in `/etc/codex/requirements.toml` on macOS and
Linux or `%ProgramData%\OpenAI\Codex\requirements.toml` on Windows. The
attribution hooks use the personal token when it belongs to the same Vantage
account and ingest endpoint. Otherwise they use the organization token.
Codex applies the administrator's managed exporter to its native usage logs.
[Codex managed OpenTelemetry settings](https://learn.chatgpt.com/docs/enterprise/managed-configuration#enforce-opentelemetry-settings)

Ask Codex to **“Sign in to Vantage again”** to replace a personal credential.
The previous token gets one final flush attempt before revocation. The
account's queue and worktree identifiers persist across rotation.

To disconnect or before removing the plugin, ask Codex to **“Remove Vantage
telemetry.”** Removal attempts a final flush, clears the local Codex outbox,
and revokes the shared personal credential. Other agents using that credential
will need to reconnect. If you installed from this checkout, `./bin/uninstall-local`
performs both cleanup and plugin removal.

After upgrading, run setup to refresh the copied hook launcher. It finds
the newest installed Vantage hook in the supported Codex plugin caches.

The attribution sender uses gzipped OTLP/HTTP protobuf on every platform.
Setup requires Python 3.9+ with SQLite and TLS 1.2 support. On macOS and Linux,
the sender uses curl with the system trust store. Set `VANTAGE_CODEX_PYTHON`
or `VANTAGE_CODEX_CURL` to an executable path to use a specific installation.

On Windows, use the [Python Install Manager](https://docs.python.org/3/using/windows.html)
and confirm that `python3 --version` reports Python 3.9 or newer so Codex can
start the bundled MCP server. If `python3` opens the Microsoft Store, check that
the Python Install Manager is installed and its app execution aliases are enabled.
The installed hooks use the full path to the Python interpreter that ran setup.
Rerun Vantage setup to refresh existing hooks or after moving that Python installation.
Keep `CODEX_HOME` in a private directory in your Windows user profile so
credentials inherit its access permissions.

## What gets recorded

When a turn ends in a github.com checkout, the background sender uses the
developer's existing `gh` login to look up the PR for that branch. A verified
match adds the PR ID (`owner/repo#number`), URL, provider (`github`), and opening
time from GitHub. The lookup requires `gh` on the plugin's PATH with access to
the repository.
GitHub credentials stay with `gh`.

Repository, worktree, branch, and commit attribution use Git. The hook also
records the default ref when available and the ticket ID when the branch name
contains exactly one distinct ticket ID, such as `VAN-1234`. The branch ticket
fills the `ticket_id` tag when the classifier leaves it unset and the resulting
tags fit within the tag limits.

An observed turn hook adds the Tokenomics tag `hooks_ran=true`. A successful
classifier save for the same turn adds `classifier_ran=true`, even if the
classifier saves no tags. Inherited tags leave the classifier signal unset.
Recovery from a rollout file alone leaves the hook signal unset. The observed
signals are also exported as diagnostic booleans, including when the turn
has reached the tag limit.

If Git is unavailable, setup shows a warning and continues.
Usage reporting and classifier tags can still work.

Each user prompt opens a turn snapshot with Git context, effective Git
`user.name` and `user.email`, model request fingerprints, and classifier tags.
At session start, the hook uses the active ingest token to fetch structured
classifier rules and the account's commit-message policy. It reuses the cached
rules after a 304 or a refresh failure and passes the rules inline to Codex.
An unchanged follow-up inherits classification when the worktree, branch, and
rules match. A task change can update the tags with `set_turn_attribution`.

The first attribution write may prompt for approval. **Always allow** remembers
the choice. To attach a confirmed GitHub login, find the active login for the
repository host with `gh auth status` and set
`git config --local vantage.github.com.githubLogin <login>` for github.com.
Use the repository's hostname in the config key. A local value overrides a
global value for the same host.

The hook records HEAD reflog changes and re-observes commits from feature
branches for up to 14 days. The account's commit-message policy controls
whether these observations include full messages, ticket IDs, or neither.

The hook checks for Git changes at prompt, turn, and session
boundaries. It reuses local observations while the worktree's HEAD, current
ref, and Git configuration are unchanged. Codex turn attribution includes
the running plugin version and, when observed at session start or resume,
the configured Vantage hook events as a sorted JSON string.

On macOS and Linux, the model-request hook queues its input in private files under
`${CODEX_HOME:-~/.codex}/vantage/model-requests`. The turn-end hook reads those
files in a batch and removes them after committing the evidence to SQLite.
Session start and shutdown also drain files left by an interrupted turn.
On Windows, the Python hook records each model request directly in SQLite.

Hooks commit evidence to a private SQLite outbox under
`${CODEX_HOME:-~/.codex}/vantage/outbox`. One detached sender per ingest endpoint and account
retries delivery. Session and turn lifecycle events trigger incremental
recovery from Codex rollouts, including eligible threads created after setup
whose hooks never fired. Recovering nested rollout files also records the immediate spawning thread and the causal root turn. Recovered `vntg.event.request_correlation` events
include the `rate_limits` object as a JSON string when the rollout contains a
matching `token_count` entry or a single candidate with a rate-limit snapshot.
Billing continues to use native usage.

## Measuring the outbox

Ask Codex for **“Vantage telemetry status”** to see connection mode, queue
depth, the last acknowledgement, and rejection counts. The setup script's
`--status` flag provides the same output.

The detached sender retries authentication and transient failures. It moves
permanent client failures to the local dead-letter queue and counts rejected
records on partial acknowledgements. Queued payloads and dead letters are
retained for up to 14 days, with a cap of 20,000 rows or 32 MiB of payloads per
queue. Session checkpoints and turn revisions persist independently.

`SessionStart` can show a notice for ingest authorization failures, a backlog
without an acknowledgement for more than 24 hours, or missing Git email.
Each notice appears at most once per day for an account and endpoint.

To retry delivery and recover pending rollouts from the local checkout on Unix:

```sh
sh "${CODEX_HOME:-$HOME/.codex}/vantage/hooks/run_vantage_codex_hook.sh" recover
```

On Windows, run `run_vantage_codex_hook.py recover` with Python from
`$env:CODEX_HOME/vantage/hooks` or `$HOME/.codex/vantage/hooks`.
