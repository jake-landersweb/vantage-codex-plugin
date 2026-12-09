from contextlib import closing, redirect_stdout
import gzip
import io
import os
import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import shlex
import shutil
import sqlite3
import threading
import time
import sys
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[4] / "plugins/vantage/hooks"),
)
import vantage_codex_hook as store

launch = store.launch
handle, recover, drain = store.handle, store.recover, store.drain


class HookTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        home = patch.dict(os.environ, CODEX_HOME=str(self.root), HOME=str(self.root), USERPROFILE=str(self.root))
        home.start()
        self.addCleanup(home.stop)
        state = patch.object(store, "STATE", self.root / "state")
        state.start()
        self.addCleanup(state.stop)
        kick = patch.object(store, "launch")
        kick.start()
        self.addCleanup(kick.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)

    def payloads(self):
        return [
            json.loads(row[0])
            for row in self.db.execute("SELECT payload FROM outbox ORDER BY rowid")
        ]

    def submit(self, turn, session="s", branch="feature", head="abc", worktree="work", cwd=None):
        payload = {"session_id": session, "turn_id": turn, "hook_event_name": "UserPromptSubmit",
                   "cwd": str(cwd or self.root), "cli_version": "test"}
        facts = {"worktree": worktree, "branch": branch, "head": head} if worktree else {}
        with patch.object(
            store, "git_observation", return_value=(facts, None)
        ), redirect_stdout(io.StringIO()) as output:
            handle(self.db, "codex", payload)
        return json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]

    def tag(self, turn, *args):
        with patch.object(store, "load_connection"), patch.object(
            sys, "argv", ["hook", "tag", "codex", "s", turn, *args]
        ):
            store.main()

    def test_stop_exports_the_matching_fork_pr_without_inheriting_it(self):
        self.submit("first")
        self.tag("first", "--set", "purpose=development")
        facts = {"repository": "github.com/fork/core", "branch": "feature", "head": "abc"}
        candidates = [
            {"number": 4, "repo": "fork/core", "ref": "feature", "sha": "old", "state": "closed"},
            {
                "number": 7, "repo": "fork/core", "ref": "feature", "sha": "abc",
                "state": "closed", "created_at": "2026-11-04T10:00:00Z", "title": "Fix attribution lookup",
            },
            {"number": 9, "repo": "other/core", "ref": "feature", "sha": "abc", "state": "open"},
        ]
        responses = [{"fork": True, "full_name": "fork/core", "parent": "org/core"}, candidates]
        stop = {"session_id": "s", "turn_id": "first", "hook_event_name": "Stop", "cli_version": "test"}
        with patch.object(
            store, "git_observation", return_value=(facts, None)
        ), patch.object(store.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, stdout=json.dumps(response)) for response in responses
        ]) as gh:
            handle(self.db, "codex", stop)
            handle(self.db, "codex", {**stop, "hook_event_name": "SessionEnd"})
            gh.assert_not_called()
            with patch.object(store, "export", return_value=0) as export, patch.object(store, "recover"):
                store.send(self.db)
        self.assertEqual(gh.call_count, 2)
        self.assertIn("repos/org/core/pulls", gh.call_args.args[0])
        self.assertIn("head=fork:feature", gh.call_args.args[0])
        self.assertIn("title", gh.call_args.args[0][-1])
        _, rows = export.call_args.args
        state = json.loads(rows[-1][1]["vntg.meta.state"])
        self.assertEqual(state["tags"], {
            "hooks_ran": "true",
            "purpose": "development",
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_opened_at": "2026-11-04T10:00:00Z",
            "pull_request_title": "Fix attribution lookup",
        })
        self.assertEqual(state["tag_sources"]["pull_request_title"], "github")
        self.assertNotIn("pull_request_url", self.submit("next"))
        state = json.loads(self.payloads()[-1]["vntg.meta.state"])
        self.assertEqual(state["tags"], {"hooks_ran": "true", "purpose": "development"})

    def test_retryable_pr_lookup_keeps_job_and_uses_stop_capture_facts(self):
        stop = {"session_id": "s", "turn_id": "t", "hook_event_name": "Stop", "cli_version": "test"}
        git = {"branch": "main", "branch_is_default": True, "repository": "github.com/org/repo"}
        with patch.object(store, "git_observation", return_value=(git, None)):
            handle(self.db, "codex", {**stop, "turn_id": "default"})
            self.assertEqual(self.db.execute("SELECT count(*) FROM github_pr_lookups").fetchone(), (0,))
            git.update(branch="feature", branch_is_default=False)
            handle(self.db, "codex", stop)
        with patch.object(store, "SOURCE", "rollout"), patch.object(
            store, "github_pr_tags", side_effect=[None, {"pull_request_id": "org/repo#1"}]
        ) as gh:
            store.resolve_github_pr(self.db)
            store.resolve_github_pr(self.db)  # Job has a backoff.
            self.assertEqual(gh.call_count, 1)
            self.assertEqual(self.db.execute("SELECT count(*) FROM github_pr_lookups").fetchone(), (1,))
            self.db.execute("UPDATE pr_retries SET retry_at=0")
            store.resolve_github_pr(self.db)
        last = self.payloads()[-1]
        self.assertEqual(last["vntg.meta.capture_source"], "Stop")
        self.assertEqual(last["vntg.env.host.arch"], store.platform.machine())
        self.assertEqual(last["vntg.meta.pull_request_id"], "org/repo#1")
        self.assertEqual(self.db.execute("SELECT count(*) FROM github_pr_lookups").fetchone(), (0,))

    def test_classifier_pr_tags_take_precedence_over_github(self):
        github_tags = {
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_title": "GitHub title",
        }
        for pr_id in ("org/core#7", "org/core#8"):
            with self.subTest(pr_id=pr_id):
                classifier_tags = {"pull_request_id": pr_id, "pull_request_title": "Classifier title"}
                store.snapshot(
                    self.db, ("codex", "s", pr_id), tags=classifier_tags, tag_source="explicit",
                    changes={"github_pr_tags": github_tags},
                )
                payload = self.payloads()[-1]
                state = json.loads(payload["vntg.meta.state"])
                same_pr = pr_id == github_tags["pull_request_id"]
                expected = {**github_tags, **classifier_tags} if same_pr else classifier_tags
                self.assertEqual(state["tags"], expected)
                self.assertEqual(state["tag_sources"]["pull_request_id"], "explicit")
                self.assertEqual(state["tag_sources"]["pull_request_title"], "explicit")
                self.assertEqual(payload["vntg.tag.pull_request_id"], pr_id)
                self.assertEqual(payload["vntg.tag.pull_request_title"], "Classifier title")
                self.assertNotIn("vntg.meta.pull_request_title", payload)
                self.assertEqual(
                    payload.get("vntg.meta.pull_request_url"),
                    github_tags["pull_request_url"] if same_pr else None,
                )

    def test_exports_branch_ticket_with_git_source_and_preserves_classifier_override(self):
        key = ("codex", "s", "turn")
        facts = {"branch": "feature/ACME-1", "ticket": "ACME-1"}
        store.snapshot(self.db, key, facts=facts)
        payload = self.payloads()[-1]
        state = json.loads(payload["vntg.meta.state"])
        self.assertEqual(payload["vntg.tag.ticket_id"], "ACME-1")
        self.assertEqual(state["tags"], {"ticket_id": "ACME-1"})
        self.assertEqual(state["tag_sources"], {"ticket_id": "git"})

        store.snapshot(self.db, key, tags={"ticket_id": "ACME-2"}, tag_source="explicit")
        payload = self.payloads()[-1]
        state = json.loads(payload["vntg.meta.state"])
        self.assertEqual(payload["vntg.tag.ticket_id"], "ACME-2")
        self.assertEqual(state["tags"], {"ticket_id": "ACME-2"})
        self.assertEqual(state["tag_sources"], {"ticket_id": "explicit"})

        store.snapshot(self.db, key, tags={"ticket_id": None}, facts={"branch": "main"})
        payload = self.payloads()[-1]
        state = json.loads(payload["vntg.meta.state"])
        self.assertNotIn("vntg.tag.ticket_id", payload)
        self.assertNotIn("ticket_id", state["tags"])
        self.assertNotIn("ticket_id", state["tag_sources"])

        tags = {f"tag{i}": "value" for i in range(32)}
        store.snapshot(self.db, key, tags=tags, facts=facts)
        payload = self.payloads()[-1]
        self.assertNotIn("vntg.tag.ticket_id", payload)
        self.assertEqual(payload["vntg.meta.ticket"], "ACME-1")
        self.assertEqual(json.loads(payload["vntg.meta.state"])["tags"], tags)

    def test_github_lookup_skips_other_hosts_and_tolerates_timeout(self):
        with patch.object(store.subprocess, "run") as gh:
            self.assertEqual(store.github_pr_tags("git.example.org/org/core", "feature", "abc"), {})
        gh.assert_not_called()
        with patch.object(store.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 1)):
            self.assertIsNone(store.github_pr_tags("github.com/org/core", "feature", "abc"))

    def test_reuse_survives_commit_and_retry_preserves_override(self):
        self.submit("first")
        self.tag("first", "--set", "pr=10", "--source", "explicit")
        self.tag("first", "--set", "purpose=development", "--source", "inferred")
        context = self.submit("next", head="new")
        self.assertIn("Current attribution", context)
        self.assertIn("Reuse it unless the task or attribution changed", context)
        state = json.loads(self.payloads()[-1]["vntg.meta.state"])
        self.assertEqual(state["tags"], {"hooks_ran": "true", "pr": "10", "purpose": "development"})
        self.assertEqual(state["tag_sources"], {"hooks_ran": "plugin", "pr": "explicit", "purpose": "inferred"})
        self.tag("next", "--replace", "purpose=research")
        self.assertIn('"purpose": "research"', self.submit("next"))
        self.assertEqual(json.loads(self.payloads()[-1]["vntg.meta.state"])["tags"],
                         {"hooks_ran": "true", "purpose": "research"})
        self.tag("next", "--replace")
        self.assertIn("Current attribution: {}", self.submit("third"))

    def test_classifier_signal_records_empty_saves_without_inheriting_or_accepting_user_values(self):
        self.submit("first")
        self.tag("first", "--set", "classifier_ran=true", "--set", "hooks_ran=false")
        payload = self.payloads()[-1]
        state = json.loads(payload["vntg.meta.state"])
        self.assertIs(state["hooks_ran"], True)
        self.assertNotIn("classifier_ran", state)
        self.assertEqual(state["tags"], {"hooks_ran": "true"})
        self.assertEqual(payload["vntg.tag.hooks_ran"], "true")
        self.assertIs(payload["vntg.meta.hooks_ran"], True)
        self.assertNotIn("vntg.tag.classifier_ran", payload)

        self.tag("first", "--source", "inferred", "--model-tags", "{}")
        payload = self.payloads()[-1]
        state = json.loads(payload["vntg.meta.state"])
        self.assertEqual(state["tag_sources"], {"hooks_ran": "plugin", "classifier_ran": "plugin"})
        self.assertIs(state["classifier_ran"], True)
        self.assertIs(payload["vntg.meta.classifier_ran"], True)
        self.assertEqual(payload["vntg.tag.classifier_ran"], "true")

        self.assertIn("Current attribution: {}", self.submit("next"))
        inherited = self.payloads()[-1]
        self.assertEqual(json.loads(inherited["vntg.meta.state"])["tags"], {"hooks_ran": "true"})
        self.assertNotIn("vntg.meta.classifier_ran", inherited)
        self.assertNotIn("vntg.tag.classifier_ran", inherited)

        full = {f"field{i}": "value" for i in range(32)}
        self.tag("next", "--source", "inferred", "--model-tags", json.dumps(full))
        payload = self.payloads()[-1]
        self.assertEqual({k: v for k, v in payload.items() if k.startswith("vntg.tag.")},
                         {f"vntg.tag.{k}": v for k, v in full.items()})
        self.assertIs(payload["vntg.meta.hooks_ran"], True)
        self.assertIs(payload["vntg.meta.classifier_ran"], True)

    def test_context_changes_and_unclassified_turns_require_classification(self):
        self.classifier("v1")
        for i, (options, reuse) in enumerate([
            ({}, False), ({}, False),  # first turn wasn't classified
            ({"branch": "other"}, False), ({"worktree": "other"}, False),
            ({"branch": ""}, False), ({"branch": "", "head": "new"}, False),
            ({"worktree": ""}, False), ({"worktree": ""}, True),
            ({"worktree": "", "cwd": self.root / "other"}, False),
            ({}, False), ({}, False), ({"session": "other"}, False),
        ]):
            with self.subTest(i=i, options=options):
                if i == 10:
                    self.classifier("v2")
                turn = str(i)
                context = self.submit(turn, **options)
                self.assertEqual("Current attribution" in context, reuse)
                self.assertIn("Handle routine attribution silently", context)
                self.assertTrue(context.startswith(store.TAGGING_SCOPE))
                self.assertIn("Classifier rules for choosing tags", context)
                self.assertIn("v2" if i >= 10 else "v1", context)
                self.assertIn("vantage_local.set_turn_attribution", context)
                if i and "session" not in options:
                    self.tag(turn, "--replace", "purpose=research")

    def classifier(self, description):
        self.db.execute("INSERT OR REPLACE INTO classifier VALUES (1,?,NULL)",
                        (json.dumps({"rules": [{"key": "team", "description": description}]}),))

    def test_ack_recovers_rejected_count_and_rejects_malformed_protobuf(self):
        proto = "application/x-protobuf"
        self.assertEqual(store.require_ack(200, proto, b""), 0)
        self.assertEqual(store.require_ack(200, proto, bytes.fromhex("0a020801")), 1)
        self.assertEqual(store.require_ack(200, proto, bytes.fromhex("0a03120121")), 0)
        for status, content_type, body in [(401, proto, b""), (200, proto, b"\x0a\x05"),
                                           (200, "text/html", b"")]:
            with self.assertRaises(RuntimeError):
                store.require_ack(status, content_type, body)

    def test_windows_http_export_retires_acknowledged_batches(self):
        self.exercise_http_export("nt")

    @unittest.skipUnless(shutil.which("curl") and os.name != "nt", "requires Unix curl")
    def test_curl_http_export_retires_acknowledged_batches(self):
        self.exercise_http_export("posix")

    def exercise_http_export(self, platform_name):
        requests = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((
                    self.path,
                    self.headers["Authorization"],
                    self.headers["Content-Type"],
                    self.headers["User-Agent"],
                    self.headers["Content-Encoding"],
                    gzip.decompress(self.rfile.read(int(self.headers["Content-Length"]))),
                ))
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        proto = "application/x-protobuf"
        with HTTPServer(("127.0.0.1", 0), Collector) as server:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                with patch.object(store, "os", wraps=os) as windows, patch.object(
                    store, "ENDPOINT", endpoint
                ), patch.object(store, "TOKEN", "fixture-token"):
                    windows.name = platform_name
                    for status, content_type, body, length, accepted in [
                        (200, proto, b"\x0a\x02\x08\x01", 4, True),
                        (200, proto, b"", 2, False),  # truncated ACK
                        (200, "text/html", b"", 0, False),
                        (204, proto, b"", 0, False),
                        (503, proto, b"", 0, False),
                        (200, proto, b"", 0, True),
                        (200, proto, b"\x0a\x00", 2, True),
                    ]:
                        with self.subTest(status=status, body=body, length=length):
                            if not self.payloads():
                                store.enqueue(self.db, store.REQUEST, ("codex", "s", "t"), {"status": "completed"})
                            timestamp, payload = self.db.execute("SELECT timestamp,payload FROM outbox").fetchone()
                            expected = store.encode_logs("vantage-agent-hook", [(timestamp, json.loads(payload))])
                            if accepted:
                                drain(self.db)
                            else:
                                with self.assertRaises((RuntimeError, OSError, subprocess.CalledProcessError)):
                                    drain(self.db)
                            self.assertEqual(bool(self.payloads()), not accepted)
                            self.assertEqual(requests[-1], (
                                "/v1/logs", "Bearer fixture-token", proto,
                                f"vantage-codex-plugin/{store.PLUGIN_VERSION}", "gzip", expected,
                            ))
            finally:
                server.shutdown()
                worker.join()

    def test_retries_auth_and_transient_http_then_dead_letters_permanent_failure(self):
        store.enqueue(self.db, store.REQUEST, ("codex", "s", "t"), {})
        queued = self.payloads()
        for status in (401, 403, 408, 429, 500):
            self.db.execute("UPDATE sender SET retry_at=0")
            with patch.object(store, "export", side_effect=store.ExportHTTPError(status)), patch.object(
                store.credentials, "validate", side_effect=store.credentials.TokenRefused("revoked")
            ):
                store.send_batch_if_due(self.db)
            self.assertEqual(queued, self.payloads())
            observed, reason = self.db.execute("SELECT http_status,auth_reason FROM delivery_status").fetchone()
            self.assertEqual(status, observed)
            self.assertEqual("revoked" if status in (401, 403) else None, reason)
            self.assertGreater(self.db.execute("SELECT retry_at FROM sender").fetchone()[0], time.time())
        with patch.object(store, "export", side_effect=store.ExportHTTPError(422)):
            drain(self.db)
        self.assertFalse(self.payloads())
        self.assertEqual(self.db.execute("SELECT id,status FROM dead_letters").fetchone(), (queued[0]["event_id"], 422))
        store.enqueue(self.db, store.REQUEST, ("codex", "s", "t"), {})
        with patch.object(store, "export", return_value=1):
            drain(self.db)
        self.assertEqual(self.db.execute("SELECT count FROM diagnostics WHERE name='partially_rejected_logs'").fetchone(), (1,))
        self.assertFalse(self.payloads())

    def test_prunes_queued_payloads_and_preserves_scope_salt_offsets_and_revision(self):
        key = ("codex", "s", "t")
        now = time.time_ns()
        self.db.execute("INSERT INTO sessions(agent,session,home,offset) VALUES ('codex','s',?,42)", (str(self.root),))
        store.snapshot(self.db, key, tags={"tier": "old"}, timestamp=now - 16 * 86400 * 10**9)
        for tier in ("first", "second", "third"):
            store.snapshot(self.db, key, tags={"tier": tier})
        original = self.payloads()[-1]["event_id"]
        with patch.object(store, "OUTBOX_MAX_ROWS", 2):
            store.prune(self.db)
        self.assertEqual([event["vntg.meta.revision"] for event in self.payloads()], [3, 4])
        self.assertEqual(self.payloads()[-1]["event_id"], original)
        self.assertEqual(self.db.execute("SELECT offset FROM sessions").fetchone(), (42,))

        endpoint = "https://ingest.vantage.sh"
        with patch.multiple(store, STATE=None, TOKEN=None, ENDPOINT=None, OPT_IN=None,
                            ACCOUNT=None, TOKEN_KIND=None, EXPIRES_AT=None):
            connection = {"endpoint": endpoint, "account": "a", "token": "token-1", "kind": "personal"}
            store.bind_connection(connection, self.root)
            scoped_path = store.STATE
            with closing(store.connect()) as scoped:
                salt = scoped.execute("SELECT salt FROM install").fetchone()
                store.snapshot(scoped, key, tags={"tier": "previous"})
            store.bind_connection({**connection, "endpoint": "https://INGEST.vantage.sh:443/v1/logs/",
                                   "token": "token-2"}, self.root)
            self.assertEqual(store.STATE, scoped_path)
            with closing(store.connect()) as scoped:
                self.assertEqual(scoped.execute("SELECT salt FROM install").fetchone(), salt)
                store.snapshot(scoped, key, tags={"tier": "current"})
                self.assertEqual(scoped.execute("SELECT revision FROM turns").fetchone(), (2,))
                self.assertEqual(scoped.execute("SELECT count(*) FROM outbox").fetchone(), (2,))

    def test_session_start_notices_are_user_visible_and_throttled(self):
        payload = {"session_id": "s", "hook_event_name": "SessionStart", "cwd": str(self.root), "cli_version": "fixture"}
        store.enqueue(self.db, store.REQUEST, ("codex", "s", "t"), {}, timestamp=time.time_ns() - 25 * 3600 * 10**9)
        with patch.object(store, "TOKEN", "fixture"), patch.object(store, "refresh_classifier"), patch.object(
            store.credentials, "validate", side_effect=store.credentials.TokenRefused("revoked")
        ), patch.object(store, "git_observation", return_value=({}, ("", ""))):
            with redirect_stdout(io.StringIO()) as out:
                handle(self.db, "codex", payload)
            message = json.loads(out.getvalue())["systemMessage"]
            self.assertIn("revoked", message)
            self.assertIn("24 hours", message)
            self.assertIn("Git user.email", message)
            with redirect_stdout(io.StringIO()) as out:
                handle(self.db, "codex", payload)
            self.assertEqual(out.getvalue(), "")

    def test_first_model_request_belongs_to_child_and_tag_survives_stop(self):
        p = {
            "session_id": "parent",
            "agent_id": "child",
            "turn_id": "turn",
            "hook_event_name": "PostModelRequest",
            "token_usage": {"input_tokens": 18},
            "status": "completed",
            "prompt": "never forward this",
        }
        handle(self.db, "codex", p)
        events = self.payloads()
        self.assertEqual(
            [row["event.name"] for row in events], [store.TURN, store.REQUEST]
        )
        self.assertEqual(events[1]["vntg.meta.session_id"], "child")
        self.assertEqual(json.loads(events[0]["vntg.meta.state"])["hook_session_id"], "parent")
        self.assertNotIn("never forward", json.dumps(events))
        key = ("codex", "child", "turn")
        with store.write(self.db):
            store.snapshot(self.db, key, tags={"purpose": "research"})
        handle(self.db, "codex", dict(p, hook_event_name="Stop"))
        self.assertEqual(
            json.loads(self.payloads()[-1]["vntg.meta.state"])["tags"],
            {"hooks_ran": "true", "purpose": "research"}
        )
        with store.write(self.db):
            store.snapshot(self.db, key, tags={"purpose": None})
        self.assertEqual(json.loads(self.payloads()[-1]["vntg.meta.state"])["tags"], {"hooks_ran": "true"})

    @unittest.skipIf(os.name == "nt", "Windows records model requests through Python")
    def test_shell_spools_model_requests_until_stop(self):
        installed = self.root / "vantage/hooks"
        installed.mkdir(parents=True)
        name = "run_vantage_codex_hook.sh"
        script = installed / name
        shutil.copyfile(Path(store.__file__).with_name(name), script)
        (installed / "run_vantage_codex_hook.py").touch()
        (installed.parent / "enabled").touch()
        env = {**os.environ, "VANTAGE_CODEX_PYTHON": sys.executable}
        subprocess.run(["sh", str(script), "spool"], input=b"{}",
                       env={**env, "VANTAGE_CODEX_PYTHON": str(self.root / "missing-python")}, check=True)
        self.assertFalse((installed.parent / "model-requests").exists())
        request = {"hook_event_name": "PostModelRequest", "session_id": "parent",
                   "agent_id": "child", "turn_id": "turn", "status": "completed"}
        queue = self.root / "vantage/model-requests"
        for tokens in (12, 24):
            payload = dict(request, token_usage={"input_tokens": tokens}, error="private fixture")
            subprocess.run(
                ["sh", str(script), "spool"], input=json.dumps(payload, indent=2).encode(), env=env, check=True,
            )
        self.assertEqual(len(list(queue.glob("request.*"))), 2)
        self.assertEqual(self.payloads(), [])
        self.assertEqual(queue.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in queue.iterdir()))
        self.db.execute("INSERT INTO versions_at VALUES ('codex', 'parent', 1, 'test-version')")
        (queue / "pending.incomplete").write_text("{")
        (queue / "request.invalid").write_text("{")

        handle(self.db, "codex", dict(request, hook_event_name="Stop", cli_version="test"))

        events = self.payloads()
        model_requests = [event for event in events if event["event.name"] == store.REQUEST]
        self.assertEqual([event["vntg.meta.fp.input_tokens"] for event in model_requests], [12, 24])
        self.assertEqual({event["vntg.meta.session_id"] for event in model_requests}, {"child"})
        self.assertEqual({event["vntg.meta.agent_version"] for event in model_requests}, {"test-version"})
        self.assertEqual(json.loads(events[0]["vntg.meta.state"])["hook_session_id"], "parent")
        self.assertNotIn("private fixture", json.dumps(events))
        self.assertEqual(list(queue.iterdir()), [queue / "pending.incomplete"])
        store.launch.assert_called_once_with(self.db)

    def test_session_end_retries_after_interrupted_spool_cleanup(self):
        queue = self.root / "vantage/model-requests"
        queue.mkdir(parents=True)
        request = {"hook_event_name": "PostModelRequest", "session_id": "s", "turn_id": "t"}
        queued = queue / "request.fixture"
        queued.write_text(json.dumps(request))
        event = {"session_id": "s", "cli_version": "test"}
        with patch.object(Path, "unlink", side_effect=PermissionError):
            handle(self.db, "codex", dict(event, hook_event_name="Stop"))
        self.assertTrue(queued.exists())
        self.assertEqual(sum(row["event.name"] == store.REQUEST for row in self.payloads()), 1)
        self.db.execute("DELETE FROM outbox")  # Simulate an acknowledgement before the retry.
        (queue / "request.second").write_text(json.dumps(request))

        handle(self.db, "codex", dict(event, hook_event_name="SessionEnd"))

        self.assertEqual(sum(row["event.name"] == store.REQUEST for row in self.payloads()), 1)
        self.assertEqual(list(queue.iterdir()), [])

    def test_git_identity_is_frozen_at_observation_for_live_late_and_recovered_events(
        self,
    ):
        subprocess.run(["git", "init", "-q", self.root], check=True)

        def configure(email, name):
            subprocess.run(["git", "-C", self.root, "config", "user.name", name], check=True)
            subprocess.run(
                ["git", "-C", self.root, "config", "user.email", email], check=True
            )

        p = {"session_id": "a", "turn_id": "b", "cwd": str(self.root)}
        key = ("codex", "a", "b")
        configure("git-a@example.invalid", "Dev A")
        handle(self.db, "codex", dict(p, hook_event_name="UserPromptSubmit"))
        handle(self.db, "codex", dict(p, hook_event_name="PostModelRequest"))
        earlier = self.db.execute("SELECT max(timestamp) FROM outbox").fetchone()[0]
        configure("git-b@example.invalid", "Dev B")
        handle(self.db, "codex", dict(p, hook_event_name="Stop"))
        with store.write(self.db):
            store.snapshot(self.db, key, tags={"ticket": "A-1"})
            for then in (1, earlier):
                store.correlation(
                    self.db, key, {}, "rollout", status="completed", timestamp=then
                )
        self.assertEqual(
            [e.get("vntg.meta.git_user_email") for e in self.payloads()],
            [
                "git-a@example.invalid",
                "git-a@example.invalid",
                "git-b@example.invalid",
                "git-b@example.invalid",
                None,
                "git-a@example.invalid",
            ],
        )
        self.assertNotIn("vntg.meta.git_identity_source", self.payloads()[-2])
        self.assertEqual([e.get("vntg.meta.git_user_name") for e in self.payloads()],
                         ["dev a", "dev a", "dev b", "dev b", None, "dev a"])
        configure("", "")
        handle(self.db, "codex", dict(p, hook_event_name="PostModelRequest"))
        self.assertNotIn("vntg.meta.git_user_email", self.payloads()[-1])
        self.assertNotIn("vntg.meta.git_user_name", self.payloads()[-1])

    def test_codex_observes_git_at_model_and_turn_boundaries(self):
        git_environment = patch.dict(
            os.environ,
            {key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            clear=True,
        )
        git_environment.start()
        self.addCleanup(git_environment.stop)
        repo = self.root / "repo"
        tree = self.root / "worktree"

        def git(cwd, *args):
            return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()

        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "Test User")
        git(repo, "config", "user.email", "git@example.invalid")
        git(repo, "remote", "add", "origin", "git@example.invalid:test/project.git")
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(repo, "commit", "-qm", "initial", "--allow-empty")
        branch = "emily/VAN-4536-feature"
        git(repo, "worktree", "add", "-q", "-b", branch, tree)
        git(repo, "pack-refs", "--all")
        initial = git(tree, "rev-parse", "HEAD")
        p = {"session_id": "s", "turn_id": "t", "cwd": str(tree), "cli_version": "test"}
        with redirect_stdout(io.StringIO()):
            handle(self.db, "codex", dict(p, hook_event_name="UserPromptSubmit"))
        self.db.close()
        self.db = store.connect()
        self.addCleanup(self.db.close)

        model = dict(p, hook_event_name="PostModelRequest")
        tool = dict(p, hook_event_name="PostToolUse", tool_name="Bash")
        with patch.object(store, "run_git", wraps=store.run_git) as run_git:
            previous = self.payloads()
            handle(self.db, "codex", tool)
            self.assertEqual(previous, self.payloads())
            handle(self.db, "codex", model)
            run_git.assert_not_called()
            git(tree, "commit", "-qm", "advance", "--allow-empty")
            advanced = git(tree, "rev-parse", "HEAD")
            handle(self.db, "codex", model)
            self.assertEqual([call.args[1] for call in run_git.call_args_list], ["rev-parse"])
            git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}")
            handle(self.db, "codex", model)
            git(tree, "checkout", "--detach", "-q", initial)
            handle(self.db, "codex", dict(p, hook_event_name="Stop"))

        states = json.loads(self.payloads()[-1]["vntg.meta.state"])["git"]
        facts = [state["facts"] for state in states]
        self.assertEqual([fact["head"] for fact in facts], [initial, advanced, advanced, initial])
        self.assertEqual([fact["branch"] for fact in facts], [branch] * 3 + [""])
        self.assertEqual([fact.get("ticket") for fact in facts], ["VAN-4536"] * 3 + [None])
        self.assertEqual([fact["default_ref"] for fact in facts], ["origin/main"] * 2 + [f"origin/{branch}"] * 2)
        self.assertEqual({fact["repository"] for fact in facts}, {"example.invalid/test/project"})
        self.assertIs(facts[1]["branch_is_default"], False)
        self.assertIs(facts[2]["branch_is_default"], True)

    def test_git_observation_resolves_relative_common_dir(self):
        repo = self.root / "repo"
        subdirectory = repo / "nested"
        subdirectory.mkdir(parents=True)

        def git(*args):
            return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("remote", "add", "origin", "git@example.invalid:test/project.git")
        git("-c", "user.name=Test User", "-c", "user.email=git@example.invalid",
            "commit", "-qm", "initial", "--allow-empty")
        head = git("rev-parse", "HEAD")
        salt = b"fixture"
        root_facts, _ = store.git_observation(self.db, str(repo), salt)
        self.db.execute("DELETE FROM git_worktrees")
        nested_facts, _ = store.git_observation(self.db, str(subdirectory), salt)
        self.assertEqual(root_facts, nested_facts)
        self.assertEqual(head, root_facts["head"])
        self.assertEqual("main", root_facts["branch"])
        self.assertEqual("example.invalid/test/project", root_facts["repository"])

    def test_request_model_switch_survives_retry(self):
        p = {"session_id": "s", "turn_id": "t", "hook_event_name": "PostModelRequest",
             "cli_version": "0.171.0", "status": "completed"}
        for model in ("first", "second"):
            handle(self.db, "codex", dict(p, model=model))
        handle(self.db, "codex", dict(p, hook_event_name="Stop", cli_version="0.172.0"))
        events = self.payloads()
        requests = [e for e in events if e["event.name"] == store.REQUEST]
        self.assertEqual([e["vntg.meta.model"] for e in requests], ["first", "second"])
        self.assertTrue(all(e["vntg.meta.agent_version"] == "0.171.0" for e in requests))
        self.assertEqual(events[-1]["vntg.meta.model"], "multiple")
        with patch.object(store, "export", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            drain(self.db)
        self.assertEqual(self.payloads(), events)

    def test_long_git_history_keeps_first_latest_and_tag_revision(self):
        key = ("codex", "s", "t")
        for i in range(160):
            store.snapshot(
                self.db, key, facts={"head": str(i), "branch": "feature-" + "a"*450},
                changes={"hooks_ran": True, "classifier_ran": True},
            )
        store.snapshot(self.db, key, tags={"ticket":"PLA-123"})
        encoded = self.payloads()[-1]["vntg.meta.state"]
        self.assertLessEqual(len(encoded.encode()), 65536)
        state = json.loads(encoded)
        self.assertEqual(state["git"][0]["facts"]["head"], "0")
        self.assertEqual(state["git"][-1]["facts"]["head"], "159")
        self.assertGreater(state["omitted_git_observations"], 0)
        self.assertEqual(state["tags"], {"ticket": "PLA-123", "hooks_ran": "true", "classifier_ran": "true"})

    def test_reflog_and_commit_policy_use_real_worktree_and_remote_refs(self):
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "  Dev Name  ")
        git("config", "user.email", "  DEV@example.invalid  ")
        git("config", "vantage.gitlab.example.githubLogin", "Dev-Confirmed")
        git("remote", "add", "origin", "ssh://git@gitlab.example:2222/a/b/repo.git")
        git("commit", "-qm", "Initial", "--allow-empty")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("checkout", "-qb", "work")
        (repo / "file").write_text("new line\n")
        git("add", "file")
        git("commit", "-qm", "PLA-123 Title", "-m", "Body PLA-456", "-m", "Reviewed-by: Someone")
        head = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/work", head)
        self.db.execute("INSERT INTO classifier VALUES (1,?,NULL)",
                        (json.dumps({"commit_message_policy": "tickets_only"}),))
        handle(self.db, "codex", {"session_id": "s", "turn_id": "t", "hook_event_name": "Stop",
                                 "cwd": str(repo), "cli_version": "test"})
        store.scan_commits(self.db)
        store.observe_commits(self.db)
        self.assertEqual(sum(event["event.name"] == store.REFLOG for event in self.payloads()), 3)
        record = next(e for e in self.payloads() if e["event.name"] == store.COMMIT
                      and e["vntg.meta.commit_sha"] == head)
        expected = {
            "repository": "gitlab.example/a/b/repo", "message_mode": "tickets_only",
            "subject": "PLA-123 PLA-456", "message": "", "trailers": [], "in_default": False,
            "head_distance": [], "head_pr": [], "on_remote_ref": True,
            "git_user_name": "dev name", "git_user_email": "dev@example.invalid",
            "git_identity_source": "local_git_config", "github_login": "dev-confirmed",
        }
        for name, value in expected.items():
            self.assertEqual(record[f"vntg.meta.{name}"], value, name)
        self.assertRegex(record["vntg.meta.patch_id"], r"^[0-9a-f]{40}$")

        git("update-ref", "refs/remotes/origin/main", head)
        self.db.execute("UPDATE commit_observations SET last_seen=0")
        self.db.execute("UPDATE classifier SET payload=?", (json.dumps({"commit_message_policy": "full"}),))
        store.observe_commits(self.db)
        record = next(e for e in reversed(self.payloads()) if e["event.name"] == store.COMMIT
                      and e["vntg.meta.commit_sha"] == head)
        self.assertTrue(record["vntg.meta.in_default"])
        self.assertEqual(record["vntg.meta.subject"], "PLA-123 Title")
        self.assertEqual(record["vntg.meta.trailers"], ["Reviewed-by: Someone"])
        self.assertIn("Body PLA-456", record["vntg.meta.message"])
        self.assertFalse(any(key.startswith("vntg:") or key.startswith("vantage.")
                             for event in self.payloads() for key in event))

    def test_depth_two_recovery_uses_immediate_parent_and_per_turn_root(self):
        child = str(uuid.uuid4())
        self.db.execute("INSERT INTO sessions(agent,session,home) VALUES ('codex',?,?)", (child, str(self.root)))
        directory = self.root / "sessions"
        directory.mkdir()
        path = directory / f"rollout-{child}.jsonl"
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        rows = [
            ("session_meta", {"id": child, "session_id": "tree-root",
                              "source": {"subagent": {"thread_spawn": {"parent_thread_id": "middle"}}},
                              "git": {"repository_url": "git@gitlab.invalid:a/b.git", "branch": "feature",
                                      "commit_hash": "a" * 40}}),
            ("turn_context", {"turn_id": "copied", "model": "ancestor-model"}),
            ("token_usage_record", {"thread_id": "middle", "turn_id": "copied", "root_turn_id": "wrong"}),
            ("event_msg", {"type": "task_started", "turn_id": "child-a", "started_at": timestamp}),
            ("turn_context", {"turn_id": "child-a", "model": "child-model"}),
            ("token_usage_record", {"thread_id": child, "turn_id": "child-a", "session_id": "tree-root",
                                    "root_turn_id": "turn-root-a", "response_id": "resp-a"}),
            ("event_msg", {"type": "task_complete", "turn_id": "child-a", "completed_at": timestamp}),
            ("token_usage_record", {"thread_id": child, "turn_id": "child-a", "root_turn_id": "conflicting"}),
            ("token_usage_record", {"thread_id": child, "turn_id": "child-b", "root_turn_id": "turn-root-b"}),
        ]
        path.write_text("".join(json.dumps({"type": kind, "payload": payload, "timestamp": timestamp}) + "\n"
                                for kind, payload in rows))
        recover(self.db)
        events = self.payloads()
        self.assertNotIn("copied", {event["vntg.meta.turn_id"] for event in events})
        lineage = [event for event in events if event["event.name"] == store.LINEAGE]
        self.assertEqual([event["vntg.meta.root_turn_id"] for event in lineage], ["turn-root-a", "turn-root-b"])
        self.assertEqual({event["vntg.meta.parent_thread_id"] for event in lineage}, {"middle"})
        self.assertEqual({event["vntg.meta.root_session_id"] for event in lineage}, {"tree-root"})
        self.assertTrue(any(event.get("vntg.meta.model") == "child-model" and event["event.name"] == store.REQUEST
                            for event in events))
        recover(self.db)
        self.assertEqual(self.payloads(), events)
        # Recovery has already set ended_ns. The live Stop still schedules its PR lookup.
        with patch.object(store, "git_observation", return_value=(
            {"branch": "feature", "repository": "github.com/org/repo"}, None
        )):
            handle(self.db, "codex", {"session_id": "tree-root", "agent_id": child, "turn_id": "child-a",
                                     "hook_event_name": "Stop", "cli_version": "test"})
        self.assertEqual(self.db.execute("SELECT turn FROM github_pr_lookups").fetchone(), ("child-a",))

    def test_recover_unregistered_post_install_session(self):
        when = datetime.datetime.now(datetime.timezone.utc)
        ms = int(when.timestamp() * 1000)
        session = str(uuid.UUID(int=(ms << 80) | (7 << 76) | (2 << 62)))
        folder = self.root / "sessions"
        folder.mkdir()
        record = {"timestamp": when.isoformat(), "type": "token_usage_record",
                  "payload": {"thread_id": session, "turn_id": "t", "usage": {"output_tokens": 8}}}
        (folder / f"rollout-{session}.jsonl").write_text(json.dumps(record) + "\n")
        with patch.object(store, "HOME", self.root), patch.object(store, "OPT_IN", (ms-1)*1_000_000):
            recover(self.db)
            recover(self.db)
        first, request = self.payloads()
        self.assertEqual((first["event.name"], request["event.name"]), (store.TURN, store.REQUEST))
        self.assertEqual(json.loads(first["vntg.meta.state"])["tags"], {})
        self.assertNotIn("vntg.meta.hooks_ran", first)
        self.assertNotIn("vntg.meta.classifier_ran", first)

        with patch.object(store, "git_observation", return_value=(None, None)):
            handle(self.db, "codex", {"session_id": session, "turn_id": "t",
                                     "hook_event_name": "Stop", "cli_version": "test"})
        revised = self.payloads()[-1]
        state = json.loads(revised["vntg.meta.state"])
        self.assertEqual(state["first_source"], "rollout")
        self.assertEqual(state["tags"], {"hooks_ran": "true"})
        self.assertIs(revised["vntg.meta.hooks_ran"], True)

    def test_stop_adds_rate_limits_to_matching_recovered_requests(self):
        session = str(uuid.uuid4())
        folder = self.root / "sessions"
        folder.mkdir()
        path = folder / f"rollout-{session}.jsonl"
        limits = {
            "limit_id": "codex",
            "primary": {"used_percent": 56.5, "window_minutes": 10080, "resets_at": 1795616148},
            "secondary": None,
            "credits": {"has_credits": False, "unlimited": False, "balance": None},
        }
        reset = dict(limits, primary=dict(limits["primary"], used_percent=0.0, resets_at=1796222216))
        usage = {"input_tokens": 8, "output_tokens": 3, "cache_write_input_tokens": 0}
        total = {"input_tokens": 16, "cached_input_tokens": 2}
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()

        def request(response, thread_usage=total):
            return {"timestamp": timestamp, "type": "token_usage_record", "payload": {
                "thread_id": session, "turn_id": "t", "response_id": response,
                "usage": usage, "thread_token_usage": thread_usage,
            }}

        def quota(rate_limits, thread_usage=None):
            return {"timestamp": timestamp, "type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": rate_limits,
                "info": {"last_token_usage": {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
                         "total_token_usage": {"input_tokens": 16} if thread_usage is None else thread_usage},
            }}

        other = {"type": "response_item"}
        path.write_text("".join(json.dumps(row) + "\n" for row in [
            quota(reset),  # No request to attach to.
            *([other] * 126),
            request("first"),  # Last row in the first recovery chunk.
            quota(reset, {"input_tokens": 8}),
            other,
            quota(limits),
            request("second", {"input_tokens": 24}),
            quota(reset, {"input_tokens": 25}),  # Single candidate fallback.
            request("third"),
            {"type": "event_msg", "payload": {"type": "task_complete"}},
            quota(limits),
            request("fourth"),
            quota(reset, {"input_tokens": 30}),
            quota(limits, {"input_tokens": 31}),  # Multiple unmatched candidates.
        ]))
        with patch.dict(os.environ, CODEX_HOME=str(self.root)):
            handle(self.db, "codex", {
                "session_id": session, "hook_event_name": "Stop", "cli_version": "test",
            })
        with patch.object(store, "HOME", self.root), patch.object(
            store, "SOURCE", "rollout"
        ), patch.object(store, "export", return_value=0) as export:
            store.send(self.db)
        events = []
        for call in export.call_args_list:
            service, records = call.args
            self.assertEqual(service, "vantage-agent-hook")
            events.extend(event for _, event in records)
        self.assertEqual([event["event.name"] for event in events],
                         [store.TURN] + [store.REQUEST] * 4)
        self.assertEqual([event["vntg.meta.response_id"] for event in events[1:]],
                         ["first", "second", "third", "fourth"])
        self.assertEqual([json.loads(event["vntg.meta.rate_limits"]) for event in events[1:3]], [limits, reset])
        self.assertNotIn("vntg.meta.rate_limits", events[3])
        self.assertNotIn("vntg.meta.rate_limits", events[4])
        self.assertTrue(all(event["vntg.meta.session_id"] == session and event["vntg.meta.turn_id"] == "t"
                            for event in events))
        self.assertEqual(self.db.execute(
            "SELECT count FROM diagnostics WHERE name='rollout_requests_missing_rate_limits'"
        ).fetchone(), (2,))
        self.assertEqual(self.payloads(), [])

    def test_rate_limit_lookahead_skips_json_parsing_for_tool_output(self):
        tool_output = json.dumps({"type": "response_item", "payload": "x" * 200_000}).encode() + b"\n"
        boundary = b'{"type":"turn_context"}\n'
        quota = b'{"type":"event_msg","payload":{"type":"token_count","rate_limits":{"limit_id":"codex"}}}\n'
        with patch.object(store.json, "loads", wraps=json.loads) as decode:
            self.assertIsNone(store.following_rate_limits(io.BytesIO(tool_output + boundary + quota), 0, {}))
            decode.assert_called_once_with(boundary)
            decode.reset_mock()
            self.assertEqual(store.following_rate_limits(io.BytesIO(tool_output + quota), 0, {}),
                             '{"limit_id":"codex"}')
            decode.assert_called_once_with(quota)

    def test_recovery_isolates_unreadable_file_and_keeps_cursor(self):
        folder = self.root / "sessions"
        folder.mkdir()
        sessions = [str(uuid.uuid4()) for _ in range(2)]
        paths = []
        for session in sessions:
            self.db.execute("INSERT INTO sessions(agent,session,home) VALUES ('codex',?,?)", (session, str(self.root)))
            path = folder / f"rollout-{session}.jsonl"
            paths.append(path)
            record = {"timestamp": "2026-01-01T00:00:00Z", "type": "token_usage_record",
                      "payload": {"thread_id": session, "turn_id": "t", "usage": {"input_tokens": 8}}}
            path.write_text(json.dumps(record) + "\n")
        original_open = Path.open
        def selective_open(path, *args, **kwargs):
            if path == paths[0]:
                raise PermissionError()
            return original_open(path, *args, **kwargs)
        with patch.object(Path, "open", selective_open):
            recover(self.db)
        self.assertEqual({e["vntg.meta.session_id"] for e in self.payloads()}, {sessions[1]})
        self.assertEqual(self.db.execute("SELECT offset FROM sessions WHERE session=?", (sessions[0],)).fetchone()[0], 0)
        recover(self.db)
        self.assertEqual(len(self.payloads()), 4)

    def test_session_start_refreshes_the_pointer_when_cache_changes(self):
        home = self.root / "codex"
        cache = home / "plugins/cache/workspace-directory/vantage"

        def install(version):
            root = cache / version
            hook = root / "hooks/vantage_codex_hook.py"
            hook.parent.mkdir(parents=True)
            hook.touch()
            (root / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
            return str(hook.resolve())

        first = install("0.5.4")
        pointer = home / "vantage/current"
        payload = {"session_id": "session", "hook_event_name": "SessionStart", "cli_version": "test"}
        with patch.dict(os.environ, CODEX_HOME=str(home)):
            handle(self.db, "codex", payload)
            self.assertEqual([first], pointer.read_text(encoding="utf-8").splitlines())
            second = install("0.5.5")
            handle(self.db, "codex", payload)
            self.assertEqual([second, first], pointer.read_text(encoding="utf-8").splitlines())

    def test_session_start_caches_managed_events_for_turn_records(self):
        home = self.root / "codex home"
        home.mkdir()
        hooks_path = home / "hooks.json"
        directory = home / "vantage/hooks"
        shell = {"command": "sh " + shlex.quote(str(directory / "run_vantage_codex_hook.sh"))}
        legacy = {"commandWindows": subprocess.list2cmdline([
            "py", "-3", "-I", str(directory / "run_vantage_codex_hook.py"),
        ])}
        unrelated = {"command": "echo unrelated"}

        def set_hooks(**events):
            hooks = {event: [{"hooks": handlers}] for event, handlers in events.items()}
            hooks_path.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")

        def event(kind, **fields):
            handle(self.db, "codex", {
                "session_id": "parent", "hook_event_name": kind, "cli_version": "test", **fields,
            })

        set_hooks(Stop=[legacy], FutureEvent=[shell, shell], Unrelated=[unrelated], SessionStart=[shell])
        with patch.dict(os.environ, CODEX_HOME=str(home)), patch.object(
            store, "registered_hook_events", wraps=store.registered_hook_events
        ) as read_events:
            event("SessionStart")
            set_hooks(Stop=[shell])
            self.db.close()
            self.db = store.connect()
            self.addCleanup(self.db.close)
            event("Stop", turn_id="first")
            event("PostModelRequest", agent_id="child", turn_id="child-turn")
            read_events.assert_called_once_with(home)
            expected = '["FutureEvent","SessionStart","Stop"]'
            before, child, request = self.payloads()
            self.assertEqual(before[store.HOOK_EVENTS_ATTRIBUTE], expected)
            self.assertEqual(child[store.HOOK_EVENTS_ATTRIBUTE], expected)
            self.assertNotIn(store.HOOK_EVENTS_ATTRIBUTE, request)
            version = json.loads(store.PLUGIN_MANIFEST.read_text(encoding="utf-8"))["version"]
            self.assertEqual(before["vntg.meta.plugin_version"], version)

            event("SessionStart")
            event("Stop", turn_id="second")
            self.assertEqual(self.payloads()[-1][store.HOOK_EVENTS_ATTRIBUTE], '["Stop"]')
            self.assertEqual(read_events.call_count, 2)

            hooks_path.write_text("{malformed", encoding="utf-8")
            event("SessionStart")
            event("Stop", turn_id="third")
            self.assertNotIn(store.HOOK_EVENTS_ATTRIBUTE, self.payloads()[-1])

            hooks_path.unlink()
            event("SessionStart")
            event("Stop", turn_id="fourth")
            self.assertEqual(self.payloads()[-1][store.HOOK_EVENTS_ATTRIBUTE], "[]")

    def test_existing_session_database_preserves_offsets_when_adding_hook_events(self):
        state = self.root / "legacy-state"
        state.mkdir()
        with closing(sqlite3.connect(state / "state.sqlite", isolation_level=None)) as db:
            db.execute(
                "CREATE TABLE sessions (agent TEXT, session TEXT, home TEXT, offset INTEGER DEFAULT 0, "
                "PRIMARY KEY(agent, session))"
            )
            db.execute("INSERT INTO sessions VALUES ('codex','legacy','home',123)")
        with patch.object(store, "STATE", state), closing(store.connect()) as db:
            self.assertEqual(
                db.execute("SELECT session, offset, managed_hook_events FROM sessions").fetchall(),
                [("legacy", 123, None)],
            )
            handle(db, "codex", {
                "session_id": "legacy", "turn_id": "turn", "hook_event_name": "Stop", "cli_version": "test",
            })
            row = json.loads(db.execute("SELECT payload FROM outbox").fetchone()[0])
            self.assertNotIn(store.HOOK_EVENTS_ATTRIBUTE, row)

    def test_resume_refreshes_version_without_rewriting_historical_requests(self):
        payload = {"session_id": "session", "hook_event_name": "SessionStart"}
        with patch.dict(os.environ, CODEX_HOME=str(self.root)), patch.object(
            store, "installed_version", side_effect=["1.0", "2.0"]
        ) as lookup, patch.object(
            store.time, "time_ns", return_value=10
        ) as clock:
            handle(self.db, "codex", payload)
            clock.return_value = 20
            handle(self.db, "codex", dict(payload, hook_event_name="PostModelRequest", turn_id="a"))
            clock.return_value = 30
            handle(self.db, "codex", payload)
            clock.return_value = 40
            handle(self.db, "codex", dict(payload, hook_event_name="PostModelRequest", turn_id="b"))
            store.correlation(self.db, ("codex", "session", "a"), {}, "rollout",
                              status="completed", timestamp=25)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual([e["vntg.meta.agent_version"] for e in self.payloads() if e["event.name"] == store.REQUEST],
                         ["1.0", "2.0", "1.0"])

    def test_busy_sender_coalesces_kicks_and_retries_same_id(self):
        key = ("codex", "s", "t")
        store.enqueue(self.db, store.REQUEST, key, {"status":"completed"})
        initial = self.payloads()
        with (store.STATE / "worker.lock").open("a+b") as lock:
            self.assertTrue(store.try_lock(lock))
            with patch.object(store.subprocess, "Popen") as spawn:
                for _ in range(20):
                    launch(self.db, True)
                spawn.assert_not_called()
            self.assertEqual(self.db.execute("SELECT count(*) FROM recovery_queue").fetchone()[0], 1)
            with patch.object(store, "recover") as scan, patch.object(store, "export", side_effect=RuntimeError):
                store.run_sender(self.db, lock)
                scan.assert_called_once()
        self.assertEqual(initial, self.payloads())
        with patch.object(store, "export", return_value=0) as send:
            launch(self.db, foreground=True, force=True)
        self.assertEqual(send.call_args.args[1][0][1]["event_id"], initial[0]["event_id"])
        self.assertFalse(self.payloads())

    def test_detached_sender_reacquires_lock_and_retains_failed_batch(self):
        endpoint, token = "http://127.0.0.1:1", "fixture-token"
        binding = store.credentials.outbox_binding(endpoint, "acct")
        vantage = self.root / "vantage"
        vantage.mkdir()
        credentials_file = self.root / "credentials.json"
        credentials_file.write_text(json.dumps({"personal": {
            "endpoint": endpoint, "token": token, "since_ns": 1, "account": "acct", "kind": "personal",
        }}))
        processes = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch.object(store, "STATE", vantage / "outbox" / binding), closing(store.connect()) as db:
            store.enqueue(db, store.REQUEST, ("codex", "s", "t"), {"status": "completed"})
            with patch.dict(os.environ, CODEX_HOME=str(self.root),
                            VANTAGE_CREDENTIALS_FILE=str(credentials_file),
                            VANTAGE_CODEX_CURL=str(self.root / "missing-curl")), patch.object(
                store.subprocess, "Popen", side_effect=spawn
            ):
                launch(db)
            self.assertEqual(len(processes), 1)
            with processes[0] as worker:
                self.assertEqual(worker.wait(timeout=10), 0)
            self.assertEqual(db.execute("SELECT failures FROM sender").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

    def test_recovery_handles_partial_lines_parent_history_and_retries(self):
        session = str(uuid.uuid4())
        self.db.execute(
            "INSERT INTO sessions(agent,session,home) VALUES ('codex',?,?)", (session, str(self.root))
        )
        folder = self.root / "sessions"
        folder.mkdir()
        path = folder / f"rollout-{session}.jsonl"
        row = {
            "type": "token_usage_record",
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "payload": {
                "thread_id": session,
                "turn_id": "a",
                "usage": {"input_tokens": 4},
            },
        }
        ancestor = dict(row, payload=dict(row["payload"], thread_id="other"))
        path.write_text(json.dumps(ancestor) + "\n" + json.dumps(row))
        recover(self.db)
        self.assertEqual(self.payloads(), [])
        with path.open("a") as f:
            f.write("\n")
        recover(self.db)
        events = self.payloads()
        self.assertEqual(len(events), 2)
        recover(self.db)
        self.assertEqual(self.payloads(), events)
        with (
            patch.object(store, "export", side_effect=RuntimeError("offline")),
            self.assertRaises(RuntimeError),
        ):
            drain(self.db)
        self.assertEqual(self.payloads(), events)
        with patch.object(store, "export", return_value=0):
            drain(self.db)
        self.assertEqual(self.payloads(), [])


if __name__ == "__main__":
    unittest.main()
