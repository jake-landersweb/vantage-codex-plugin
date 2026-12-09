from contextlib import closing, redirect_stdout
import io
import os
import datetime
import hashlib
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
        home = patch.dict(os.environ, CODEX_HOME=str(self.root))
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
        classifier = self.root / "classifier.md"
        facts = {"worktree": worktree, "branch": branch, "head": head} if worktree else {}
        with patch.dict(os.environ, VANTAGE_CLASSIFIER_FILE=str(classifier)), patch.object(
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
            with patch.object(store, "export") as export, patch.object(store, "recover"):
                store.send(self.db)
        self.assertEqual(gh.call_count, 2)
        self.assertIn("repos/org/core/pulls", gh.call_args.args[0])
        self.assertIn("head=fork:feature", gh.call_args.args[0])
        self.assertIn("title", gh.call_args.args[0][-1])
        _, rows = export.call_args.args
        state = json.loads(rows[-1][1]["state"])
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
        state = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(state["tags"], {"hooks_ran": "true", "purpose": "development"})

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
                state = json.loads(self.payloads()[-1]["state"])
                expected = {**github_tags, **classifier_tags} if pr_id == github_tags["pull_request_id"] else classifier_tags
                self.assertEqual(state["tags"], expected)
                self.assertEqual(state["tag_sources"]["pull_request_id"], "explicit")
                self.assertEqual(state["tag_sources"]["pull_request_title"], "explicit")

    def test_exports_branch_ticket_with_git_source_and_preserves_classifier_override(self):
        key = ("codex", "s", "turn")
        store.snapshot(self.db, key, facts={"branch": "feature/ACME-1", "ticket": "ACME-1"})
        state = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-1"})
        self.assertEqual(state["tag_sources"], {"ticket_id": "git"})

        store.snapshot(self.db, key, tags={"ticket_id": "ACME-2"}, tag_source="explicit")
        state = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-2"})
        self.assertEqual(state["tag_sources"], {"ticket_id": "explicit"})

        store.snapshot(self.db, key, tags={"ticket_id": None}, facts={"branch": "main"})
        state = json.loads(self.payloads()[-1]["state"])
        self.assertNotIn("ticket_id", state["tags"])
        self.assertNotIn("ticket_id", state["tag_sources"])

    def test_github_lookup_skips_other_hosts_and_tolerates_timeout(self):
        with patch.object(store.subprocess, "run") as gh:
            self.assertEqual(store.github_pr_tags("git.example.org/org/core", "feature", "abc"), {})
        gh.assert_not_called()
        with patch.object(store.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 1)):
            self.assertEqual(store.github_pr_tags("github.com/org/core", "feature", "abc"), {})

    def test_reuse_survives_commit_and_retry_preserves_override(self):
        self.submit("first")
        self.tag("first", "--set", "pr=10", "--source", "explicit")
        self.tag("first", "--set", "purpose=development", "--source", "inferred")
        context = self.submit("next", head="new")
        self.assertIn("Current attribution", context)
        self.assertIn("without reading the classifier or calling the tool", context)
        state = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(state["tags"], {"hooks_ran": "true", "pr": "10", "purpose": "development"})
        self.assertEqual(state["tag_sources"], {"hooks_ran": "plugin", "pr": "explicit", "purpose": "inferred"})
        self.tag("next", "--replace", "purpose=research")
        self.assertIn('"purpose": "research"', self.submit("next"))
        self.assertEqual(json.loads(self.payloads()[-1]["state"])["tags"], {
            "hooks_ran": "true", "purpose": "research",
        })
        self.tag("next", "--replace")
        self.assertIn("Current attribution: {}", self.submit("third"))

    def test_classifier_signal_records_empty_saves_without_inheriting_or_accepting_user_values(self):
        self.submit("first")
        self.tag("first", "--set", "classifier_ran=true", "--set", "hooks_ran=false")
        state = json.loads(self.payloads()[-1]["state"])
        self.assertIs(state["hooks_ran"], True)
        self.assertNotIn("classifier_ran", state)
        self.assertEqual(state["tags"], {"hooks_ran": "true"})

        self.tag("first", "--source", "inferred", "--replace")
        state = json.loads(self.payloads()[-1]["state"])
        self.assertIs(state["classifier_ran"], True)
        self.assertEqual(state["tags"], {"hooks_ran": "true", "classifier_ran": "true"})
        self.assertEqual(state["tag_sources"], {"hooks_ran": "plugin", "classifier_ran": "plugin"})

        self.assertIn("Current attribution: {}", self.submit("next"))
        inherited = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(inherited["tags"], {"hooks_ran": "true"})
        self.assertNotIn("classifier_ran", inherited)

    def test_context_changes_and_unclassified_turns_require_classification(self):
        classifier = self.root / "classifier.md"
        classifier.write_text("v1")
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
                    classifier.write_text("v2")
                turn = str(i)
                context = self.submit(turn, **options)
                self.assertEqual("Current attribution" in context, reuse)
                self.assertIn("Handle routine attribution silently", context)
                self.assertIn("Never include prompts, summaries, source code, tool output, credentials", context)
                self.assertIn("vantage_local.set_turn_attribution", context)
                if i and "session" not in options:
                    self.tag(turn, "--replace", "purpose=research")

    def test_grpc_ack_requires_success_trailer_and_full_batch(self):
        headers = (
            b"HTTP/2 200 \r\ncontent-type: application/grpc\r\n\r\ngrpc-status: 0\r\n"
        )
        empty = bytes(5)
        store.require_ack(headers, empty)
        store.require_ack(headers, bytes.fromhex("00000000020a00"))
        for head, frame in [
            (headers.replace(b"200", b"500"), empty),
            (headers.replace(b"grpc-status: 0", b"grpc-status: 14"), empty),
            (b"HTTP/2 200", empty),
            (headers, bytes.fromhex("00000000040a020801")),  # one rejected log
            (headers, b""),
        ]:
            with self.subTest(head=head, frame=frame), self.assertRaises(RuntimeError):
                store.require_ack(head, frame)

    def test_windows_http_export_retires_only_acknowledged_batches(self):
        requests = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((
                    self.path,
                    self.headers["Authorization"],
                    self.headers["Content-Type"],
                    self.headers["User-Agent"],
                    self.rfile.read(int(self.headers["Content-Length"])),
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
                    windows.name = "nt"
                    for status, content_type, body, length, accepted in [
                        (200, proto, b"\x0a\x02\x08\x01", 4, False),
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
                                with self.assertRaises((RuntimeError, OSError)):
                                    drain(self.db)
                            self.assertEqual(bool(self.payloads()), not accepted)
                            self.assertEqual(requests[-1], (
                                "/v1/logs", "Bearer fixture-token", proto,
                                f"vantage-codex-plugin/{store.PLUGIN_VERSION}", expected,
                            ))
            finally:
                server.shutdown()
                worker.join()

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
        self.assertEqual(events[1]["session.id"], "child")
        self.assertEqual(json.loads(events[0]["state"])["parent_session"], "parent")
        self.assertNotIn("never forward", json.dumps(events))
        key = ("codex", "child", "turn")
        with store.write(self.db):
            store.snapshot(self.db, key, tags={"purpose": "research"})
        handle(self.db, "codex", dict(p, hook_event_name="Stop"))
        self.assertEqual(
            json.loads(self.payloads()[-1]["state"])["tags"], {"hooks_ran": "true", "purpose": "research"}
        )
        with store.write(self.db):
            store.snapshot(self.db, key, tags={"purpose": None})
        self.assertEqual(json.loads(self.payloads()[-1]["state"])["tags"], {"hooks_ran": "true"})

    @unittest.skipIf(os.name == "nt", "Windows records model requests through Python")
    def test_shell_spools_model_requests_until_stop(self):
        installed = self.root / "vantage/hooks"
        installed.mkdir(parents=True)
        name = "run_vantage_codex_hook.sh"
        script = installed / name
        shutil.copyfile(Path(store.__file__).with_name(name), script)
        env = {**os.environ, "VANTAGE_CODEX_PYTHON": str(self.root / "missing-python")}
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
        self.assertEqual([event["fp.input_tokens"] for event in model_requests], [12, 24])
        self.assertEqual({event["session.id"] for event in model_requests}, {"child"})
        self.assertEqual({event["agent.version"] for event in model_requests}, {"test-version"})
        self.assertEqual(json.loads(events[0]["state"])["parent_session"], "parent")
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
            [e.get("git.user.email") for e in self.payloads()],
            [
                "git-a@example.invalid",
                "git-a@example.invalid",
                "git-b@example.invalid",
                "git-b@example.invalid",
                None,
                "git-a@example.invalid",
            ],
        )
        self.assertEqual(self.payloads()[-2]["git.identity.source"], "unknown")
        self.assertEqual([e.get("git.user.name") for e in self.payloads()],
                         ["Dev A", "Dev A", "Dev B", "Dev B", None, "Dev A"])
        configure("invalid input", "")
        handle(self.db, "codex", dict(p, hook_event_name="PostModelRequest"))
        self.assertNotIn("git.user.email", self.payloads()[-1])
        self.assertNotIn("git.user.name", self.payloads()[-1])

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

        states = json.loads(self.payloads()[-1]["state"])["git"]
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
        self.assertEqual([e["model"] for e in requests], ["first", "second"])
        self.assertTrue(all(e["agent.version"] == "0.171.0" for e in requests))
        self.assertEqual(events[-1]["model"], "multiple")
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
        encoded = self.payloads()[-1]["state"]
        self.assertLessEqual(len(encoded.encode()), 65536)
        state = json.loads(encoded)
        self.assertEqual(state["git"][0]["facts"]["head"], "0")
        self.assertEqual(state["git"][-1]["facts"]["head"], "159")
        self.assertGreater(state["omitted_git_observations"], 0)
        self.assertEqual(state["tags"], {"ticket": "PLA-123", "hooks_ran": "true", "classifier_ran": "true"})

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
        recovered = json.loads(first["state"])
        self.assertEqual(recovered["tags"], {})
        self.assertNotIn("hooks_ran", recovered)
        self.assertNotIn("classifier_ran", recovered)

        with patch.object(store, "git_observation", return_value=(None, None)):
            handle(self.db, "codex", {"session_id": session, "turn_id": "t",
                                     "hook_event_name": "Stop", "cli_version": "test"})
        revised = json.loads(self.payloads()[-1]["state"])
        self.assertEqual(revised["first_source"], "rollout")
        self.assertIs(revised["hooks_ran"], True)
        self.assertEqual(revised["tags"], {"hooks_ran": "true"})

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
        timestamp = "2026-11-25T14:52:42.000Z"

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
        ), patch.object(store, "export") as export:
            store.send(self.db)
        events = []
        for call in export.call_args_list:
            service, records = call.args
            self.assertEqual(service, "vantage-agent-hook")
            events.extend(event for _, event in records)
        self.assertEqual([event["event.name"] for event in events],
                         [store.TURN] + [store.REQUEST] * 4)
        self.assertEqual([event["response_id"] for event in events[1:]],
                         ["first", "second", "third", "fourth"])
        self.assertEqual([json.loads(event["rate_limits"]) for event in events[1:3]], [limits, reset])
        self.assertNotIn("rate_limits", events[3])
        self.assertNotIn("rate_limits", events[4])
        self.assertTrue(all(event["session.id"] == session and event["turn.id"] == "t"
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
        self.assertEqual({e["session.id"] for e in self.payloads()}, {sessions[1]})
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
            self.assertEqual(before["vantage.plugin.version"], version)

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
        self.assertEqual([e["agent.version"] for e in self.payloads() if e["event.name"] == store.REQUEST],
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
        with patch.object(store, "export") as send:
            launch(self.db, foreground=True, force=True)
        self.assertEqual(send.call_args.args[1][0][1]["event_id"], initial[0]["event_id"])
        self.assertFalse(self.payloads())

    def test_detached_sender_reacquires_lock_and_retains_failed_batch(self):
        endpoint, token = "http://127.0.0.1:1", "fixture-token"
        binding = hashlib.sha256((endpoint + "\0" + token).encode()).hexdigest()
        vantage = self.root / "vantage"
        vantage.mkdir()
        (vantage / "connection.json").write_text(json.dumps({
            "endpoint": endpoint, "token": token, "since_ns": 1,
        }))
        processes = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch.object(store, "STATE", vantage / "outbox" / binding), closing(store.connect()) as db:
            store.enqueue(db, store.REQUEST, ("codex", "s", "t"), {"status": "completed"})
            with patch.dict(os.environ, CODEX_HOME=str(self.root),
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
        with patch.object(store, "export"):
            drain(self.db)
        self.assertEqual(self.payloads(), [])


if __name__ == "__main__":
    unittest.main()
